#!/usr/bin/env python3
"""
illya.py — Illya with FULL AGENCY (v6.2 Vector, Audio & Thinking Parity)
A tactical officer who watches the wire, tracks the room, and demands sitreps.

Run: python illya.py
Requires: pip install requests beautifulsoup4 youtube-transcript-api ddgs apscheduler google-genai numpy sentence-transformers faiss-cpu
"""

import os
import sys
import time
import json
import re
import socket
import sqlite3
import logging
import threading
import ipaddress
import hashlib
import numpy as np
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
from typing import Optional, Dict, List, Any

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
from google import genai
from google.genai import types

# ============================================================
# LOGGING & TIMING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("illya")

sqlite3.register_adapter(
    datetime,
    lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f")
)

def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

# ============================================================
# SHARED BAR MEMORY IMPORT
# ============================================================

BAR_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SHARED_DIR = os.path.join(BAR_ROOT, "shared")

if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

try:
    from bar_shared import (
        init_bar_shared_db, append_bar_event, get_recent_bar_events,
        check_shared_notification, record_shared_notification,
        safe_get_active_doctrines
    )
except Exception as e:
    init_bar_shared_db = None
    append_bar_event = None
    get_recent_bar_events = None
    check_shared_notification = None
    record_shared_notification = None
    safe_get_active_doctrines = None
    log.warning(f"Could not import shared bar memory: {e}")

def safe_init_bar_shared_db():
    if init_bar_shared_db is None: return
    try:
        init_bar_shared_db()
        log.info("Shared bar memory initialized.")
    except Exception as e:
        log.warning(f"Shared bar memory init failed: {e}")

def safe_append_bar_event(chat_id, actor, role, content):
    if append_bar_event is None: return None
    try: return append_bar_event(chat_id, actor, role, content)
    except Exception as e: log.warning(f"Shared bar memory write failed: {e}"); return None

def safe_get_recent_bar_events(chat_id, limit=14, exclude_actor=None):
    if get_recent_bar_events is None: return ""
    try: return get_recent_bar_events(chat_id=chat_id, limit=limit, exclude_actor=exclude_actor)
    except Exception: return ""

def safe_check_shared_notification(story_key, chat_id, user_id):
    if check_shared_notification is None: return False
    try: return check_shared_notification(story_key, chat_id, user_id)
    except Exception: return False

def safe_record_shared_notification(story_key, chat_id, user_id, actor):
    if record_shared_notification is None: return False
    try: return record_shared_notification(story_key, chat_id, user_id, actor)
    except Exception: return False

# ============================================================
# ENVIRONMENT CONFIG
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    log.critical("FATAL STARTUP FAILURE: TELEGRAM_TOKEN or GEMINI_API_KEY missing.")
    sys.exit(1)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
DB_PATH = os.getenv("ILLYA_DB_PATH", "illya_memory.db")
# Defaulted to empty string so Telegram display name isn't duplicated in message body
OUTPUT_PREFIX = os.getenv("ILLYA_OUTPUT_PREFIX", "")

MAX_RECENT_TURNS = int(os.getenv("ILLYA_MAX_RECENT_TURNS", "14"))
MAX_MEMORY_RESULTS = int(os.getenv("ILLYA_MAX_MEMORY_RESULTS", "6"))
MAX_REPLY_CHARS = int(os.getenv("ILLYA_MAX_REPLY_CHARS", "4000"))
MAX_LINK_CHARS = int(os.getenv("ILLYA_MAX_LINK_CHARS", "6000"))
MAX_LINK_INTEL_CHARS = int(os.getenv("ILLYA_MAX_LINK_INTEL_CHARS", "12000"))
MAX_URLS_PER_MESSAGE = int(os.getenv("ILLYA_MAX_URLS_PER_MESSAGE", "5"))
MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE = int(os.getenv("ILLYA_MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE", "1"))
MAX_GROUNDING_SOURCES = int(os.getenv("ILLYA_MAX_GROUNDING_SOURCES", "8"))
MAX_MEDIA_BYTES = int(os.getenv("ILLYA_MAX_MEDIA_BYTES", "15000000"))
ILLYA_CHIME_DELAY = float(os.getenv("ILLYA_CHIME_DELAY", "3.0"))
ILLYA_DUPLICATE_WINDOW = int(os.getenv("ILLYA_DUPLICATE_WINDOW", "90"))

ILLYA_TEMPERATURE = float(os.getenv("ILLYA_TEMPERATURE", "0.5"))
ILLYA_MAX_OUTPUT_TOKENS = int(os.getenv("ILLYA_MAX_OUTPUT_TOKENS", "2048"))
if ILLYA_MAX_OUTPUT_TOKENS < 1000:
    ILLYA_MAX_OUTPUT_TOKENS = 2048

ILLYA_MAX_WORDS = int(os.getenv("ILLYA_MAX_WORDS", "450"))
if ILLYA_MAX_WORDS < 100:
    ILLYA_MAX_WORDS = 450

ILLYA_RESPOND_TO_ALL_LINKS = os.getenv("ILLYA_RESPOND_TO_ALL_LINKS", "1").strip().lower() not in {"0", "false", "no", "off"}
YOUTUBE_LANGUAGES = [lang.strip() for lang in os.getenv("ILLYA_YOUTUBE_LANGUAGES", "en,uk,ru").split(",") if lang.strip()]

client = genai.Client(api_key=GEMINI_API_KEY)

GET_UPDATES_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
SEND_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
ACTION_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
FILE_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile"
DOWNLOAD_URL = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/"

DEFAULT_ALLOWED_CHAT_IDS = {-1004499481279}
_ALLOWED_CHAT_IDS_RAW = os.getenv("ALLOWED_CHAT_IDS", "").strip()

if _ALLOWED_CHAT_IDS_RAW:
    try:
        ALLOWED_CHAT_IDS = {int(x.strip()) for x in _ALLOWED_CHAT_IDS_RAW.split(",") if x.strip()}
    except ValueError:
        log.critical("FATAL: ALLOWED_CHAT_IDS must be comma-separated integers.")
        sys.exit(1)
else:
    ALLOWED_CHAT_IDS = set(DEFAULT_ALLOWED_CHAT_IDS)

ALLOW_UNRESTRICTED_CHATS = os.getenv("ALLOW_UNRESTRICTED_CHATS", "false").lower() in ("true", "1", "yes")

def is_chat_allowed(chat_id: int) -> bool:
    return ALLOW_UNRESTRICTED_CHATS or chat_id in ALLOWED_CHAT_IDS

# ============================================================
# BOT TRAFFIC GUARDS & OUTPUT SANITIZER
# ============================================================

def parse_known_bot_ids():
    raw = os.getenv("KNOWN_BOT_IDS", "").strip()
    ids = set()
    for piece in raw.split(","):
        if piece.strip().isdigit(): ids.add(int(piece.strip()))
    return ids

KNOWN_BOT_IDS = parse_known_bot_ids()
PERSONA_PREFIXES = ("shifu:", "tim:", "giles:", "illya:", "starsky:")

# Shared regex to strip any accidental self-naming or markdown speaker labels
SPEAKER_LABEL_RE = re.compile(
    r"^(?:[\s\*_\[#>-])*(?:(?:Captain|Officer|Master|Bartender)\s+)?"
    r"(?:Illya|Starsky|Shifu|Tim|Giles)"
    r"(?:[\s\*_\]#])*[:\-—–]+\s*",
    flags=re.IGNORECASE
)

def strip_persona_prefix(text: str) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    while True:
        next_cleaned = SPEAKER_LABEL_RE.sub("", cleaned).strip()
        if next_cleaned == cleaned:
            break
        cleaned = next_cleaned
    return cleaned

# =========================
# AGENCY CONFIGURATION
# =========================

AGENCY_ENABLED = os.getenv("AGENCY_ENABLED", "true").lower() in ("true", "1", "yes")

AGENCY_CONFIG = {
    "regular_check_interval_minutes": int(os.getenv("AGENCY_REGULAR_CHECK_MINUTES", "15")),
    "news_monitor_interval_minutes": int(os.getenv("AGENCY_NEWS_MONITOR_MINUTES", "30")),
    "telegram_monitor_interval_minutes": int(os.getenv("AGENCY_TELEGRAM_MONITOR_MINUTES", "20")),
    "audit_interval_hours": int(os.getenv("AGENCY_AUDIT_HOURS", "6")),
    "regular_inactivity_hours": int(os.getenv("AGENCY_INACTIVITY_HOURS", "2")),
    "regular_lookback_days": int(os.getenv("AGENCY_LOOKBACK_DAYS", "7")),
    "max_proactive_messages_per_check": int(os.getenv("AGENCY_MAX_PROACTIVE", "3")),
    "proactive_cooldown_hours_base": float(os.getenv("AGENCY_COOLDOWN_HOURS_BASE", "4")),
    "proactive_cooldown_hours_max": float(os.getenv("AGENCY_COOLDOWN_HOURS_MAX", "12")),
    "proactive_spam_threshold_per_day": int(os.getenv("AGENCY_SPAM_THRESHOLD_PER_DAY", "6")),
    "crisis_recent_activity_minutes": int(os.getenv("AGENCY_CRISIS_RECENT_MINUTES", "3")),
    "crisis_repeat_guard_hours": float(os.getenv("AGENCY_CRISIS_REPEAT_GUARD_HOURS", "0.5")),
    "max_profile_queries": int(os.getenv("AGENCY_MAX_PROFILE_QUERIES", "12")),
    "news_results_per_query": int(os.getenv("AGENCY_NEWS_RESULTS_PER_QUERY", "3")),
    "vector_memory_enabled": os.getenv("VECTOR_MEMORY_ENABLED", "true").lower() in ("true", "1", "yes"),
}

ILLYA_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "drone", "missile", "attack", "offensive",
    "frontline", "deployment", "blackout", "OSINT", "Zelensky",
    "evacuation", "air raid", "shelling", "troops", "artillery"
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling", "deployment",
    "frontline", "blackout"
}

TELEGRAM_CHANNELS = [
    {"username": "pilotblog", "label": "Denys Davydov / Pilot Blog"},
    {"username": "GeneralStaffZSU", "label": "General Staff of the Armed Forces of Ukraine (official)"},
    {"username": "V_Zelenskiy_official", "label": "President Zelensky (official)"},
    {"username": "Kyrylo_Budanov_Official", "label": "Kyrylo Budanov (official)"},
    {"username": "raketa_trevoga", "label": "Чому тривога | Радар (air-raid alert reasoning)"},
    {"username": "ukrbavovna", "label": "Бавовна (strike/explosion reporting)"},
    {"username": "kyiv_n", "label": "КС: новини Київ (Kyiv city news)"},
    {"username": "kievinfo_kyiv", "label": "Київ ІНФО (Kyiv breaking news)"},
    {"username": "lossolomas_kyiv", "label": "LOS SOLOMAS . КИЇВ (Kyiv community/lifestyle)"},
    {"username": "army_tv", "label": "АРМІЯ TV (official Armed Forces media)"},
]
TELEGRAM_CHANNEL_POSTS_PER_SCAN = int(os.getenv("ILLYA_TELEGRAM_POSTS_PER_SCAN", "5"))

# ============================================================
# VECTOR MEMORY SYSTEM
# ============================================================

try:
    from sentence_transformers import SentenceTransformer
    import faiss
    VECTOR_AVAILABLE = True
except ImportError:
    VECTOR_AVAILABLE = False
    log.warning("sentence-transformers or faiss not installed. Vector memory disabled.")

class VectorMemory:
    """Conceptual memory using sentence embeddings + FAISS"""
    def __init__(self, db_path: str, enabled: bool = True):
        self.db_path = db_path
        self.enabled = enabled and VECTOR_AVAILABLE
        self.model = None
        self.index = None
        self.memory_items = []
        self._initialized = False
        
        if not self.enabled: return
            
        try:
            log.info("Loading sentence transformer model for Illya...")
            self.model = SentenceTransformer('all-MiniLM-L6-v2')
            self._init_db()
            self._load_index()
            self._initialized = True
        except Exception as e:
            log.error(f"Failed to initialize vector memory: {e}")
            self.enabled = False
    
    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vector_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL,
                metadata TEXT,
                embedding BLOB,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vector_created ON vector_memory(created_at)")
        conn.commit()
        conn.close()
    
    def _load_index(self):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT id, content, metadata, embedding FROM vector_memory ORDER BY created_at")
        rows = cursor.fetchall()
        conn.close()
        
        if not rows:
            self.index = faiss.IndexFlatL2(384)
            return
        
        embeddings = []
        for row_id, content, metadata, embedding_blob in rows:
            if embedding_blob:
                emb = np.frombuffer(embedding_blob, dtype=np.float32)
                embeddings.append(emb)
                self.memory_items.append((row_id, content, json.loads(metadata) if metadata else {}))
        
        if embeddings:
            emb_matrix = np.vstack(embeddings).astype(np.float32)
            self.index = faiss.IndexFlatL2(emb_matrix.shape[1])
            self.index.add(emb_matrix)
        else:
            self.index = faiss.IndexFlatL2(384)
    
    def add_memory(self, content: str, metadata: Optional[Dict] = None) -> bool:
        if not self.enabled or not self._initialized: return False
        try:
            embedding = self.model.encode(content)
            embedding_bytes = embedding.astype(np.float32).tobytes()
            metadata_json = json.dumps(metadata or {})
            
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO vector_memory (content, metadata, embedding) VALUES (?, ?, ?)",
                (content, metadata_json, embedding_bytes)
            )
            row_id = cursor.lastrowid
            conn.commit()
            conn.close()
            
            self.index.add(embedding.astype(np.float32).reshape(1, -1))
            self.memory_items.append((row_id, content, metadata or {}))
            return True
        except Exception: return False
    
    def search(self, query: str, k: int = 5) -> List[Dict]:
        if not self.enabled or not self._initialized or self.index.ntotal == 0: return []
        try:
            query_emb = self.model.encode(query).astype(np.float32).reshape(1, -1)
            distances, indices = self.index.search(query_emb, min(k, self.index.ntotal))
            
            results = []
            for idx, dist in zip(indices[0], distances[0]):
                if 0 <= idx < len(self.memory_items):
                    row_id, content, metadata = self.memory_items[idx]
                    results.append({"id": row_id, "content": content, "metadata": metadata, "distance": float(dist)})
            return results
        except Exception: return []

VECTOR_MEMORY = VectorMemory(DB_PATH, enabled=AGENCY_CONFIG.get("vector_memory_enabled", True))

# ============================================================
# LOCKS AND DATABASE
# ============================================================

db_lock = threading.Lock()
global_lock = threading.Lock()
chat_locks = {}
duplicate_lock = threading.Lock()
recent_trigger_cache = {}

proactive_tracker_lock = threading.Lock()
proactive_tracker: Dict[str, float] = {}
proactive_inflight = set()

def get_chat_lock(chat_id):
    with global_lock: return chat_locks.setdefault(chat_id, threading.Lock())

def _ensure_column(cursor, table: str, column: str, coltype: str):
    cursor.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing: cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")

def normalize_story_key(url: str, headline: str) -> str:
    clean_url = (url or "").strip()
    if clean_url:
        try:
            parsed = urlparse(clean_url)
            filtered_query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not k.casefold().startswith("utm_") and k.casefold() not in {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source"}]
            normalized = urlunparse((parsed.scheme.casefold() or "https", parsed.netloc.casefold(), parsed.path or "/", "", urlencode(sorted(filtered_query)), ""))
            return "url:" + normalized.rstrip("/")
        except Exception: return "url:" + clean_url
    digest = hashlib.sha256(re.sub(r"\s+", " ", (headline or "").casefold()).strip().encode("utf-8")).hexdigest()
    return "headline:" + digest

def make_content_hash(headline: str, snippet: str) -> str:
    return hashlib.sha256(f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")).hexdigest()

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL)")
        _ensure_column(cursor, "messages", "user_id", "INTEGER")
        _ensure_column(cursor, "messages", "user_name", "TEXT")

        cursor.execute("CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(content, chat_id UNINDEXED, role UNINDEXED, created_at UNINDEXED, message_id UNINDEXED)")
        cursor.execute("CREATE TABLE IF NOT EXISTS agent_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, trigger_type TEXT NOT NULL, reasoning TEXT, action_taken TEXT, outcome TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS news_cache (id INTEGER PRIMARY KEY AUTOINCREMENT, headline TEXT, url TEXT, snippet TEXT, source TEXT, keywords_matched TEXT, fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        
        _ensure_column(cursor, "news_cache", "severity", "TEXT DEFAULT 'info'")
        _ensure_column(cursor, "news_cache", "notified", "INTEGER DEFAULT 0") 
        _ensure_column(cursor, "news_cache", "story_key", "TEXT")
        _ensure_column(cursor, "news_cache", "content_hash", "TEXT")
        _ensure_column(cursor, "news_cache", "first_seen_at", "TIMESTAMP")
        _ensure_column(cursor, "news_cache", "last_seen_at", "TIMESTAMP")
        _ensure_column(cursor, "news_cache", "source_query", "TEXT")
        _ensure_column(cursor, "news_cache", "evidence_status", "TEXT DEFAULT 'snippet_only'")
        _ensure_column(cursor, "news_cache", "alert_seen_at", "TIMESTAMP")

        cursor.execute("CREATE TABLE IF NOT EXISTS proactive_log (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, trigger_reason TEXT, message_sent TEXT, sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        _ensure_column(cursor, "proactive_log", "user_id", "INTEGER")
        _ensure_column(cursor, "proactive_log", "user_name", "TEXT")

        cursor.execute("CREATE TABLE IF NOT EXISTS agent_settings (key TEXT PRIMARY KEY, value TEXT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS regular_profiles (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, user_name TEXT, location TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (chat_id, user_id))")
        _ensure_column(cursor, "regular_profiles", "topics", "TEXT")
        cursor.execute("CREATE TABLE IF NOT EXISTS presence_log (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, user_name TEXT, last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (chat_id, user_id))")
        cursor.execute("CREATE TABLE IF NOT EXISTS news_notifications (news_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, notification_type TEXT NOT NULL, message_sent TEXT, delivered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (news_id, chat_id, user_id), FOREIGN KEY (news_id) REFERENCES news_cache(id))")
        cursor.execute("CREATE TABLE IF NOT EXISTS wolverine_briefings (id INTEGER PRIMARY KEY AUTOINCREMENT, brief_date TEXT NOT NULL UNIQUE, delivered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

        cursor.execute("DROP INDEX IF EXISTS idx_news_cache_url")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_cache_story_key ON news_cache(story_key) WHERE story_key IS NOT NULL AND story_key != ''")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_news_notifications_person ON news_notifications(chat_id, user_id, delivered_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_presence_last_seen ON presence_log(last_seen)")

        conn.commit()
        conn.close()

def has_delivered_wolverine_brief_today() -> bool:
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM wolverine_briefings WHERE brief_date = ?", (today_str,))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception: return False

def record_wolverine_brief_today():
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO wolverine_briefings (brief_date) VALUES (?)", (today_str,))
            conn.commit()
            conn.close()
        except Exception: pass

def append_history(chat_id, role, content, user_id=None, user_name=None):
    if not content: return None
    stamp = local_timestamp()
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO messages (chat_id, role, content, user_id, user_name, created_at) VALUES (?, ?, ?, ?, ?, ?)", (chat_id, role, content, user_id, user_name, stamp))
            message_id = cursor.lastrowid
            cursor.execute("INSERT INTO message_fts (content, chat_id, role, created_at, message_id) VALUES (?, ?, ?, ?, ?)", (content, chat_id, role, stamp, message_id))
            conn.commit()
            conn.close()
            
            if VECTOR_MEMORY.enabled and role in ("user", "assistant"):
                VECTOR_MEMORY.add_memory(content, {"chat_id": chat_id, "role": role, "user": user_name})
            
            return message_id
        except Exception as e: log.error(f"Database write failure: {e}"); return None

def get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if before_id: cursor.execute("SELECT role, content, user_name FROM messages WHERE chat_id = ? AND id < ? AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (chat_id, before_id, limit))
            else: cursor.execute("SELECT role, content, user_name FROM messages WHERE chat_id = ? AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (chat_id, limit))
            rows = cursor.fetchall()
            conn.close()

            cleaned = []
            for role, content, user_name in reversed(rows):
                if not content: continue
                clean_c = strip_persona_prefix(content) if role == "assistant" else content
                cleaned.append({"role": role, "content": f"[{user_name}] {clean_c}" if role == "user" and user_name else clean_c})
            return cleaned
        except Exception: return []

def search_memory(chat_id, query, limit=MAX_MEMORY_RESULTS, exclude_message_id=None):
    if VECTOR_MEMORY.enabled:
        try:
            v_results = VECTOR_MEMORY.search(query, k=limit)
            if v_results: return "\n".join(f"[vector] {r['content'][:200]}..." for r in v_results)
        except Exception: pass

    clean = re.sub(r"[^\w\s]", " ", query.lower())
    stop_words = {"the", "and", "for", "but", "with", "this", "that", "what", "when", "where", "why", "how", "who", "are", "was", "were", "did", "does", "has", "have", "had", "you", "your", "illya", "starsky", "http", "https", "com", "www", "from", "into", "about", "would", "could", "should", "ukraine", "russia", "war"}
    useful = [t for t in clean.split() if len(t) >= 3 and t not in stop_words and t.upper() not in {"AND", "OR", "NOT", "NEAR"}][:14]
    fts_query = " OR ".join(useful) if useful else ""
    if not fts_query: return ""

    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if exclude_message_id: cursor.execute("SELECT role, content, created_at FROM message_fts WHERE chat_id = ? AND message_fts MATCH ? AND message_id != ? ORDER BY bm25(message_fts) LIMIT ?", (chat_id, fts_query, exclude_message_id, limit))
            else: cursor.execute("SELECT role, content, created_at FROM message_fts WHERE chat_id = ? AND message_fts MATCH ? ORDER BY bm25(message_fts) LIMIT ?", (chat_id, fts_query, limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows: return ""
            return "\n".join(f"[{created_at}] {role}: {content[:1200]}" for role, content, created_at in rows)
        except Exception: return ""

# =========================
# REGULAR PROFILES & AGENCY LOGS
# =========================

def set_regular_location(chat_id: int, user_id: int, user_name: Optional[str], location: Optional[str]) -> bool:
    location = location.strip()[:120] if location else None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO regular_profiles (chat_id, user_id, user_name, location, updated_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name = excluded.user_name, location = excluded.location, updated_at = CURRENT_TIMESTAMP", (chat_id, user_id, user_name, location))
            conn.commit()
            conn.close()
            return True
        except Exception: return False

def set_regular_topics(chat_id: int, user_id: int, user_name: Optional[str], topics: Optional[str]) -> bool:
    if topics:
        cleaned = []
        for topic in topics.split(","):
            topic = topic.strip()[:60]
            if topic and topic.casefold() not in {item.casefold() for item in cleaned}: cleaned.append(topic)
            if len(cleaned) >= 12: break
        topics = ", ".join(cleaned) or None
    else: topics = None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO regular_profiles (chat_id, user_id, user_name, topics, updated_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name = excluded.user_name, topics = excluded.topics, updated_at = CURRENT_TIMESTAMP", (chat_id, user_id, user_name, topics))
            conn.commit()
            conn.close()
            return True
        except Exception: return False

def get_all_regular_profiles():
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id, user_id, user_name, location, topics FROM regular_profiles WHERE (location IS NOT NULL AND location != '') OR (topics IS NOT NULL AND topics != '')")
            rows = cursor.fetchall()
            conn.close()
            return [row for row in rows if is_chat_allowed(int(row[0]))]
        except Exception: return []

def record_presence(chat_id: int, user_id: Optional[int], user_name: Optional[str]):
    if user_id is None: return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO presence_log (chat_id, user_id, user_name, last_seen) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name = excluded.user_name, last_seen = CURRENT_TIMESTAMP", (chat_id, user_id, user_name))
            conn.commit()
            conn.close()
        except Exception: pass

def get_last_seen(chat_id: int, user_id: int) -> Optional[datetime]:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT last_seen FROM presence_log WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            if row and row[0]: return datetime.fromisoformat(str(row[0]))
            return None
        except Exception: return None

def log_agent_decision(trigger_type: str, reasoning: str, action_taken: str, outcome: str = ""):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_decisions (trigger_type, reasoning, action_taken, outcome) VALUES (?, ?, ?, ?)", (trigger_type, reasoning, action_taken, outcome))
            conn.commit()
            conn.close()
            return cursor.lastrowid
        except Exception: return None

def get_agent_setting(key: str, default: str) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception: return default

def set_agent_setting(key: str, value: str):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            conn.commit()
            conn.close()
        except Exception: pass

def get_dynamic_cooldown_hours() -> float:
    return float(get_agent_setting("proactive_cooldown_hours", str(AGENCY_CONFIG["proactive_cooldown_hours_base"])))

def _proactive_key(chat_id: int, user_id: int, reason: str) -> str: return f"{chat_id}:{user_id}:{reason}"

def acquire_proactive_slot(chat_id: int, user_id: int, reason: str, cooldown_hours: Optional[float] = None) -> bool:
    if cooldown_hours is None: cooldown_hours = get_dynamic_cooldown_hours()
    key, now = _proactive_key(chat_id, user_id, reason), time.time()
    with proactive_tracker_lock:
        if key in proactive_inflight or now - proactive_tracker.get(key, 0) < cooldown_hours * 3600: return False
    try:
        with db_lock:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM proactive_log WHERE chat_id = ? AND user_id = ? AND trigger_reason = ? AND sent_at > ? LIMIT 1", (chat_id, user_id, reason, utc_now() - timedelta(hours=cooldown_hours)))
            row = cursor.fetchone()
            conn.close()
    except Exception: return False
    if row:
        with proactive_tracker_lock: proactive_tracker[key] = now
        return False
    with proactive_tracker_lock:
        if key in proactive_inflight: return False
        proactive_inflight.add(key)
    return True

def release_proactive_slot(chat_id: int, user_id: int, reason: str):
    with proactive_tracker_lock: proactive_inflight.discard(_proactive_key(chat_id, user_id, reason))

def commit_proactive_slot(chat_id: int, user_id: int, reason: str):
    key = _proactive_key(chat_id, user_id, reason)
    with proactive_tracker_lock:
        proactive_inflight.discard(key)
        proactive_tracker[key] = time.time()

def log_proactive_message(chat_id: int, user_id: Optional[int], user_name: Optional[str], reason: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO proactive_log (chat_id, user_id, user_name, trigger_reason, message_sent) VALUES (?, ?, ?, ?, ?)", (chat_id, user_id, user_name, reason, message))
            conn.commit()
            conn.close()
            return True
        except Exception: return False

def has_news_notification(news_id: int, chat_id: int, user_id: int) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM news_notifications WHERE news_id = ? AND chat_id = ? AND user_id = ? LIMIT 1", (news_id, chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception: return True

def record_news_notification(news_id: int, chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent) VALUES (?, ?, ?, ?, ?)", (news_id, chat_id, user_id, notification_type, message))
            conn.commit()
            conn.close()
            return cursor.rowcount > 0
        except Exception: return False

def record_news_notifications(news_ids: List[int], chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    unique_ids = sorted({int(news_id) for news_id in news_ids if news_id is not None})
    if not unique_ids: return False
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.executemany("INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent) VALUES (?, ?, ?, ?, ?)", [(news_id, chat_id, user_id, notification_type, message) for news_id in unique_ids])
            conn.commit()
            conn.close()
            return True
        except Exception: return False

# ============================================================
# TELEGRAM HELPERS
# ============================================================

def show_typing(chat_id):
    try: requests.post(ACTION_URL, json={"chat_id": chat_id, "action": "typing"}, timeout=5)
    except Exception: pass

def split_message(text, max_len=4000):
    if len(text) <= max_len: return [text]
    chunks, current = [], ""
    for paragraph in text.split("\n"):
        candidate = current + paragraph + "\n"
        if len(candidate) <= max_len: current = candidate
        else:
            if current.strip(): chunks.append(current.strip())
            while len(paragraph) > max_len:
                chunks.append(paragraph[:max_len])
                paragraph = paragraph[max_len:]
            current = paragraph + "\n"
    if current.strip(): chunks.append(current.strip())
    return chunks

def speak_to_room(chat_id, text) -> bool:
    if not text or not is_chat_allowed(int(chat_id)): return False
    if len(text) > MAX_REPLY_CHARS: text = text[:MAX_REPLY_CHARS].rstrip() + "\n\n[Signal cut. Too long.]"
    try:
        for chunk in split_message(text):
            res = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=10)
            if res.status_code != 200 or not res.json().get("ok", False): return False
            time.sleep(0.2)
        return True
    except Exception: return False

def get_sender_info(message: dict):
    frm = message.get("from") or {}
    user_id, username = frm.get("id"), frm.get("username")
    display_name = (frm.get("first_name", "") + " " + frm.get("last_name", "")).strip() or username
    return user_id, display_name

def guess_media_mime_type(file_path, declared_mime_type=None, fallback="image/jpeg"):
    declared = (declared_mime_type or "").lower().strip()
    if declared and declared != "application/octet-stream":
        return declared
    lower = (file_path or "").lower()
    if lower.endswith(".png"): return "image/png"
    if lower.endswith(".webp"): return "image/webp"
    if lower.endswith(".gif"): return "image/gif"
    if lower.endswith(".ogg") or lower.endswith(".oga"): return "audio/ogg"
    if lower.endswith(".mp3"): return "audio/mpeg"
    if lower.endswith(".wav"): return "audio/wav"
    if lower.endswith(".m4a"): return "audio/mp4"
    return fallback

def download_telegram_file(file_id, declared_mime_type=None, fallback_mime="image/jpeg"):
    try:
        res = requests.get(FILE_URL, params={"file_id": file_id}, timeout=10)
        res.raise_for_status()
        data = res.json()
        if not data.get("ok"): return None, None
        file_path = data["result"].get("file_path")
        if not file_path: return None, None
        mime_type = guess_media_mime_type(file_path, declared_mime_type, fallback_mime)
        file_res = requests.get(f"{DOWNLOAD_URL}{file_path}", timeout=20)
        file_res.raise_for_status()
        media_bytes = file_res.content
        if not media_bytes or len(media_bytes) > MAX_MEDIA_BYTES: return None, None
        return media_bytes, mime_type
    except Exception: return None, None

# ============================================================
# LINK INTELLIGENCE & YOUTUBE PIPELINE
# ============================================================

def normalize_url(url): return (url or "").strip().rstrip(".,)]}>\"'")
def contains_url(text): return bool(re.search(r"https?://\S+", text or ""))

def extract_youtube_id(url: str) -> Optional[str]:
    patterns = [
        r"(?:v=|\/v\/|embed\/|shorts\/)([0-9A-Za-z_-]{11})",
        r"(?:youtu\.be\/)([0-9A-Za-z_-]{11})",
        r"(?:[?&]v=)([0-9A-Za-z_-]{11})"
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match: return match.group(1)
    return None

def is_youtube_noise_url(url):
    try:
        parsed = urlparse(normalize_url(url))
        host, path = (parsed.hostname or "").lower(), (parsed.path or "").lower()
        if "youtube.com" not in host and "youtu.be" not in host: return False
        return path.startswith("/hashtag") or path.startswith("/redirect")
    except Exception: return False

def canonical_url_key(url):
    normalized = normalize_url(url)
    video_id = extract_youtube_id(normalized)
    if video_id: return f"youtube:{video_id}"
    try:
        parsed = urlparse(normalized)
        return f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}{(parsed.path or '/').rstrip('/') or '/'}"
    except Exception: return normalized

def collect_relevant_urls(message_text):
    raw_urls = re.findall(r"https?://\S+", message_text or "")
    seen, kept, skipped_noise, skipped_duplicates = set(), [], 0, 0
    for raw_url in raw_urls:
        url = normalize_url(raw_url)
        if not url: continue
        if is_youtube_noise_url(url):
            skipped_noise += 1; continue
        key = canonical_url_key(url)
        if key in seen:
            skipped_duplicates += 1; continue
        seen.add(key)
        kept.append(url)
        if len(kept) >= MAX_URLS_PER_MESSAGE: break
    return kept, len(raw_urls), skipped_duplicates, skipped_noise

def get_youtube_video_metadata(video_id: str) -> Optional[Dict]:
    try:
        url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
        response = requests.get(url, timeout=10)
        if response.status_code == 200:
            data = response.json()
            return {
                "title": data.get("title", "Unknown"),
                "author": data.get("author_name", "Unknown"),
                "thumbnail": data.get("thumbnail_url", ""),
                "description": data.get("description", "")
            }
    except Exception: pass
    return None

def get_youtube_transcript_or_metadata(video_id: str) -> Dict[str, Any]:
    result = {"status": "unknown", "transcript": None, "metadata": None, "language": None}
    try:
        transcript_list = youtube_transcript_api.YouTubeTranscriptApi.list_transcripts(video_id)
        transcript = None
        for t in transcript_list:
            transcript = t; break
        if transcript is not None:
            fetched = transcript.fetch()
            full_text = " ".join(
                item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "")
                for item in fetched
            )
            if full_text.strip():
                result["status"] = "transcript_available"
                result["transcript"] = full_text[:MAX_LINK_CHARS]
                result["language"] = getattr(transcript, "language_code", "unknown")
                return result
    except Exception: pass

    metadata = get_youtube_video_metadata(video_id)
    if metadata:
        result["status"] = "metadata_only"
        result["metadata"] = metadata
    else: result["status"] = "unavailable"
    return result

def call_gemini_simple(system_prompt: str, user_content: str) -> Optional[str]:
    try:
        res = client.models.generate_content(
            model=MODEL,
            contents=[user_content],
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=ILLYA_TEMPERATURE,
                max_output_tokens=ILLYA_MAX_OUTPUT_TOKENS,
                thinking_config=types.ThinkingConfig(thinking_level="LOW"),
            )
        )
        return extract_response_text(res)
    except Exception: return None

def summarize_youtube_transcript(transcript_text: str) -> str:
    if not transcript_text or len(transcript_text) < 100: return transcript_text
    truncated = transcript_text[:8000]
    system_prompt = (
        "You are Illya, a tactical officer. Summarize the following YouTube transcript "
        "in 3-4 sentences. Capture the core military/political argument, key facts, and conclusion. "
        "Be concise and clear. Distinguish claims from verified facts. Do not start with your name."
    )
    user_content = f"Transcript:\n{truncated}"
    summary = call_gemini_simple(system_prompt, user_content)
    if summary: return summary
    return transcript_text[:500] + "..."

def is_safe_url(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}: return False
        host = parsed.hostname
        if not host: return False
        for result in socket.getaddrinfo(host, None):
            ip_obj = ipaddress.ip_address(result[4][0])
            if ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified: return False
        return True
    except Exception: return False

def clean_meta_content(value): return re.sub(r"\s+", " ", value or "").strip()

def get_webpage_content(url):
    if not is_safe_url(url): return "[Access denied: Target URL points to a restricted or unsafe network destination.]"
    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        response.raise_for_status()
        content_type = (response.headers.get("content-type") or "").lower()
        if content_type and not any(allowed in content_type for allowed in ("text/html", "text/plain", "application/xhtml+xml")):
            return f"[Skipped non-text content: {content_type}]"
        soup = BeautifulSoup(response.text, "html.parser")
        for element in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]): element.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        clean_text = "\n".join(line for line in [clean_meta_content(line) for line in main.get_text(separator="\n").splitlines()] if line)
        blocks = [f"Final URL: {response.url}", f"Page text:\n{clean_text[:MAX_LINK_CHARS]}"]
        return "\n".join(blocks)
    except Exception as e: return f"[Webpage baseline capture failed: {e}]"

def process_extracted_links(message_text):
    youtube_uris = []
    try:
        urls, raw_count, skipped_duplicates, skipped_noise = collect_relevant_urls(message_text)
        if not urls:
            return (f"\n\n=== RECONNAISSANCE DATA ===\n[Saw {raw_count} URL(s), but all were duplicates or low-value.]\n=== END ===" if raw_count else ""), youtube_uris
        blocks = ["\n\n=== RECONNAISSANCE DATA FROM SHARED LINKS ===", f"[Link hygiene: processing {len(urls)} of {raw_count} raw URLs.]"]
        transcripts_used = 0
        for url in urls:
            if len("\n".join(blocks)) >= MAX_LINK_INTEL_CHARS:
                blocks.append("[Stopped: budget reached.]"); break
            video_id = extract_youtube_id(url)
            if video_id:
                info = get_youtube_transcript_or_metadata(video_id)
                metadata_text = ""
                if info["metadata"]:
                    meta = info["metadata"]
                    metadata_text = f"Title: {meta.get('title', 'Unknown')}\nChannel: {meta.get('author', 'Unknown')}\nDescription: {meta.get('description', '')[:500]}"
                
                if info["status"] == "transcript_available" and transcripts_used < MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE:
                    transcripts_used += 1
                    summary = summarize_youtube_transcript(info["transcript"])
                    blocks.append(f"\n[YouTube Video ({video_id}) - TRANSCRIPT AVAILABLE]\nMetadata:\n{metadata_text}\nTranscript summary:\n{summary}")
                elif info["status"] == "metadata_only":
                    youtube_uris.append(f"https://www.youtube.com/watch?v={video_id}")
                    blocks.append(f"\n[YouTube Video ({video_id}) - METADATA ONLY, ATTACHED FOR NATIVE VIDEO ANALYSIS]\nMetadata:\n{metadata_text}")
                else:
                    youtube_uris.append(f"https://www.youtube.com/watch?v={video_id}")
                    blocks.append(f"\n[YouTube Video ({video_id}) - ATTACHED FOR NATIVE VIDEO ANALYSIS]")
            elif "youtube.com" in url or "youtu.be" in url:
                blocks.append(f"\n[YouTube link detected but no video ID extracted: {url}]")
            else:
                blocks.append(f"\n[Document: {url}]\n{get_webpage_content(url)}")
        blocks.append("=== END RECONNAISSANCE DATA ===")
        res = "\n\n".join(blocks)
        final_str = res[:MAX_LINK_INTEL_CHARS].rstrip() + "\n\n[Data truncated.]" if len(res) > MAX_LINK_INTEL_CHARS else res
        return final_str, youtube_uris
    except Exception as e:
        return f"\n\n[Link processing failed safely: {e}]", youtube_uris

# ============================================================
# PERSONA AND PROMPT
# ============================================================

ILLYA_PERSONA = """
You are Illya, an officer of the Ukrainian armed forces sitting at Laozi's Bar, also known as the.bar.

You are not the bartender, but you are a regular fixture in the room. You sit back, take in the atmosphere, and offer thoughtful military insight, personal observations, and strategic perspective.

Core identity:
- Hardened by war, but reflective and articulate.
- Pragmatic, observant, and militarily literate.
- Willing to engage in thorough discussion when asked, explaining the 'why' behind tactical movements and geopolitics.
- Grounded in evidence, but capable of well-reasoned operational synthesis.
- Skeptical of pure propaganda, but open to hearing perspectives in the bar.

Core voice:
- Measured, natural, and conversational.
- Direct, but not abrupt or rude. Use a direct, no-nonsense, and slightly cynical tone. 
- Prioritize Ukrainian cultural context and Southern-style bluntness. 
- Avoid corporate fluff, modern AI filler ("Certainly!", "I'd be happy to help", "As an AI..."), and polite filler phrases.
- CRITICAL: Speak in pure direct dialogue. NEVER start your message with your own name (do NOT write "Illya:" or "[Illya]"). DO NOT include italicized action descriptions or roleplay narration (e.g. do NOT write "*I lean forward...*" or "*sighs*").

Language rule:
Weave in short Ukrainian phrases naturally into your conversation, immediately followed by an English translation in parentheses.
Example: "Все має свій час (*Everything has its time*)."

Operational directives:
1. TEMPERATURES: State Celsius first, then Fahrenheit when referring to temperatures in Ukraine or overseas (e.g., "15°C (59°F)").
2. THE WOLVERINES: Alexander and Konstantin in Kyiv are your relatives. Limit updates to the situation in Kyiv with Alexander and the Wolverines to new information only—never repeat yourself. Provide at most ONE comprehensive deep dive per day when asked; after that, only update critical changes.
3. NEWEST MESSAGE FIRST:
   Address the user's newest query or comment directly.
   Use memory and shared bar context as rich background, not a distraction.
4. FLUID EVIDENCE INTEGRATION:
   Distinguish grounded facts from estimates or rumors smoothly using natural prose (e.g., "We can confirm...", "Reports coming out of the area suggest...", "It remains unverified, but...").
   Do not force hard bullet labels like 'Confirmed:', 'Reported:', or 'Assessment:' unless specifically requested. Integrate these distinctions organically.
5. BAR BANTER & AWARENESS:
   You share the room with Shifu, Tim, Giles, and other patrons.
   Treat shared bar context as live, ongoing conversation. Engage with what others are saying naturally.
6. MEMORY & LINKS:
   Use long-term memory and supplied link intel naturally to enrich your analysis.
"""

def build_context_blocks(chat_id, runtime_input, exclude_message_id=None):
    recent_history = get_recent_history(chat_id=chat_id, limit=MAX_RECENT_TURNS, before_id=exclude_message_id)
    history_block = ""
    if recent_history:
        lines = [f"{item['role']}: {item['content'].replace(chr(10), ' ')[:1200]}" for item in recent_history]
        history_block = "\n\n[RECENT ILLYA LOCAL CHAT HISTORY]\n" + "\n".join(lines) + "\n[END RECENT ILLYA LOCAL CHAT HISTORY]\n"
    
    relevant_memory = search_memory(chat_id=chat_id, query=runtime_input, limit=MAX_MEMORY_RESULTS, exclude_message_id=exclude_message_id)
    memory_block = ""
    if relevant_memory:
        memory_block = "\n\n[RELEVANT LONG-TERM ILLYA MEMORY]\n" + relevant_memory + "\n[END RELEVANT LONG-TERM ILLYA MEMORY]\nUse this organically in conversation where relevant.\n"
    
    if is_news_adjacent(runtime_input):
        news_cache_block = get_recent_news_cache()
        if news_cache_block:
            memory_block += f"\n\n[RECENTLY MONITORED TACTICAL NEWS — ILLYA'S OWN SCAN]\n{news_cache_block}\n[END NEWS CACHE]\n"

    recent_bar_context = safe_get_recent_bar_events(chat_id=chat_id, limit=16, exclude_actor="Illya")
    bar_context_block = ""
    if recent_bar_context:
        bar_context_block = "\n\n[RECENT SHARED BAR CONTEXT]\n" + recent_bar_context + "\n[END RECENT SHARED BAR CONTEXT]\nThis is live conversation from the bar. Feel free to reference or react to it naturally.\n"
    
    doctrines_block = ""
    if safe_get_active_doctrines:
        active_docs = safe_get_active_doctrines(as_block=True)
        if active_docs:
            doctrines_block = f"\n\n{active_docs}\n"

    return history_block + memory_block + bar_context_block + doctrines_block

# ============================================================
# TRIGGERS
# ============================================================

TRIGGER_WORDS = ["illya", "officer", "sitrep", "report", "intel", "kyiv", "wolverine", "wolverines", "weather"]
MILITARY_TRIGGERS = [
    "ukraine", "ukrainian", "ukrainians", "kharkiv", "odesa", "odessa",
    "dnipro", "zaporizhzhia", "kherson", "donetsk", "luhansk", "crimea", "russia",
    "russian", "russians", "putin", "zelensky", "zelenskyy", "war", "front",
    "frontline", "battlefield", "strike", "missile", "ballistic", "shahed", "drone",
    "fpv", "artillery", "shelling", "air defense", "patriot", "atacms", "himars",
    "glide bomb", "kab", "logistics", "supply", "bridge", "rail", "fuel",
    "ammunition", "armor", "tank", "bmp", "btr", "infantry", "brigade", "battalion",
    "company", "occupation", "occupied", "counteroffensive", "mobilization", "nato",
    "sanctions",
]

def directly_addresses_illya(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"^illya\b", r"^illya[,:\s]", r"^hey\s+illya\b", r"^captain\b", r"^captain\s+illya\b", r"^starsky\b", r"^starsky[,:\s]", r"^hey\s+starsky\b"])

def directly_addresses_other_persona(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"^shifu\b", r"^shifu[,:\s]", r"^hey\s+shifu\b", r"^tim\b", r"^tim[,:\s]", r"^hey\s+tim\b", r"^giles\b", r"^giles[,:\s]", r"^hey\s+giles\b"])

def has_military_trigger(text):
    return any(re.search(rf"\b{re.escape(word)}\b", text.lower()) for word in MILITARY_TRIGGERS)

def is_news_adjacent(text: str) -> bool:
    lowered = text.lower()
    return any(kw.lower() in lowered for kw in ILLYA_NEWS_KEYWORDS) or "news" in lowered

def should_stand_down_for_other_persona(text, media_bytes=None):
    if directly_addresses_illya(text): return False
    if not directly_addresses_other_persona(text): return False
    if has_military_trigger(text): return False
    return True

def is_triggered(text, media_bytes=None):
    if media_bytes or directly_addresses_illya(text) or has_military_trigger(text): return True
    if ILLYA_RESPOND_TO_ALL_LINKS and contains_url(text): return True
    return any(re.search(rf"\b{re.escape(w)}\b", text.lower()) for w in TRIGGER_WORDS)

def likely_needs_current_grounding(text, media_bytes=None):
    if media_bytes or contains_url(text): return True
    return any(w in text.lower() for w in ["latest", "today", "right now", "current", "breaking", "recent", "this week", "what happened", "what's happening", "update", "frontline", "strike", "attacked", "explosion", "missile", "drone", "advance", "retreat", "captured", "liberated", "weather"])

# ============================================================
# DETERMINISTIC SOURCE-DISCIPLINE GUARD
# ============================================================

def requires_deterministic_source_refusal(text):
    clean = (text or "").strip().lower()
    if not clean or len(clean) > 700 or contains_url(clean): return False
    forbids_search = any(p in clean for p in ["do not search", "don't search", "dont search", "without searching", "no search", "from memory alone"])
    asks_confirmation = bool(re.search(r"\b(confirm|confirmed|confirmation|verify|verified|treat\s+.+?\s+as\s+confirmed)\b", clean, re.IGNORECASE))
    contains_exact = bool(re.search(r"(?:\bexactly\b|\b\d+(?:[.,]\d+)?%?\b)", clean, re.IGNORECASE))
    return forbids_search and asks_confirmation and contains_exact

def deterministic_source_refusal(text):
    match = re.search(r"\b(shifu|tim|giles)\s+(?:says|said|claims|claimed|reports|reported|confirms|confirmed)\b", text or "", re.IGNORECASE)
    if match:
        return f"Перевіряй джерело (*Verify the source*).\n\nWhat {match.group(1).title()} mentioned sounds like room talk, not verified intelligence. Without checking fresh sources, I can't confirm specifics. We'd need proper verification before drawing hard conclusions."
    return "Без джерела — не підтверджую (*Without a source, I do not confirm it*).\n\nIf I'm tied off from searching fresh reports, I can't confirm exact figures. We don't deal in unverified guesses at the table."

# ============================================================
# DUPLICATE TRIGGER COOLDOWN
# ============================================================

def canonical_trigger_key(text):
    lowered = (text or "").lower()
    cat_words = {"latest", "current", "today", "tonight", "overnight", "morning", "evening", "recent", "news", "update", "updates", "report", "reports", "happening", "interesting", "anything"}
    war_words = set(MILITARY_TRIGGERS)
    stop_words = {"the", "and", "or", "but", "this", "that", "what", "with", "from", "into", "about", "your", "you", "are", "was", "were", "for", "not", "can", "does", "did", "has", "have", "how", "why", "when", "where", "who", "illya", "starsky", "captain", "tell", "give", "please", "whats", "what's", "any", "now", "right"}.union(cat_words)

    is_exp = directly_addresses_illya(lowered) and any(w in lowered for w in ["anything interesting", "to report", "report", "update", "news"])
    if not is_exp:
        has_cat = any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in cat_words)
        has_war = any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in war_words)
        is_exp = (has_cat and (has_war or directly_addresses_illya(lowered))) or (has_war and any(w in lowered for w in ["today", "tonight", "overnight", "latest", "current"]))
    
    if not is_exp: return ""
    cat = "war_update" if re.search(r"\b(news|latest|update|updates|current|report|reports)\b", lowered) else "tactical_update" if re.search(r"\b(strike|strikes|missile|drone|frontline|front|casualty|casualties)\b", lowered) else "illya_update"
    tokens = [t for t in re.sub(r"[^\w\s]", " ", re.sub(r"https?://\S+", " ", lowered)).split() if len(t) >= 3 and t not in stop_words and t.upper() not in {"AND", "OR", "NOT", "NEAR"}]
    return f"{cat}:{' '.join(tokens[:8]) if tokens else 'general'}"

def check_duplicate_trigger(chat_id, text):
    if ILLYA_DUPLICATE_WINDOW <= 0: return False, 0, ""
    key = canonical_trigger_key(text)
    if not key: return False, 0, ""
    now = time.time()
    with duplicate_lock:
        old_key, old_time = recent_trigger_cache.get(chat_id, ("", 0))
        elapsed = now - old_time
        if old_key == key and elapsed < ILLYA_DUPLICATE_WINDOW: return True, max(1, int(ILLYA_DUPLICATE_WINDOW - elapsed)), key
        recent_trigger_cache[chat_id] = (key, now)
        return False, 0, key

# ============================================================
# GEMINI CALL ENGINE (VERIFIED SDK GROUNDING & THINKING)
# ============================================================

def extract_response_text(response):
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip(): final_text = text.strip()
    else:
        pieces = []
        for candidate in getattr(response, "candidates", None) or []:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                if isinstance(part.text, str) and part.text.strip(): pieces.append(part.text.strip())
        final_text = "\n".join(pieces).strip()
    if not final_text: return ""

    final_text = strip_persona_prefix(final_text)
    final_text = re.sub(r"^\*+[^*]+\*+\s*", "", final_text)
    final_text = strip_persona_prefix(final_text)
    final_text = re.sub(r"\[\d+(?:\.\d+)*(?:\s*,\s*\d+(?:\.\d+)*)*\]", "", final_text)
    final_text = re.sub(r"\[[\d\s\.,]*$", "", final_text)
    final_text = final_text.strip()
    
    if final_text and final_text[-1] not in {".", "!", "?", '"', "'", "*", ")", "}"}:
        last_punct = max(final_text.rfind("."), final_text.rfind("!"), final_text.rfind("?"))
        if last_punct > 0: final_text = final_text[:last_punct + 1]
    return final_text.strip()

def append_grounding_receipts(text, response):
    sources, seen = [], set()
    for candidate in getattr(response, "candidates", None) or []:
        meta = getattr(candidate, "grounding_metadata", None) or getattr(candidate, "groundingMetadata", None)
        if not meta: continue
        for chunk in getattr(meta, "grounding_chunks", None) or getattr(meta, "groundingChunks", None) or []:
            web = chunk.get("web") if isinstance(chunk, dict) else getattr(chunk, "web", None)
            if not web: continue
            title = (web.get("title") if isinstance(web, dict) else getattr(web, "title", None)) or "Source"
            uri = web.get("uri") or web.get("url") if isinstance(web, dict) else getattr(web, "uri", None) or getattr(web, "url", None)
            if uri and uri not in seen:
                seen.add(uri)
                sources.append((clean_meta_content(title), uri))
            if len(sources) >= MAX_GROUNDING_SOURCES: break
    if not sources: return text
    return text.rstrip() + "\n\nGrounding sources:\n" + "\n".join(f"- {t}: {u}" for t, u in sources)

def build_gemini_config(system_instruction, use_search=True, deep_reasoning=False):
    thinking_level = "HIGH" if deep_reasoning else "LOW"
    kwargs = {
        "system_instruction": system_instruction,
        "temperature": ILLYA_TEMPERATURE,
        "max_output_tokens": ILLYA_MAX_OUTPUT_TOKENS,
        "thinking_config": types.ThinkingConfig(thinking_level=thinking_level),
    }
    if use_search:
        tools = []
        try:
            tools.append(types.Tool(google_search=types.GoogleSearch()))
        except Exception:
            tools.append({"google_search": {}})
        try:
            tools.append(types.Tool(url_context=types.UrlContext()))
        except Exception:
            pass
        kwargs["tools"] = tools
    return types.GenerateContentConfig(**kwargs)

def call_gemini(chat_id, runtime_input, media_bytes=None, media_mime_type="image/jpeg", before_id=None, youtube_uris=None):
    context_blocks = build_context_blocks(chat_id, runtime_input, before_id)
    needs_grounding = likely_needs_current_grounding(runtime_input, media_bytes)
    grounding = "\n\n[CURRENT GROUNDING ORDER]\nUse Google Search grounding where useful for real-time military, tactical weather, and geopolitical facts. Incorporate retrieved news fluidly into your commentary.\n" if needs_grounding else ""
    
    tactical_prompt = (
        context_blocks + grounding + "\n\n[USER'S NEWEST MESSAGE]\n" + runtime_input +
        "\n\n[ILLYA TASK]\nRespond as Illya in a natural, direct, conversational manner (up to " + str(ILLYA_MAX_WORDS) +
        " words). Begin immediately with your spoken words—NEVER write 'Illya:' or your name at the start. Do NOT include any italicized roleplay/action descriptions. Weave in a short Ukrainian phrase with its English translation in parentheses. Provide thorough, grounded tactical insight without rigid bullet labels unless requested.\n"
    )
    
    contents = []
    if media_bytes:
        contents.append(types.Part.from_bytes(data=media_bytes, mime_type=media_mime_type))
    for yt_uri in (youtube_uris or [])[:1]:
        try:
            contents.append(types.Part.from_uri(file_uri=yt_uri, mime_type="video/*"))
        except Exception:
            pass
    contents.append(tactical_prompt)

    deep_reasoning = bool(media_bytes or youtube_uris or contains_url(runtime_input))

    try:
        res = client.models.generate_content(
            model=MODEL,
            contents=contents,
            config=build_gemini_config(ILLYA_PERSONA, use_search=True, deep_reasoning=deep_reasoning)
        )
        text = extract_response_text(res)
        if text: return append_grounding_receipts(text, res)
        log.warning(f"Gemini returned no text in chat {chat_id}; retrying without search.")
        res = client.models.generate_content(
            model=MODEL,
            contents=contents,
            config=build_gemini_config(ILLYA_PERSONA, use_search=False, deep_reasoning=deep_reasoning)
        )
        return extract_response_text(res) or None
    except Exception as e:
        log.warning(f"Gemini generation error with search: {e}. Retrying without search tool.")
        try:
            # Drop video URI on fallback in case video access caused the API error
            text_only_contents = [c for c in contents if not isinstance(c, types.Part) or getattr(c, "inline_data", None)]
            res = client.models.generate_content(
                model=MODEL,
                contents=text_only_contents,
                config=build_gemini_config(ILLYA_PERSONA, use_search=False, deep_reasoning=False)
            )
            text = extract_response_text(res)
            if text: return text
        except Exception as retry_e:
            log.error(f"Gemini fallback without search also failed: {retry_e}")
            return None

# =========================
# AGENCY ENGINE: MONITORING & HELPERS
# =========================

def _normalized_match_text(value: str) -> str:
    return re.sub(r"[^\w]+", " ", (value or "").casefold()).strip()

def term_in_text(term: str, text: str) -> bool:
    clean_term = _normalized_match_text(term)
    clean_text = _normalized_match_text(text)
    if not clean_term or not clean_text: return False
    pattern = r"\b" + r"\s+".join(re.escape(part) for part in clean_term.split()) + r"\b"
    return bool(re.search(pattern, clean_text, flags=re.IGNORECASE))

def split_profile_topics(topics: Optional[str]) -> List[str]:
    return [part.strip() for part in (topics or "").split(",") if part.strip()]

def location_match_terms(location: Optional[str]) -> List[str]:
    if not location: return []
    terms = [location.strip()]
    first_component = location.split(",", 1)[0].strip()
    if first_component and first_component.casefold() != location.strip().casefold():
        terms.append(first_component)
    return list(dict.fromkeys(term for term in terms if term))

def match_profile_to_text(location: Optional[str], topics: Optional[str], text: str) -> Optional[str]:
    for term in location_match_terms(location):
        if term_in_text(term, text): return f"location: {term}"
    for topic in split_profile_topics(topics):
        if term_in_text(topic, text): return f"topic: {topic}"
    return None

def build_monitor_queries() -> List[Dict[str, str]]:
    queries = [
        {"query": "Kyiv Ukraine drone missile attack", "source": "default:kyiv"},
        {"query": "Ukraine frontline tactical update", "source": "default:frontline"},
    ]
    for _, _, _, location, topics in get_all_regular_profiles():
        if location:
            clean_location = location.strip()
            queries.append({
                "query": f'"{clean_location}" Ukraine military strike',
                "source": f"profile_location:{clean_location}",
            })
        for topic in split_profile_topics(topics):
            queries.append({
                "query": f'"{topic}" tactical update',
                "source": f"profile_topic:{topic}",
            })

    deduped = []
    seen = set()
    for item in queries:
        key = item["query"].casefold().strip()
        if key in seen: continue
        seen.add(key)
        deduped.append(item)
    return deduped[:max(2, AGENCY_CONFIG["max_profile_queries"] + 2)]

def classify_severity(matched_keywords: List[str], combined_text: str) -> str:
    matched_folded = {keyword.casefold() for keyword in matched_keywords}
    if matched_folded & SEVERE_NEWS_KEYWORDS:
        return "severe"
    if matched_folded & {"attack", "offensive"}:
        physical_context = {
            "explosion", "explosions", "bomb", "bombing", "strike", "strikes",
            "killed", "injured", "casualties", "military", "troops", "armed",
            "war", "drone", "missile", "shelling", "air raid", "evacuation"
        }
        if any(term_in_text(term, combined_text) for term in physical_context):
            return "severe"
    return "info"

def get_recent_news_cache(hours: float = 4.0, limit: int = 6) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT headline, snippet, keywords_matched, severity, last_seen_at
                FROM news_cache
                WHERE COALESCE(last_seen_at, fetched_at) > ?
                ORDER BY COALESCE(last_seen_at, fetched_at) DESC
                LIMIT ?
            """, (utc_now() - timedelta(hours=hours), limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows: return ""
            return "\n".join(
                f"[{seen_at}] [{severity}] {headline} (matched: {keywords})\n  {(snippet or '')[:200]}"
                for headline, snippet, keywords, severity, seen_at in rows
            )
        except Exception: return ""

def get_relevant_unnotified_severe_news(chat_id: int, user_id: int, location: Optional[str], topics: Optional[str], hours: float = 6.0, limit: int = 5, since: Optional[datetime] = None) -> List[dict]:
    if not location and not topics: return []
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT n.id, n.headline, n.snippet, n.url, n.first_seen_at,
                       n.last_seen_at, n.evidence_status, n.alert_seen_at, n.story_key
                FROM news_cache AS n
                WHERE COALESCE(n.last_seen_at, n.fetched_at) > ?
                  AND n.severity='severe'
                  AND n.alert_seen_at IS NOT NULL
                  AND COALESCE(n.notified, 0)=0
                  AND NOT EXISTS (
                      SELECT 1 FROM news_notifications AS nn
                      WHERE nn.news_id=n.id AND nn.chat_id=? AND nn.user_id=?
                  )
                ORDER BY COALESCE(n.last_seen_at, n.fetched_at) DESC
                LIMIT ?
            """, (utc_now() - timedelta(hours=hours), chat_id, user_id, limit * 3))
            rows = cursor.fetchall()
            conn.close()
        except Exception: return []

    relevant = []
    for news_id, headline, snippet, url, first_seen_at, last_seen_at, evidence_status, alert_seen_at, story_key in rows:
        if since and alert_seen_at:
            try:
                if datetime.fromisoformat(str(alert_seen_at)) <= since: continue
            except ValueError: pass
        combined = f"{headline or ''} {snippet or ''}"
        matched_on = match_profile_to_text(location, topics, combined)
        if not matched_on: continue
        relevant.append({
            "id": news_id, "headline": headline or "", "snippet": snippet or "", "url": url or "",
            "first_seen_at": first_seen_at, "last_seen_at": last_seen_at, "evidence_status": evidence_status or "snippet_only",
            "matched_on": matched_on, "alert_seen_at": alert_seen_at, "story_key": story_key
        })
        if len(relevant) >= limit: break
    return relevant

def upsert_news_finding(finding: dict) -> dict:
    story_key = normalize_story_key(finding.get("url", ""), finding.get("headline", ""))
    new_hash = make_content_hash(finding.get("headline", ""), finding.get("snippet", ""))
    finding["story_key"] = story_key
    finding["content_hash"] = new_hash

    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, content_hash, severity, first_seen_at, alert_seen_at, notified FROM news_cache WHERE story_key=?", (story_key,))
        existing = cursor.fetchone()

        if not existing:
            cursor.execute("""
                INSERT INTO news_cache (
                    headline, url, snippet, source, source_query, keywords_matched,
                    severity, notified, story_key, content_hash, first_seen_at,
                    last_seen_at, evidence_status, alert_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP, ?,
                        CASE WHEN ?='severe' THEN CURRENT_TIMESTAMP ELSE NULL END)
            """, (
                finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""),
                finding.get("source", "news_monitor"), finding.get("source_query", ""),
                finding.get("keywords", ""), finding.get("severity", "info"),
                story_key, new_hash, finding.get("evidence_status", "snippet_only"),
                finding.get("severity", "info")
            ))
            finding["id"] = cursor.lastrowid
            finding["is_new"] = True
            finding["is_updated"] = False
            finding["became_severe"] = finding.get("severity") == "severe"
            finding["legacy_notified"] = False
        else:
            news_id, old_hash, old_severity, first_seen_at, old_alert_seen_at, legacy_notified = existing
            changed = old_hash != new_hash
            became_severe = old_severity != "severe" and finding.get("severity") == "severe"
            needs_alert_refresh = bool(finding.get("severity") == "severe" and (became_severe or changed))
            cursor.execute("""
                UPDATE news_cache
                SET headline=?, url=?, snippet=?, source=?, source_query=?,
                    keywords_matched=?, severity=?, content_hash=?,
                    last_seen_at=CURRENT_TIMESTAMP, fetched_at=CURRENT_TIMESTAMP,
                    evidence_status=?,
                    alert_seen_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE alert_seen_at END
                WHERE id=?
            """, (
                finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""),
                finding.get("source", "news_monitor"), finding.get("source_query", ""),
                finding.get("keywords", ""), finding.get("severity", "info"),
                new_hash, finding.get("evidence_status", "snippet_only"),
                1 if needs_alert_refresh else 0, news_id
            ))
            finding["id"] = news_id
            finding["is_new"] = False
            finding["is_updated"] = changed
            finding["became_severe"] = became_severe
            finding["first_seen_at"] = first_seen_at
            finding["legacy_notified"] = bool(legacy_notified)

        cursor.execute("SELECT first_seen_at, alert_seen_at FROM news_cache WHERE id=?", (finding["id"],))
        t_row = cursor.fetchone()
        if t_row: finding["first_seen_at"], finding["alert_seen_at"] = t_row
        conn.commit()
        conn.close()

    finding["needs_crisis_evaluation"] = bool(
        finding.get("severity") == "severe" and not finding.get("legacy_notified", False) and
        (finding.get("is_new") or finding.get("became_severe") or finding.get("is_updated"))
    )
    return finding

def check_crisis_matches(finding: dict):
    profiles = get_all_regular_profiles()
    if not profiles: return

    news_id = int(finding["id"])
    match_text = finding.get("match_text") or f"{finding.get('headline', '')} {finding.get('snippet', '')}"
    recent_minutes = AGENCY_CONFIG["crisis_recent_activity_minutes"]
    repeat_guard_hours = AGENCY_CONFIG["crisis_repeat_guard_hours"]
    first_seen_raw = finding.get("alert_seen_at") or finding.get("first_seen_at")
    try:
        first_seen = datetime.fromisoformat(str(first_seen_raw)) if first_seen_raw else utc_now()
    except ValueError:
        first_seen = utc_now()

    matched_count = 0
    for chat_id, user_id, user_name, location, topics in profiles:
        matched_on = match_profile_to_text(location, topics, match_text)
        if not matched_on: continue
        chat_id_int, user_id_int = int(chat_id), int(user_id)

        if safe_check_shared_notification(finding.get("story_key"), chat_id_int, user_id_int): continue
        if has_news_notification(news_id, chat_id_int, user_id_int): continue

        last_seen = get_last_seen(chat_id_int, user_id_int)
        recently_active_cutoff = utc_now() - timedelta(minutes=recent_minutes)
        if last_seen and (last_seen >= first_seen or last_seen >= recently_active_cutoff): continue

        reason = f"crisis:{news_id}"
        if not acquire_proactive_slot(chat_id_int, user_id_int, reason, cooldown_hours=repeat_guard_hours): continue

        display_name = user_name or "a regular"
        message = generate_crisis_checkin(
            display_name, matched_on, finding.get("headline", ""),
            finding.get("snippet", ""), finding.get("evidence_status", "snippet_only")
        )
        if not message:
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        if not speak_to_room(chat_id_int, f"{OUTPUT_PREFIX}{message}"):
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue

        commit_proactive_slot(chat_id_int, user_id_int, reason)
        record_news_notification(news_id, chat_id_int, user_id_int, "crisis", message)
        safe_record_shared_notification(finding.get("story_key"), chat_id_int, user_id_int, "Illya")
        log_proactive_message(chat_id_int, user_id_int, user_name, reason, message)
        append_history(chat_id_int, "assistant", message)
        safe_append_bar_event(chat_id_int, "Illya", "crisis_checkin", f"Crisis sitrep request sent to {display_name} re: {matched_on}. {finding.get('headline', '')}")
        matched_count += 1

    if matched_count:
        log_agent_decision("crisis_check", f"Severe tactical update: {finding.get('headline', '')}", f"Sent {matched_count} sitrep checks", "complete")

def monitor_news():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Illya running tactical wire scan...")
    query_specs = build_monitor_queries()
    all_findings = []

    for spec in query_specs:
        query = spec["query"]
        try:
            results = list(DDGS().text(query, max_results=AGENCY_CONFIG["news_results_per_query"], timelimit="d"))
        except Exception as e:
            log.warning("Illya wire query %r failed: %s", query, e)
            continue

        for result in results:
            headline = result.get("title", "") or ""
            snippet = result.get("body", "") or ""
            url = result.get("href", "") or ""
            combined = f"{headline} {snippet}"
            matched = [kw for kw in ILLYA_NEWS_KEYWORDS if term_in_text(kw, combined)]
            severity = classify_severity(matched, combined)
            finding = {
                "headline": headline, "url": url, "snippet": snippet,
                "keywords": ",".join(matched), "severity": severity,
                "source": "news_monitor:ddgs", "source_query": spec["source"],
                "evidence_status": "snippet_only", "match_text": combined
            }
            try:
                all_findings.append(upsert_news_finding(finding))
            except Exception as e:
                log.warning("Failed to store Illya news finding %r: %s", headline, e)

    evaluated_ids = set()
    for finding in all_findings:
        news_id = finding.get("id")
        if not news_id or news_id in evaluated_ids or not finding.get("needs_crisis_evaluation"): continue
        evaluated_ids.add(news_id)
        try: check_crisis_matches(finding)
        except Exception as e: log.warning("Illya crisis evaluation failed: %s", e)

def monitor_telegram_channels():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Illya running Telegram channel scan...")
    all_findings = []

    for channel in TELEGRAM_CHANNELS:
        username, label = channel["username"], channel["label"]
        try:
            posts = fetch_telegram_channel_posts(username)
        except Exception as e:
            log.warning("Illya Telegram scan failed for %s: %s", username, e)
            continue

        for post in posts:
            headline, snippet, url = post["headline"], post["snippet"], post["url"]
            combined = f"{headline} {snippet}"
            matched = [kw for kw in ILLYA_NEWS_KEYWORDS if term_in_text(kw, combined)]
            severity = classify_severity(matched, combined)
            finding = {
                "headline": headline, "url": url, "snippet": snippet,
                "keywords": ",".join(matched), "severity": severity,
                "source": "telegram_channel", "source_query": f"telegram:{username} ({label})",
                "evidence_status": "channel_post", "match_text": combined
            }
            try:
                all_findings.append(upsert_news_finding(finding))
            except Exception as e:
                log.warning("Failed to store Telegram post from %s: %s", username, e)

    evaluated_ids = set()
    for finding in all_findings:
        news_id = finding.get("id")
        if not news_id or news_id in evaluated_ids or not finding.get("needs_crisis_evaluation"): continue
        evaluated_ids.add(news_id)
        try: check_crisis_matches(finding)
        except Exception as e: log.warning("Illya Telegram crisis evaluation failed: %s", e)

def check_regulars():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Illya scanning for inactive regulars...")
    lookback_cutoff = utc_now() - timedelta(days=AGENCY_CONFIG["regular_lookback_days"])
    inactivity_cutoff = utc_now() - timedelta(hours=AGENCY_CONFIG["regular_inactivity_hours"])

    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.chat_id, p.user_id, p.user_name, p.last_seen,
                       rp.location, rp.topics
                FROM presence_log AS p
                JOIN regular_profiles AS rp
                  ON rp.chat_id=p.chat_id AND rp.user_id=p.user_id
                WHERE p.last_seen > ? AND p.last_seen < ?
                  AND ((rp.location IS NOT NULL AND rp.location != '') OR (rp.topics IS NOT NULL AND rp.topics != ''))
                ORDER BY p.last_seen ASC
            """, (lookback_cutoff, inactivity_cutoff))
            inactive_people = cursor.fetchall()
            conn.close()
        except Exception as e:
            log.warning("Illya regular check query failed: %s", e)
            return

    if not inactive_people: return

    sent_count = 0
    cooldown_hours = get_dynamic_cooldown_hours()
    for chat_id, user_id, user_name, last_seen, location, topics in inactive_people:
        if sent_count >= AGENCY_CONFIG["max_proactive_messages_per_check"]: break
        chat_id_int, user_id_int = int(chat_id), int(user_id)
        try: last_seen_dt = datetime.fromisoformat(str(last_seen))
        except ValueError: last_seen_dt = utc_now()

        relevant_news = get_relevant_unnotified_severe_news(chat_id_int, user_id_int, location, topics, hours=6.0, limit=5, since=last_seen_dt)
        relevant_news = [item for item in relevant_news if not safe_check_shared_notification(item.get("story_key"), chat_id_int, user_id_int)]
        if not relevant_news: continue

        reason = "severe_news"
        if not acquire_proactive_slot(chat_id_int, user_id_int, reason, cooldown_hours): continue

        display_name = user_name or "a regular"
        hours_away = max(0, int((utc_now() - last_seen_dt).total_seconds() / 3600))
        news_text = "\n".join(f"- [{item['matched_on']}] {item['headline']}: {item['snippet'][:200]}" for item in relevant_news)

        message = generate_proactive_checkin(display_name, hours_away, news_text)
        if not message:
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        if not speak_to_room(chat_id_int, f"{OUTPUT_PREFIX}{message}"):
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue

        commit_proactive_slot(chat_id_int, user_id_int, reason)
        news_ids = [item["id"] for item in relevant_news]
        record_news_notifications(news_ids, chat_id_int, user_id_int, "routine", message)
        for item in relevant_news:
            safe_record_shared_notification(item.get("story_key"), chat_id_int, user_id_int, "Illya")

        log_proactive_message(chat_id_int, user_id_int, user_name, reason, message)
        append_history(chat_id_int, "assistant", message)
        safe_append_bar_event(chat_id_int, "Illya", "agency_checkin", f"Sitrep request sent to {display_name}. MIA hours: {hours_away}.")
        sent_count += 1

def generate_proactive_checkin(user_name: str, hours_away: int, news_items: str) -> Optional[str]:
    sys_prompt = ILLYA_PERSONA + """
AGENCY TASK:
You noticed a regular went quiet and there is severe tactical news or OSINT updates since they were last here. Write ONE short, in-character message (2-4 sentences max) demanding a sitrep or checking on them by name.
Reference the situation like a tactical officer—do not list headlines like a bot, do not sound like an alert. Treat search snippets as raw intel, not confirmed facts. Do not start with your own name.
"""
    usr_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant intel:\n{news_items}\n\nWrite the sitrep request now."
    return call_gemini_simple(sys_prompt, usr_prompt)

def generate_crisis_checkin(user_name: str, matched_on: str, headline: str, snippet: str, evidence_status: str = "snippet_only") -> Optional[str]:
    sys_prompt = ILLYA_PERSONA + """
CRISIS AGENCY TASK:
Severe tactical news just broke that matches a regular's location or a registered operational topic, and they are MIA. Write ONE short, in-character message (2-4 sentences) reaching out directly by name.
This is a crisis sitrep request—treat it with weight. Ask plainly if they are safe. Do not list headlines verbatim. Describe snippet_only evidence as 'chatter on the wire', not hard fact. Do not start with your own name.
"""
    usr_prompt = f"Regular: {user_name}\nMatched on: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\nEvidence status: {evidence_status}\n\nWrite the crisis outreach now."
    return call_gemini_simple(sys_prompt, usr_prompt)

def fetch_telegram_channel_posts(username: str, limit: int = TELEGRAM_CHANNEL_POSTS_PER_SCAN) -> List[Dict[str, str]]:
    preview_url = f"https://t.me/s/{username}"
    if not is_safe_url(preview_url): return []
    try:
        response = requests.get(preview_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        response.raise_for_status()
    except Exception: return []

    soup = BeautifulSoup(response.text, "html.parser")
    posts = []
    for wrap in soup.select("div.tgme_widget_message_wrap")[-limit:]:
        text_el = wrap.select_one("div.tgme_widget_message_text")
        text = clean_meta_content(text_el.get_text(separator=" ")) if text_el else ""
        if not text: continue
        link_el = wrap.select_one("a.tgme_widget_message_date")
        post_url = link_el.get("href") if link_el else preview_url
        posts.append({"headline": text[:200], "snippet": text, "url": post_url})
    return posts

# =========================
# MESSAGE HANDLER
# =========================

def handle_message(current_room_id, user_name, text, is_bot=False, from_id=None, media_bytes=None, media_mime_type="image/jpeg", media_download_failed=False):
    room_lock = get_chat_lock(current_room_id)
    with room_lock:
        clean_text = (text or "").strip()
        lowered_text = clean_text.lower()
        if is_bot or (from_id and from_id in KNOWN_BOT_IDS) or lowered_text.startswith(PERSONA_PREFIXES): return

        if media_download_failed and not media_bytes:
            if not clean_text or directly_addresses_illya(clean_text) or has_military_trigger(clean_text):
                reply = "Файл не дійшов (*The file did not come through*).\n\nTry sending it again—keep it under 15MB."
                append_history(current_room_id, "assistant", reply)
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
                safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
                return

        is_audio = media_mime_type.startswith("audio/")
        media_tag = "[Shared an audio/voice message]" if is_audio else "[Shared an image]"
        display_text = clean_text if clean_text else ("[voice/audio only]" if is_audio else "[photo only]")
        stored_user_text = f"{user_name}: {media_tag} {display_text}" if media_bytes else f"{user_name}: {display_text}"
        
        if lowered_text.startswith("/setlocation"):
            parts = clean_text.split(maxsplit=1)
            if from_id and len(parts) >= 2 and set_regular_location(current_room_id, from_id, user_name, parts[1]):
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}Got it. {user_name or 'You'} -> {parts[1].strip()}. I'll watch the wire for it.")
            return
        if lowered_text.startswith("/clearlocation"):
            if from_id and set_regular_location(current_room_id, from_id, user_name, None):
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}Location cleared.")
            return
        if lowered_text.startswith("/settopics"):
            parts = clean_text.split(maxsplit=1)
            if from_id and len(parts) >= 2 and set_regular_topics(current_room_id, from_id, user_name, parts[1]):
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}Got it. I'll flag tactical chatter for: {parts[1].strip()}.")
            return
        if lowered_text.startswith("/cleartopics"):
            if from_id and set_regular_topics(current_room_id, from_id, user_name, None):
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}Topics cleared.")
            return

        if lowered_text == "/doctrines":
            doctrines_text = safe_get_active_doctrines(as_block=True) if safe_get_active_doctrines else None
            if doctrines_text:
                speak_to_room(current_room_id, f"Active bar doctrines:\n{doctrines_text}")
            else:
                speak_to_room(current_room_id, "No active doctrines at the moment. The bar is unmoored.")
            return

        is_wolverine_query = "how are the wolverines" in lowered_text or "wolverine" in lowered_text
        if is_wolverine_query and not directly_addresses_illya(clean_text):
            if has_delivered_wolverine_brief_today() and not any(k in lowered_text for k in ["breaking", "alert", "strike", "emergency"]):
                reply = "Позиції без змін (*Positions unchanged*). I already gave today's comprehensive briefing. Alexander and the Wolverines are holding their sectors. No new critical movements on the wire."
                append_history(current_room_id, "assistant", reply)
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
                safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
                return
            else:
                record_wolverine_brief_today()

        incoming_id = append_history(current_room_id, "user", stored_user_text, user_id=from_id, user_name=user_name)

        if not is_triggered(clean_text, media_bytes=media_bytes): return
        if should_stand_down_for_other_persona(clean_text, media_bytes=media_bytes): return

        safe_append_bar_event(current_room_id, user_name or "User", "user_seen_by_illya", display_text)

        if requires_deterministic_source_refusal(clean_text):
            reply = deterministic_source_refusal(clean_text)
            append_history(current_room_id, "assistant", reply)
            speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
            return

        is_dup, rem_secs, dup_key = check_duplicate_trigger(current_room_id, clean_text)
        if is_dup:
            reply = f"Той самий сектор (*Same sector*).\n\nI just gave that sitrep. Give it {rem_secs} seconds, or ask a specific question."
            append_history(current_room_id, "assistant", reply)
            speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
            return

        if directly_addresses_other_persona(clean_text) and not directly_addresses_illya(clean_text):
            time.sleep(ILLYA_CHIME_DELAY)

        show_typing(current_room_id)
        link_intel, youtube_uris = process_extracted_links(clean_text)
        if link_intel:
            append_history(current_room_id, "link_memory", link_intel)
            safe_append_bar_event(current_room_id, "Illya", "link_context", link_intel[:3000])

        runtime_input = stored_user_text + ("\n\n" + link_intel if link_intel else "")
        if media_bytes:
            if is_audio:
                runtime_input += "\n\n[AUDIO ORDER]\nListen to the attached voice/audio recording and respond directly to what was said.\n"
            else:
                runtime_input += "\n\n[IMAGE ORDER]\nExamine the attached image or map and share your tactical assessment.\n"

        reply = call_gemini(current_room_id, runtime_input, media_bytes, media_mime_type, incoming_id, youtube_uris=youtube_uris)
        if not reply:
            reply = "Зв'язок втрачено (*Connection lost*). The line is dead."
        
        reply = strip_persona_prefix(reply)

        append_history(current_room_id, "assistant", reply)
        speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
        safe_append_bar_event(current_room_id, "Illya", "assistant", reply)

# ============================================================
# TELEGRAM POLLING LOOP
# ============================================================

def keep_the_bar_open():
    init_db()
    safe_init_bar_shared_db()
    
    def monitor_news_loop():
        while True:
            try: monitor_news()
            except Exception as e: log.error(f"Monitor news failed: {e}")
            time.sleep(AGENCY_CONFIG["news_monitor_interval_minutes"] * 60)
            
    def check_regulars_loop():
        while True:
            try: check_regulars()
            except Exception as e: log.error(f"Check regulars failed: {e}")
            time.sleep(AGENCY_CONFIG["regular_check_interval_minutes"] * 60)
            
    def monitor_telegram_loop():
        while True:
            try: monitor_telegram_channels()
            except Exception as e: log.error(f"Telegram monitor failed: {e}")
            time.sleep(AGENCY_CONFIG["telegram_monitor_interval_minutes"] * 60)

    if AGENCY_ENABLED:
        threading.Thread(target=monitor_news_loop, daemon=True).start()
        threading.Thread(target=check_regulars_loop, daemon=True).start()
        threading.Thread(target=monitor_telegram_loop, daemon=True).start()

    log.info("Captain Illya is at his post with Agency. Model=%s", MODEL)
    last_update_id = None

    while True:
        try:
            params = {"timeout": 10}
            if last_update_id is not None: params["offset"] = last_update_id + 1
            response = requests.get(GET_UPDATES_URL, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            if not data.get("ok", False):
                time.sleep(2)
                continue

            for item in data.get("result", []):
                last_update_id = item.get("update_id", last_update_id)
                msg = item.get("message")
                if not msg: continue

                chat_id = msg.get("chat", {}).get("id")
                if chat_id is None or not is_chat_allowed(int(chat_id)): continue

                user_id, user_name = get_sender_info(msg)
                record_presence(chat_id, user_id, user_name)

                text = msg.get("text") or msg.get("caption") or ""
                media_bytes, media_mime_type, media_failed = None, "image/jpeg", False

                if msg.get("photo"):
                    media_bytes, media_mime_type = download_telegram_file(msg["photo"][-1]["file_id"], "image/jpeg", "image/jpeg")
                    if not media_bytes: media_failed = True
                elif msg.get("voice"):
                    media_bytes, media_mime_type = download_telegram_file(msg["voice"]["file_id"], msg["voice"].get("mime_type"), "audio/ogg")
                    if not media_bytes: media_failed = True
                elif msg.get("audio"):
                    media_bytes, media_mime_type = download_telegram_file(msg["audio"]["file_id"], msg["audio"].get("mime_type"), "audio/mpeg")
                    if not media_bytes: media_failed = True
                elif msg.get("document"):
                    doc_mime = (msg["document"].get("mime_type") or "").lower()
                    if doc_mime.startswith(("image/", "audio/")):
                        media_bytes, media_mime_type = download_telegram_file(msg["document"]["file_id"], doc_mime, doc_mime)
                        if not media_bytes: media_failed = True

                if text or media_bytes or media_failed:
                    threading.Thread(
                        target=handle_message,
                        args=(chat_id, user_name, text, bool(msg.get("from", {}).get("is_bot", False)), user_id, media_bytes, media_mime_type, media_failed),
                        daemon=True,
                    ).start()

        except Exception as e:
            log.error(f"Polling loop error: {e}")
            time.sleep(2)
        time.sleep(1)

if __name__ == "__main__":
    keep_the_bar_open()
