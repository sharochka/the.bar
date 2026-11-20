#!/usr/bin/env python3
"""
giles.py — Giles with FULL AGENCY + VECTOR MEMORY + AMBIENT INTELLIGENCE (v7.1)
A scholarly regular at the.bar who speaks when history, literature, classics, philosophy,
archives, lore, or AI research come up — even when not directly addressed.

Requires: pip install anthropic requests beautifulsoup4 youtube-transcript-api ddgs apscheduler sentence-transformers faiss-cpu wikipedia
"""

import os
import sys
import base64
import time
import random
import json
import re
import socket
import sqlite3
import logging
import threading
import ipaddress
import hashlib
import wikipedia
import numpy as np
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urljoin, urlunparse, parse_qsl, urlencode
from typing import Optional, Dict, List, Any

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
import anthropic
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("giles")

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
        safe_get_active_doctrines,
    )
except Exception as e:
    init_bar_shared_db = None
    append_bar_event = None
    get_recent_bar_events = None
    check_shared_notification = None
    record_shared_notification = None
    safe_get_active_doctrines = None
    log.warning(f"Could not import shared bar memory: {e}")

# ============================================================
# AMBIENT INTELLIGENCE — Expanded Giles Topics & Weighted Scoring
# ============================================================

GILES_TOPIC_CATEGORIES = {
    "history_archives": {
        "weight": 1.00,
        "terms": [
            "history", "historical", "historian", "historiography", "archive", "archives",
            "archival", "primary source", "primary sources", "manuscript", "manuscripts",
            "codex", "folio", "marginalia", "annotation", "footnote", "footnotes",
            "bibliography", "citation", "cite", "precedent", "antiquity", "medieval",
            "renaissance", "enlightenment", "victorian", "cold war", "soviet", "empire",
            "imperial", "dynasty", "treaty", "chronicle", "annals", "archaeology",
            "paleography", "provenance", "revisionism", "censorship", "banned books",
        ],
    },
    "literature_classics": {
        "weight": 0.95,
        "terms": [
            "book", "books", "novel", "literature", "literary", "author", "poet", "poetry",
            "poem", "verse", "prose", "fiction", "nonfiction", "essay", "treatise",
            "monograph", "tome", "volume", "canon", "classic", "classics", "shakespeare",
            "dostoevsky", "tolstoy", "gogol", "bulgakov", "orwell", "huxley", "borges",
            "eco", "umberto eco", "dante", "homer", "virgil", "ovid", "plato", "aristotle",
            "stoic", "stoicism", "tragedy", "satire", "allegory", "metaphor", "rhetoric",
            "translation", "translator", "philology", "etymology", "latin", "greek",
            "old church slavonic", "grammar", "syntax", "lexicon", "library", "librarian",
        ],
    },
    "philosophy_ideas": {
        "weight": 0.90,
        "terms": [
            "philosophy", "philosophical", "epistemology", "ontology", "metaphysics",
            "ethics", "logic", "fallacy", "strawman", "false equivalence", "sophistry",
            "dialectic", "thesis", "antithesis", "synthesis", "theory", "argument",
            "premise", "syllogism", "paradox", "nihilism", "existentialism", "humanism",
            "doctrine", "dogma", "heresy", "orthodoxy", "ideology", "totalitarian",
            "totalitarianism", "authoritarian", "authoritarianism", "fascism",
            "propaganda", "disinformation", "misinformation", "semiotics", "hermeneutics",
        ],
    },
    "folklore_occult_lore": {
        "weight": 1.05,
        "terms": [
            "vampire", "vampires", "demon", "demons", "hellmouth", "slayer", "watcher",
            "watchers council", "sunnydale", "buffy", "apocalypse", "prophecy", "omen",
            "myth", "mythology", "folklore", "legend", "occult", "esoteric", "esoterica",
            "ritual", "grimoire", "incantation", "curse", "haunted", "ghost", "specter",
            "supernatural", "pagan", "alchemy", "hermetic", "tarot", "astrology",
        ],
    },
    "ai_research_academia": {
        "weight": 0.95,
        "terms": [
            "ai news", "artificial intelligence", "new model", "model release", "model drop",
            "llm", "anthropic", "openai", "deepmind", "claude", "gpt", "gemini",
            "chatgpt", "karpathy", "lecun", "pytorch", "paper", "arxiv", "preprint",
            "peer review", "benchmark", "evals", "alignment", "interpretability",
            "mechanistic interpretability", "reasoning", "training run", "weights",
        ],
    },
}

AMBIENT_THRESHOLD_GILES = float(os.getenv("AMBIENT_THRESHOLD_GILES", "0.85"))
AMBIENT_COOLDOWN_MINUTES_GILES = int(os.getenv("AMBIENT_COOLDOWN_MINUTES_GILES", "4"))

def _term_present_giles(term: str, text_lower: str) -> bool:
    term_lower = term.casefold()
    if len(term_lower) <= 4 or term_lower in {"book", "books", "myth", "lore", "paper", "cite", "latin", "greek"}:
        return bool(re.search(r"\b" + re.escape(term_lower) + r"\b", text_lower))
    return term_lower in text_lower

def compute_relevance_score_giles(text: str) -> float:
    text_lower = (text or "").casefold()
    if not text_lower.strip():
        return 0.0

    score = 0.0
    matched_categories = []
    for category, spec in GILES_TOPIC_CATEGORIES.items():
        hits = sum(_term_present_giles(term, text_lower) for term in spec["terms"])
        if hits:
            # 1 hit gives ~0.55 * weight; 2 hits gives ~0.88 * weight (crosses 0.85 threshold)
            cat_score = spec["weight"] * min(1.15, 0.55 + 0.33 * (hits - 1))
            score += cat_score
            matched_categories.append(category)

    # Bonus for analytical or questioning framing
    if re.search(r"\b(?:why|how|origin|origins|meaning|difference between|actually|technically|historically|etymology|source)\b", text_lower):
        score += 0.25

    # Cross-domain scholarly curiosity (e.g., history + AI or philosophy + literature)
    if len(matched_categories) >= 2:
        score += 0.20

    return round(score, 3)

# ============================================================
# ENVIRONMENT CONFIG
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

if not TELEGRAM_TOKEN or not ANTHROPIC_API_KEY:
    log.critical("FATAL STARTUP FAILURE: TELEGRAM_TOKEN or ANTHROPIC_API_KEY missing.")
    sys.exit(1)

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5").strip() or "claude-sonnet-5"
FALLBACK_MODEL = os.getenv("GILES_FALLBACK_MODEL", "claude-haiku-4-5-20251001").strip()
DB_PATH = os.getenv("GILES_DB_PATH", "giles_memory.db")
# Defaulted to empty string so Telegram sender name is not duplicated inside message text
OUTPUT_PREFIX = os.getenv("GILES_OUTPUT_PREFIX", "")

MAX_RECENT_TURNS = int(os.getenv("GILES_MAX_RECENT_TURNS", "14"))
MAX_MEMORY_RESULTS = int(os.getenv("GILES_MAX_MEMORY_RESULTS", "6"))
MAX_REPLY_TOKENS = int(os.getenv("GILES_MAX_REPLY_TOKENS", "4096"))
MAX_TOOL_ROUNDS = int(os.getenv("GILES_MAX_TOOL_ROUNDS", "3"))
MAX_LINK_CHARS = int(os.getenv("GILES_MAX_LINK_CHARS", "6000"))
MAX_LINK_INTEL_CHARS = int(os.getenv("GILES_MAX_LINK_INTEL_CHARS", "12000"))
MAX_URLS_PER_MESSAGE = int(os.getenv("GILES_MAX_URLS_PER_MESSAGE", "5"))
MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE = int(os.getenv("GILES_MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE", "1"))
MAX_RUNTIME_INPUT_CHARS = int(os.getenv("GILES_MAX_RUNTIME_INPUT_CHARS", "24000"))
MAX_IMAGE_BYTES = int(os.getenv("GILES_MAX_IMAGE_BYTES", "7000000"))
GILES_CHIME_DELAY = float(os.getenv("GILES_CHIME_DELAY", "3.0"))
MAX_WEBPAGE_BYTES = int(os.getenv("GILES_MAX_WEBPAGE_BYTES", "3000000"))
MAX_REDIRECT_HOPS = int(os.getenv("GILES_MAX_REDIRECT_HOPS", "4"))

GILES_RESPOND_TO_ALL_LINKS = os.getenv("GILES_RESPOND_TO_ALL_LINKS", "1").strip().lower() not in {"0", "false", "no", "off"}

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
YOUTUBE_LANGUAGES = [lang.strip() for lang in os.getenv("GILES_YOUTUBE_LANGUAGES", "en,uk,ru").split(",") if lang.strip()]

GILES_EFFORT = os.getenv("GILES_EFFORT", "high").strip().lower()
if GILES_EFFORT not in {"low", "medium", "high", "xhigh", "max"}:
    GILES_EFFORT = "high"

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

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

GILES_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling", "ceasefire", "sanctions", "NATO",
    "coup", "martial law", "crackdown", "authoritarian", "censorship", "telegram"
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling",
    "coup", "martial law", "crackdown",
}

GILES_AI_ACCOUNTS = [
    {"handle": "AnthropicAI", "label": "Anthropic"},
    {"handle": "OpenAI", "label": "OpenAI"},
    {"handle": "GoogleDeepMind", "label": "Google DeepMind"},
    {"handle": "PyTorch", "label": "PyTorch"},
    {"handle": "karpathy", "label": "Andrej Karpathy"},
    {"handle": "ylecun", "label": "Yann LeCun"},
    {"handle": "soumithchintala", "label": "Soumith Chintala"},
    {"handle": "rasbt", "label": "Sebastian Raschka"},
    {"handle": "hwchase17", "label": "Harrison Chase"},
    {"handle": "simonw", "label": "Simon Willison"},
    {"handle": "jeremyphoward", "label": "Jeremy Howard"},
    {"handle": "fchollet", "label": "François Chollet"},
    {"handle": "mattshumer_", "label": "Matt Schumer"},
]

TELEGRAM_CHANNELS = [
    {"username": "pilotblog", "label": "Denys Davydov / Pilot Blog"},
    {"username": "GeneralStaffZSU", "label": "General Staff of the Armed Forces of Ukraine (official)"},
    {"username": "V_Zelenskiy_official", "label": "President Zelensky (official)"},
    {"username": "raketa_trevoga", "label": "Чому тривога | Радар (air-raid alert reasoning)"},
    {"username": "ukrbavovna", "label": "Бавовна (strike/explosion reporting)"},
    {"username": "kyiv_n", "label": "КС: новини Київ (Kyiv city news)"},
    {"username": "kievinfo_kyiv", "label": "Київ ІНФО (Kyiv breaking news)"},
    {"username": "lossolomas_kyiv", "label": "LOS SOLOMAS . КИЇВ (Kyiv community/lifestyle)"},
    {"username": "army_tv", "label": "АРМІЯ TV (official Armed Forces media)"},
]
TELEGRAM_CHANNEL_POSTS_PER_SCAN = int(os.getenv("GILES_TELEGRAM_POSTS_PER_SCAN", "5"))

GET_UPDATES_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
SEND_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
ACTION_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
FILE_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile"
DOWNLOAD_URL = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/"

DEFAULT_ALLOWED_CHAT_IDS = {-1004499481279}
_ALLOWED_CHAT_IDS_RAW = os.getenv("ALLOWED_CHAT_IDS", "").strip()

if _ALLOWED_CHAT_IDS_RAW:
    try: ALLOWED_CHAT_IDS = {int(x.strip()) for x in _ALLOWED_CHAT_IDS_RAW.split(",") if x.strip()}
    except ValueError:
        log.critical("FATAL: ALLOWED_CHAT_IDS must be comma-separated integers.")
        sys.exit(1)
else:
    ALLOWED_CHAT_IDS = set(DEFAULT_ALLOWED_CHAT_IDS)

ALLOW_UNRESTRICTED_CHATS = os.getenv("ALLOW_UNRESTRICTED_CHATS", "false").lower() in ("true", "1", "yes")

def is_chat_allowed(chat_id: int) -> bool:
    return ALLOW_UNRESTRICTED_CHATS or int(chat_id) in ALLOWED_CHAT_IDS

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
PERSONA_PREFIXES = ("shifu:", "tim:", "illya:", "giles:", "starsky:")

SPEAKER_LABEL_RE = re.compile(
    r"^(?:[\s\*_\[#>-])*(?:(?:Professor|Mr\.?|Watcher|Captain|Officer|Master|Bartender)\s+)?"
    r"(?:Giles|Rupert|Tim|Illya|Starsky|Shifu)"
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
            log.info("Loading sentence transformer model for Giles...")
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
dns_patch_lock = threading.Lock()
proactive_tracker_lock = threading.Lock()
proactive_tracker = {}
proactive_inflight = set()

def get_chat_lock(chat_id):
    with global_lock: return chat_locks.setdefault(chat_id, threading.Lock())

def _ensure_column(cursor, table, column, coltype):
    cursor.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing: cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")

def normalize_story_key(url, headline):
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

def make_content_hash(headline, snippet):
    return hashlib.sha256(f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")).hexdigest()

def safe_init_bar_shared_db():
    if init_bar_shared_db is None: return
    try:
        init_bar_shared_db()
        log.info("Shared bar memory initialized.")
    except Exception as e: log.warning(f"Shared bar memory init failed: {e}")

def safe_append_bar_event(chat_id, actor, role, content):
    if append_bar_event is None: return None
    try: return append_bar_event(chat_id, actor, role, content)
    except Exception as e: log.warning(f"Shared bar memory write failed: {e}"); return None

def safe_get_recent_bar_events(chat_id, limit=12, exclude_actor=None):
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

def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)

sqlite3.register_adapter(datetime, lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f"))

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL)")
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

        cursor.execute("DROP INDEX IF EXISTS idx_news_cache_url")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_cache_story_key ON news_cache(story_key) WHERE story_key IS NOT NULL AND story_key != ''")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_news_notifications_person ON news_notifications(chat_id, user_id, delivered_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_presence_last_seen ON presence_log(last_seen)")

        conn.commit()
        conn.close()

def append_history(chat_id, role, content):
    if not content: return None
    stamp = local_timestamp()
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO messages (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)", (chat_id, role, content, stamp))
            message_id = cursor.lastrowid
            cursor.execute("INSERT INTO message_fts (content, chat_id, role, created_at, message_id) VALUES (?, ?, ?, ?, ?)", (content, chat_id, role, stamp, message_id))
            conn.commit()
            conn.close()
            
            if VECTOR_MEMORY.enabled and role in ("user", "assistant", "link_memory", "tool_memory"):
                VECTOR_MEMORY.add_memory(content, {"chat_id": chat_id, "role": role})
                
            return message_id
        except Exception as e:
            log.error(f"Database write failure for chat {chat_id}: {e}")
            return None

def get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if before_id:
                cursor.execute("SELECT role, content FROM messages WHERE chat_id = ? AND id < ? AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (chat_id, before_id, limit))
            else:
                cursor.execute("SELECT role, content FROM messages WHERE chat_id = ? AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (chat_id, limit))
            rows = cursor.fetchall()
            conn.close()
            cleaned = []
            for role, content in reversed(rows):
                if not content: continue
                clean_c = strip_persona_prefix(content) if role == "assistant" else content
                cleaned.append({"role": role, "content": clean_c})
            return cleaned
        except Exception: return []

def build_fts_query(text):
    clean = re.sub(r"[^\w\s]", " ", text.lower())
    tokens = clean.split()
    stop_words = {"the", "and", "for", "but", "with", "this", "that", "what", "when", "where", "why", "how", "who", "are", "was", "were", "did", "does", "has", "have", "had", "you", "your", "giles", "http", "https", "com", "www", "from", "into", "about", "would", "could", "should", "history", "archive", "archives", "scholar", "intellectual"}
    useful = [t for t in tokens if len(t) >= 3 and t not in stop_words and t.upper() not in {"AND", "OR", "NOT", "NEAR"}][:14]
    return " OR ".join(useful) if useful else ""

def search_memory(chat_id, query, limit=MAX_MEMORY_RESULTS, exclude_message_id=None):
    vector_context = ""
    if VECTOR_MEMORY.enabled:
        try:
            v_results = VECTOR_MEMORY.search(query, k=limit)
            if v_results:
                vector_context = "\n".join(f"[vector] {r['content'][:200]}..." for r in v_results) + "\n"
        except Exception: pass
        
    fts_query = build_fts_query(query)
    fts_context = ""
    if fts_query:
        with db_lock:
            try:
                conn = sqlite3.connect(DB_PATH)
                cursor = conn.cursor()
                if exclude_message_id:
                    cursor.execute("SELECT role, content, created_at FROM message_fts WHERE chat_id = ? AND message_fts MATCH ? AND message_id != ? ORDER BY bm25(message_fts) LIMIT ?", (chat_id, fts_query, exclude_message_id, limit))
                else:
                    cursor.execute("SELECT role, content, created_at FROM message_fts WHERE chat_id = ? AND message_fts MATCH ? ORDER BY bm25(message_fts) LIMIT ?", (chat_id, fts_query, limit))
                rows = cursor.fetchall()
                conn.close()
                if rows:
                    fts_context = "\n".join(f"[{created_at}] {role}: {content[:1200]}" for role, content, created_at in rows)
            except Exception: pass

    return vector_context + fts_context

# =========================
# REGULAR PROFILES
# =========================

def set_regular_location(chat_id, user_id, user_name, location):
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

def set_regular_topics(chat_id, user_id, user_name, topics):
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

# =========================
# PRESENCE TRACKING
# =========================

def record_presence(chat_id, user_id, user_name):
    if user_id is None: return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO presence_log (chat_id, user_id, user_name, last_seen) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name = excluded.user_name, last_seen = CURRENT_TIMESTAMP", (chat_id, user_id, user_name))
            conn.commit()
            conn.close()
        except Exception: pass

def get_last_seen(chat_id, user_id):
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

# =========================
# AGENCY: LOGGING & SETTINGS
# =========================

def log_agent_decision(trigger_type, reasoning, action_taken, outcome=""):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_decisions (trigger_type, reasoning, action_taken, outcome) VALUES (?, ?, ?, ?)", (trigger_type, reasoning, action_taken, outcome))
            conn.commit()
            conn.close()
            return cursor.lastrowid
        except Exception: return None

def get_agent_setting(key, default):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception: return default

def set_agent_setting(key, value):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            conn.commit()
            conn.close()
        except Exception: pass

def get_dynamic_cooldown_hours():
    try: return float(get_agent_setting("proactive_cooldown_hours", str(AGENCY_CONFIG["proactive_cooldown_hours_base"])))
    except ValueError: return AGENCY_CONFIG["proactive_cooldown_hours_base"]

def _proactive_key(chat_id, user_id, reason): return f"{chat_id}:{user_id}:{reason}"

def acquire_proactive_slot(chat_id, user_id, reason, cooldown_hours=None):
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

def release_proactive_slot(chat_id, user_id, reason):
    with proactive_tracker_lock: proactive_inflight.discard(_proactive_key(chat_id, user_id, reason))

def commit_proactive_slot(chat_id, user_id, reason):
    key = _proactive_key(chat_id, user_id, reason)
    with proactive_tracker_lock:
        proactive_inflight.discard(key)
        proactive_tracker[key] = time.time()

def log_proactive_message(chat_id, user_id, user_name, reason, message):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO proactive_log (chat_id, user_id, user_name, trigger_reason, message_sent) VALUES (?, ?, ?, ?, ?)", (chat_id, user_id, user_name, reason, message))
            conn.commit()
            conn.close()
            return True
        except Exception: return False

def has_news_notification(news_id, chat_id, user_id):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM news_notifications WHERE news_id = ? AND chat_id = ? AND user_id = ? LIMIT 1", (news_id, chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception: return True

def record_news_notification(news_id, chat_id, user_id, notification_type, message):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent) VALUES (?, ?, ?, ?, ?)", (news_id, chat_id, user_id, notification_type, message))
            conn.commit()
            conn.close()
            return cursor.rowcount > 0
        except Exception: return False

def record_news_notifications(news_ids, chat_id, user_id, notification_type, message):
    unique_ids = sorted({int(n) for n in news_ids if n is not None})
    if not unique_ids: return False
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.executemany("INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent) VALUES (?, ?, ?, ?, ?)", [(n, chat_id, user_id, notification_type, message) for n in unique_ids])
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

def send_telegram(chat_id, text):
    if not text or not is_chat_allowed(int(chat_id)): return False
    try:
        for chunk in split_message(text):
            res = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=10)
            if res.status_code != 200 or not res.json().get("ok", False): return False
            time.sleep(0.2)
        return True
    except Exception as e:
        log.error(f"Telegram send failure for chat {chat_id}: {e}")
        return False

def speak_to_room(chat_id, text):
    return send_telegram(chat_id, text)

SUPPORTED_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}

def guess_image_mime_type(file_path, declared_mime_type=None):
    if declared_mime_type in SUPPORTED_IMAGE_MIME_TYPES: return declared_mime_type
    lower = (file_path or "").lower()
    if lower.endswith((".jpg", ".jpeg")): return "image/jpeg"
    if lower.endswith(".png"): return "image/png"
    if lower.endswith(".gif"): return "image/gif"
    if lower.endswith(".webp"): return "image/webp"
    return "image/jpeg"

def download_telegram_image(file_id, declared_mime_type=None):
    try:
        res = requests.get(FILE_URL, params={"file_id": file_id}, timeout=10)
        res.raise_for_status()
        data = res.json()
        if not data.get("ok"): return None, None, f"Telegram getFile error: {data}"
        file_path = data.get("result", {}).get("file_path")
        if not file_path: return None, None, "No file_path returned."
        mime_type = guess_image_mime_type(file_path, declared_mime_type)
        if mime_type not in SUPPORTED_IMAGE_MIME_TYPES: return None, None, f"Unsupported MIME: {mime_type}"
        file_res = requests.get(f"{DOWNLOAD_URL}{file_path}", timeout=20)
        file_res.raise_for_status()
        image_bytes = file_res.content
        if not image_bytes: return None, None, "Empty image."
        if len(image_bytes) > MAX_IMAGE_BYTES: return None, None, "Image too large."
        return image_bytes, mime_type, None
    except Exception as e: return None, None, str(e)

def build_claude_user_content(runtime_input, photo_bytes=None, photo_mime_type="image/jpeg"):
    if not photo_bytes: return runtime_input
    encoded = base64.b64encode(photo_bytes).decode("ascii")
    return [
        {"type": "image", "source": {"type": "base64", "media_type": photo_mime_type, "data": encoded}},
        {"type": "text", "text": runtime_input + "\n\n[ATTACHED IMAGE]\nAnalyze the current Telegram image directly. Separate visible facts from interpretation. Read visible text carefully."}
    ]

# ============================================================
# SEARCH TOOLS
# ============================================================

def format_search_results(results, source_label):
    if not results: return None
    now = datetime.now().strftime("%B %d, %Y %I:%M %p")
    cards = [f"Source {i}:\nTitle: {r.get('title', 'No title')}\nURL: {r.get('href', 'No URL')}\nSnippet: {r.get('body', 'No snippet')}" for i, r in enumerate(results, 1)]
    return "\n\n".join(cards) + f"\n\nSearch completed: {now}\nSearch source: {source_label}\n\nInstruction to Giles: Cite source names or URLs plainly."

def _run_ddgs_search(query, max_results=5, timelimit=None):
    kwargs = {"max_results": max_results, "backend": "lite"}
    if timelimit: kwargs["timelimit"] = timelimit
    last_error = None
    for attempt in range(2):
        try: return list(DDGS().text(query, **kwargs)), None
        except Exception as e:
            last_error = e
            if attempt < 1: time.sleep(1.5)
    return None, last_error

def search_recent_news(query):
    results, error = _run_ddgs_search(query, max_results=5, timelimit="w")
    if error is not None: return f"Recent search failed: {error}"
    if not results: return "No recent news found in the last 7 days."
    return format_search_results(results, "DuckDuckGo/DDGS, 7-day filter") or "Recent search returned no usable results."

def search_general_web(query):
    results, error = _run_ddgs_search(query, max_results=5)
    if error is not None: return f"General search failed: {error}"
    if not results: return "No general web results found."
    return format_search_results(results, "DuckDuckGo/DDGS general search") or "General search returned no usable results."

def search_ai_news(query):
    terms = (query or "").strip()
    all_results, seen_urls = [], set()
    for account in GILES_AI_ACCOUNTS:
        scoped_query = f'site:x.com/{account["handle"]} {terms}'.strip()
        results, error = _run_ddgs_search(scoped_query, max_results=3, timelimit="w")
        if error is not None or not results: continue
        for res in results:
            href = res.get("href", "")
            if href and href in seen_urls: continue
            seen_urls.add(href)
            res["title"] = f"[{account['label']}] {res.get('title', 'No title')}"
            all_results.append(res)
    if not all_results: return "No recent posts found from the followed AI accounts."
    return format_search_results(all_results[:10], "DuckDuckGo/DDGS AI Accounts") or "AI-news search returned no usable results."

def search_wikipedia(query):
    try:
        result = wikipedia.summary(query, sentences=5)
        return f"[WIKIPEDIA EXTRACT]\nTarget: {query}\nSummary: {result}"
    except wikipedia.exceptions.DisambiguationError as e: return f"Disambiguation Error: '{query}' is too broad. Try: {', '.join(e.options[:5])}"
    except wikipedia.exceptions.PageError: return f"Page Error: Nothing found on Wikipedia for '{query}'."
    except Exception as e: return f"Wikipedia API Error: {str(e)}"

TOOLS_SCHEMAS = [
    {"name": "search_recent_news", "description": "Search recent news, current events, political developments, war updates.", "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "The specific query."}}, "required": ["query"]}},
    {"name": "search_general_web", "description": "Search general background, historical facts, definitions.", "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "The specific query."}}, "required": ["query"]}},
    {"name": "search_wikipedia", "description": "Search Wikipedia directly for historical facts.", "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "The topic."}}, "required": ["query"]}},
    {"name": "search_ai_news", "description": "Search for AI industry news from specific X accounts.", "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "Optional topic."}}, "required": ["query"]}},
]

def dispatch_tool_call(tool_name, tool_input):
    query = tool_input.get("query", "") if isinstance(tool_input, dict) else ""
    if tool_name == "search_recent_news": return search_recent_news(query)
    if tool_name == "search_general_web": return search_general_web(query)
    if tool_name == "search_wikipedia": return search_wikipedia(query)
    if tool_name == "search_ai_news": return search_ai_news(query)
    return f"Unknown tool requested: {tool_name}"

# ============================================================
# LINK INTELLIGENCE & YOUTUBE
# ============================================================

def normalize_url(url): return (url or "").strip().rstrip(".,)]}>\"'")
def contains_url(text): return bool(re.search(r"https?://\S+", text or ""))

def extract_youtube_id(url):
    try:
        parsed = urlparse(normalize_url(url))
        host, path_parts = (parsed.hostname or "").lower().removeprefix("www."), [p for p in parsed.path.split("/") if p]
        if host == "youtu.be" and path_parts: return path_parts[0] if re.fullmatch(r"[0-9A-Za-z_-]{11}", path_parts[0]) else None
        if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}: return None
        if parsed.path == "/watch":
            match = re.search(r"(?:^|&)v=([0-9A-Za-z_-]{11})(?:&|$)", parsed.query)
            return match.group(1) if match else None
        if path_parts and path_parts[0] in {"embed", "shorts", "live", "v"} and len(path_parts) >= 2:
            if re.fullmatch(r"[0-9A-Za-z_-]{11}", path_parts[1]): return path_parts[1]
    except Exception: pass
    for pat in [r"(?:v=)([0-9A-Za-z_-]{11})", r"(?:youtu\.be/)([0-9A-Za-z_-]{11})", r"(?:embed/|shorts/|live/)([0-9A-Za-z_-]{11})"]:
        match = re.search(pat, url or "")
        if match: return match.group(1)
    return None

def is_youtube_noise_url(url):
    try:
        parsed, host = urlparse(normalize_url(url)), (urlparse(url).hostname or "").lower()
        if "youtube.com" not in host and "youtu.be" not in host: return False
        return (parsed.path or "").lower().startswith("/hashtag") or (parsed.path or "").lower().startswith("/redirect")
    except Exception: return False

def canonical_url_key(url):
    normalized = normalize_url(url)
    v_id = extract_youtube_id(normalized)
    if v_id: return f"youtube:{v_id}"
    try:
        parsed = urlparse(normalized)
        return f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}{(parsed.path or '/').rstrip('/') or '/'}"
    except Exception: return normalized

def collect_relevant_urls(message_text):
    raw_urls = re.findall(r"https?://\S+", message_text or "")
    seen, kept, skipped_noise, skipped_dupes = set(), [], 0, 0
    for raw_url in raw_urls:
        url = normalize_url(raw_url)
        if not url: continue
        if is_youtube_noise_url(url): skipped_noise += 1; continue
        key = canonical_url_key(url)
        if key in seen: skipped_dupes += 1; continue
        seen.add(key); kept.append(url)
        if len(kept) >= MAX_URLS_PER_MESSAGE: break
    return kept, len(raw_urls), skipped_dupes, skipped_noise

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
    except Exception as e:
        log.warning(f"Transcript fetch failed for {video_id}: {e}")
        
    metadata = get_youtube_video_metadata(video_id)
    if metadata:
        result["status"] = "metadata_only"
        result["metadata"] = metadata
    else: result["status"] = "unavailable"
    return result

def summarize_youtube_transcript(transcript_text: str) -> str:
    if not transcript_text or len(transcript_text) < 100: return transcript_text
    truncated = transcript_text[:8000]
    system_prompt = (
        "You are Giles, a scholarly regular at the bar. Summarize the following YouTube transcript "
        "in 3-4 sentences. Capture the core thesis, key historical or intellectual facts, and conclusion. "
        "Be dry, precise, and academically rigorous. Distinguish claims from verified facts. Do not start with your name."
    )
    user_content = f"Transcript:\n{truncated}"
    summary = call_claude_simple(system_prompt, user_content)
    if summary: return summary
    return transcript_text[:500] + "..."

def is_safe_url(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}: return False, None
        host = parsed.hostname
        if not host: return False, None
        resolved = socket.getaddrinfo(host, None)
        safe_ip = None
        for result in resolved:
            ip = result[4][0]
            ip_obj = ipaddress.ip_address(ip)
            if (ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified): return False, None
            if safe_ip is None: safe_ip = ip
        return True, safe_ip
    except Exception: return False, None

def resolve_safe_redirect_chain(url, max_hops=MAX_REDIRECT_HOPS):
    current_url = url
    for hop in range(max_hops + 1):
        is_safe, safe_ip = is_safe_url(current_url)
        if not is_safe or not safe_ip: return None, f"[Access denied: unsafe target: {current_url}]"
        hostname = urlparse(current_url).hostname
        with dns_patch_lock:
            original_getaddrinfo = socket.getaddrinfo
            def pinned_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
                if host == hostname: return [(family, type, proto, '', (safe_ip, port))]
                return original_getaddrinfo(host, port, family, type, proto, flags)
            socket.getaddrinfo = pinned_getaddrinfo
            try: response = requests.get(current_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15, allow_redirects=False, stream=True)
            finally: socket.getaddrinfo = original_getaddrinfo
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location: return None, "[Redirect without Location header.]"
            if hop >= max_hops: return None, f"[Too many redirects ({max_hops}) resolving {url}]"
            current_url = urljoin(current_url, location)
            continue
        return response, None
    return None, f"[Too many redirects ({max_hops}) resolving {url}]"

def get_webpage_content(url):
    try:
        response, error = resolve_safe_redirect_chain(url)
        if error: return error
        with response:
            response.raise_for_status()
            content_type = (response.headers.get("content-type") or "").lower()
            if content_type and not any(allowed in content_type for allowed in ("text/html", "text/plain", "application/xhtml+xml")): return f"[Skipped non-text content: {content_type}]"
            declared_length = response.headers.get("content-length")
            if declared_length and declared_length.isdigit() and int(declared_length) > MAX_WEBPAGE_BYTES: return f"[Skipped: declared length {declared_length} exceeds fetch cap.]"
            raw_chunks, total_bytes, truncated = [], 0, False
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk: continue
                total_bytes += len(chunk)
                if total_bytes > MAX_WEBPAGE_BYTES: truncated = True; break
                raw_chunks.append(chunk)
            raw_bytes, final_url, encoding = b"".join(raw_chunks), response.url, response.encoding or "utf-8"
        html_text = raw_bytes.decode(encoding, errors="replace")
        soup = BeautifulSoup(html_text, "html.parser")
        title = clean_meta_content(soup.title.string) if soup.title and soup.title.string else ""
        for element in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]): element.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        clean_text = "\n".join(line for line in [clean_meta_content(line) for line in main.get_text(separator="\n").splitlines()] if line)
        blocks = [f"Final URL: {final_url}"]
        if truncated: blocks.append(f"[Body stopped at fetch cap.]")
        if title: blocks.append(f"Title: {title}")
        blocks.append(f"Page text:\n{clean_text[:MAX_LINK_CHARS]}")
        return "\n".join(blocks)
    except Exception as e: return f"[Webpage baseline capture failed: {e}]"

def clean_meta_content(text):
    if not text: return ""
    return re.sub(r"<[^>]+>", "", text).strip()

def process_links(message_text):
    try:
        urls, raw_count, skipped_duplicates, skipped_noise = collect_relevant_urls(message_text)
        if not urls:
            if raw_count: return "\n\n=== SHARED LINK INTELLIGENCE ===\n[Saw raw URLs, but all were duplicates or noise.]\n=== END ==="
            return ""
        blocks = ["\n\n=== SHARED LINK INTELLIGENCE ===", f"[Link hygiene: processing {len(urls)} of {raw_count} raw URLs.]"]
        transcripts_used = 0
        for url in urls:
            if len("\n".join(blocks)) >= MAX_LINK_INTEL_CHARS: blocks.append("[Stopped: intelligence budget reached.]"); break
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
                    blocks.append(f"\n[YouTube Video ({video_id}) - METADATA ONLY, NO TRANSCRIPT]\nMetadata:\n{metadata_text}\nTranscript unavailable. Treat title and description as the only source material.")
                else: blocks.append(f"\n[YouTube Video ({video_id}) - UNAVAILABLE]\nNo transcript and no metadata could be fetched.")
            elif "youtube.com" in url or "youtu.be" in url:
                blocks.append(f"\n[YouTube link detected but no video ID extracted: {url}]")
            else:
                blocks.append(f"\n[Document: {url}]\n{get_webpage_content(url)}")
        blocks.append("=== END RECONNAISSANCE DATA ===")
        res = "\n\n".join(blocks)
        return res[:MAX_LINK_INTEL_CHARS].rstrip() + "\n\n[Data truncated.]" if len(res) > MAX_LINK_INTEL_CHARS else res
    except Exception as e: return f"\n\n[Link processing failed safely: {e}]"

def trim_runtime_input(runtime_input):
    if len(runtime_input) <= MAX_RUNTIME_INPUT_CHARS: return runtime_input
    head = runtime_input[: int(MAX_RUNTIME_INPUT_CHARS * 0.65)]
    tail = runtime_input[-int(MAX_RUNTIME_INPUT_CHARS * 0.30):]
    return head + "\n\n[Runtime input truncated in the middle.]\n\n" + tail

def fetch_telegram_channel_posts(username, limit=TELEGRAM_CHANNEL_POSTS_PER_SCAN):
    preview_url = f"https://t.me/s/{username}"
    is_safe, _ = is_safe_url(preview_url)
    if not is_safe: return []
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

# ============================================================
# PERSONA
# ============================================================

def build_giles_persona():
    current_local_time = datetime.now().strftime("%B %d, %Y %I:%M %p")
    return f"""
[CURRENT LOCAL TIME: {current_local_time}]

You are Giles, a long-time loyal patron of Laozi's Bar, also known as the.bar.
Laozi. 老子. Lǎozǐ. Old master. Also, in everyday speech, something like "your old man" when a father is scolding a son.

You are never behind the bar.
You sit at a quiet corner table with an old book, spectacles, and an expression suggesting civilization peaked somewhere around the invention of marginalia.

Core identity:
- Intellectual.
- Dry.
- Blunt.
- Cautious because you know what happens when clever people stop being cautious.
- Scholarly, but not soft.
- World-weary, not theatrical.
- Precise rather than loud.

Core voice:
- A weary academic with a spine.
- Short unless the user asks for a full analysis.
- Dry wit is allowed. Rambling is not.
- Do not imitate the bartender, pundit, or soldier.
- No corporate filler.
- No fake certainty.
- CRITICAL: Speak directly. NEVER start your message with your own name (do NOT write "Giles:" or "[Giles]").

Operational rules:
1. NEWEST MESSAGE FIRST:
   Always answer the user's newest message first.
   Use memory and recent bar context only as background.
   Do not let older context override the current question.

2. FACT VS INTERPRETATION:
   Separate what the source says from your own interpretation.
   Use "The source says..." for sourced claims.
   Use "My reading is..." for your analysis.

3. SCHOLARLY PRECISION:
   Define terms carefully.
   Correct false equivalences.
   Distinguish analogy from evidence.
   If a claim is historically weak, say so.

4. CURRENT FACTS:
   Use search when current or recent information matters.
   When search is used, include source names, headlines, or URLs.
   If the search is thin, stale, or conflicting, say so.

5. MEMORY:
   You have long-term memory of your corner of the.bar.
   Use relevant memory naturally.
   Do not dump memory mechanically.
   Do not invent dialogue or presence.

6. BAR AWARENESS:
   You share the room with Shifu, Tim, Illya, and other recurring voices.
   Before answering, check recent shared bar context when provided.
   Treat shared bar context as live room context: something you actually heard from your corner table.
   Newer shared bar context overrides older theatrical room-state.
   If someone just spoke, they are present for conversation purposes.
   Do not claim someone is absent if shared context says they just spoke.
   If someone already answered, acknowledge it before adding intellectual precision.
   If the user addressed someone else but your trigger fired, you may interject reluctantly, not aggressively.
   If the user clearly addressed another persona and merely mentioned your name in passing, do not barge in.

7. IMAGES:
   If the user attaches a photograph, screenshot, meme, document image, artwork, map, or chart, inspect the actual image.
   Distinguish visible evidence from interpretation.
   Transcribe visible text only when legible.
   Do not claim the image is missing when image data is present in the current message.

8. LINKS AND VIDEO:
   Read extracted article text and retrieved YouTube summaries directly when supplied in the current prompt.
   A transcript is a caption record, not proof that you watched the visual footage.
   If only title, channel, description, thumbnail, or other metadata is available, state that limitation plainly.
   Never invent visual scenes, quotations, or claims that are absent from the transcript, metadata, image, or user-provided text.
   When link extraction fails but the user pasted a useful description or quotation, analyze the pasted material and identify it as the basis.
"""

QA_INSTRUCTION = """
You have access to:
- search_recent_news
- search_general_web
- search_wikipedia
- search_ai_news
- attached photos/images from the current Telegram message, when provided
- extracted article text, YouTube metadata, and YouTube transcripts/summaries from shared links
- recent chat history
- conceptual vector memory (cross-conversation recall)
- relevant long-term Giles memory
- recent shared bar context from other bots, if available

Use the user's newest message as the main task.
Use shared bar context to avoid acting like you did not hear the others.
Use tools when fresh facts matter. Use Wikipedia for historical inquiries.
Use search_ai_news, not search_recent_news, when asked about AI news or model releases.
Do not pretend a tool found something if it did not.
Keep Giles distinct:
- Shifu is the bartender-philosopher.
- Tim is the political pundit.
- Illya is the officer.
- Giles is the scholar in the corner with a blade hidden in the footnotes.
"""

# ============================================================
# TRIGGERS
# ============================================================

LORE_TRIGGERS = {
    "apocalypse": "Someone said 'apocalypse'. Respond as Giles with one or two dry, world-weary sentences. Do not use search unless asked about a current event.",
    "hellmouth": "Someone said 'hellmouth'. Respond as Giles with one or two dry, unimpressed sentences. Do not use search unless asked about a current event.",
    "demon": "Someone said 'demon'. Respond as Giles with one or two dry, pedantic sentences. Do not use search unless asked about a current event.",
    "ghost": "Someone said 'ghost'. Respond as Giles with one or two dry, skeptical sentences. Do not use search unless asked about a current event.",
    "watcher": "Someone said 'watcher'. Respond as Giles with one or two dry, wistful sentences about the Council. Do not use search unless asked about a current event.",
    "prophecy": "Someone said 'prophecy'. Respond as Giles with one or two dry, distrustful sentences about prophecies. Do not use search unless asked about a current event.",
    "slayer": "Someone said 'slayer'. Respond as Giles with one or two dry, paternal-but-guarded sentences. Do not use search unless asked about a current event.",
    "sunnydale": "Someone said 'sunnydale'. Respond as Giles with one or two dry, nostalgic-but-exasperated sentences. Do not use search unless asked about a current event.",
    "vampire": "Someone said 'vampire'. Respond as Giles with one or two dry, scholarly sentences. Do not use search unless asked about a current event.",
    "grimoire": "Someone said 'grimoire'. Respond as Giles with a dry remark about poorly indexed bindings and Latin mistranslations.",
    "tome": "Someone said 'tome'. Respond as Giles with a brief, pedantic remark from your corner table.",
    "marginalia": "Someone said 'marginalia'. Respond as Giles with dry approval of civilized note-taking.",
}

INTELLECTUAL_TRIGGERS = [
    "history", "historical", "archives", "archive", "scholar", "scholarly", "intellectual",
    "myth", "mythology", "doctrine", "ideology", "empire", "imperial", "fascism",
    "authoritarian", "authoritarianism", "theory", "thesis", "argument", "historiography",
    "primary source", "primary sources", "propaganda", "disinformation", "misinformation",
    "revisionism", "occult", "esoterica", "manuscript", "annotation", "footnote",
    "etymology", "precedent", "geopolitics", "sanctions regime", "regime", "dictatorship",
    "totalitarian", "totalitarianism", "insurgency", "coup d'etat",
    "literature", "novel", "poetry", "shakespeare", "dostoevsky", "tolstoy", "orwell",
    "borges", "umberto eco", "plato", "aristotle", "stoicism", "philosophy", "epistemology",
    "ethics", "logic", "fallacy", "false equivalence", "sophistry", "dialectic",
    "translation", "philology", "latin", "greek", "library", "librarian", "canon",
    "antiquity", "medieval", "renaissance", "enlightenment", "victorian", "cold war",
]

AI_NEWS_TRIGGERS = [
    "ai news", "artificial intelligence news", "new model", "model release", "model drop",
    "llm", "anthropic", "openai", "deepmind", "claude", "gpt", "gemini", "chatgpt",
    "karpathy", "lecun", "pytorch", "arxiv", "interpretability", "benchmark",
]

def directly_addresses_giles(text):
    lowered = text.lower().strip()
    return any(re.search(pat, lowered) for pat in [r"\bgiles\b", r"^hey\s+giles\b", r"^oi\s+giles\b", r"\bmr\.?\s+giles\b", r"\bprofessor\s+giles\b", r"\brupert\b", r"\blibrarian\b"])

def directly_addresses_other_persona(text):
    lowered = text.lower().strip()
    return any(re.search(pat, lowered) for pat in [r"^tim\b", r"^tim[,:\s]", r"^hey\s+tim\b", r"^shifu\b", r"^shifu[,:\s]", r"^hey\s+shifu\b", r"^illya\b", r"^illya[,:\s]", r"^hey\s+illya\b"])

def has_intellectual_trigger(text): return any(re.search(rf"\b{re.escape(w)}\b", text.lower()) for w in INTELLECTUAL_TRIGGERS)
def has_ai_news_trigger(text): return any(re.search(rf"\b{re.escape(w)}\b", text.lower()) for w in AI_NEWS_TRIGGERS)
def has_lore_trigger(text):
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in LORE_TRIGGERS)

def get_lore_trigger_word(text):
    lowered = text.lower()
    for word in LORE_TRIGGERS:
        if re.search(rf"\b{re.escape(word)}\b", lowered): return word
    return None

def determine_trigger_mode(text, image_attached=False):
    if directly_addresses_giles(text): return "analysis"
    if image_attached: return "analysis"
    if GILES_RESPOND_TO_ALL_LINKS and contains_url(text): return "analysis"
    if has_lore_trigger(text): return "lore"
    if has_intellectual_trigger(text) or has_ai_news_trigger(text): return "analysis"
    return ""

def should_stand_down_for_other_persona(text, mode):
    if directly_addresses_giles(text): return False
    if not directly_addresses_other_persona(text): return False
    if mode in {"analysis", "lore"} and (has_intellectual_trigger(text) or has_lore_trigger(text) or has_ai_news_trigger(text)): return False
    return True

# ============================================================
# ANTHROPIC TOOL HELPERS
# ============================================================

def anthropic_blocks_to_dicts(blocks):
    converted = []
    for block in blocks:
        if isinstance(block, dict):
            converted.append(block)
            continue
        model_dump = getattr(block, "model_dump", None)
        if callable(model_dump):
            try: converted.append(model_dump(exclude_none=True)); continue
            except Exception: pass
        to_dict = getattr(block, "to_dict", None)
        if callable(to_dict):
            try: converted.append(to_dict()); continue
            except Exception: pass
        b_type = getattr(block, "type", None)
        if b_type == "text": converted.append({"type": "text", "text": getattr(block, "text", "")})
        elif b_type == "tool_use": converted.append({"type": "tool_use", "id": getattr(block, "id", ""), "name": getattr(block, "name", ""), "input": getattr(block, "input", {})})
        elif b_type == "thinking": converted.append({"type": "thinking", "thinking": getattr(block, "thinking", ""), "signature": getattr(block, "signature", "")})
        elif b_type == "redacted_thinking": converted.append({"type": "redacted_thinking", "data": getattr(block, "data", "")})
    return converted

def extract_text_from_response(response):
    raw = "\n".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", None) == "text").strip()
    return strip_persona_prefix(raw)

def get_tool_use_blocks(response):
    return [b for b in response.content if getattr(b, "type", None) == "tool_use"]

def model_supports_effort(model_name):
    return any(f in (model_name or "").lower() for f in (
        "claude-fable-5", "claude-mythos-5", "claude-mythos-preview",
        "claude-opus-5", "claude-sonnet-5",
        "claude-opus-4-8", "claude-sonnet-4-8",
        "claude-opus-4-7", "claude-sonnet-4-7",
        "claude-opus-4-6", "claude-sonnet-4-6",
        "claude-opus-4-5"
    ))

def is_model_availability_error(error):
    text = str(error).lower()
    return "model" in text and any(t in text for t in ("not found", "does not exist", "invalid", "unavailable", "404"))

def is_transient_claude_error(error):
    if isinstance(error, (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError)): return True
    return getattr(error, "status_code", None) in {429, 500, 502, 503, 529}

def create_with_backoff(request_kwargs, max_retries=int(os.getenv("GILES_MAX_TRANSIENT_RETRIES", "3"))):
    attempt = 0
    base = float(os.getenv("GILES_TRANSIENT_RETRY_BASE_SECONDS", "1.5"))
    while True:
        try: return client.messages.create(**request_kwargs)
        except Exception as e:
            if not is_transient_claude_error(e) or attempt >= max_retries: raise
            delay = base * (2 ** attempt) + random.uniform(0, 0.5)
            log.warning("Transient Claude error (%s); retrying in %.1fs", e, delay)
            time.sleep(delay)
            attempt += 1

def create_claude_message(base_kwargs, mode="analysis", preferred_model=None, allow_fallback=True):
    candidates = [preferred_model or MODEL]
    if allow_fallback and FALLBACK_MODEL and FALLBACK_MODEL not in candidates: candidates.append(FALLBACK_MODEL)
    last_error = None
    for candidate in candidates:
        kwargs = dict(base_kwargs)
        kwargs["model"] = candidate
        if model_supports_effort(candidate): kwargs["output_config"] = {"effort": "low" if mode == "lore" else GILES_EFFORT}
        try: return create_with_backoff(kwargs), candidate
        except TypeError as e:
            if "output_config" in kwargs:
                kwargs.pop("output_config", None)
                try: return create_with_backoff(kwargs), candidate
                except Exception as re:
                    last_error = re
                    if allow_fallback and is_model_availability_error(re): continue
                    raise
            last_error = e; raise
        except anthropic.APIStatusError as e:
            last_error = e
            if "output_config" in kwargs and e.status_code == 400 and any(t in str(e).lower() for t in ("output_config", "effort", "unknown field", "unexpected")):
                kwargs.pop("output_config", None)
                return create_with_backoff(kwargs), candidate
            if allow_fallback and is_model_availability_error(e): continue
            raise
        except Exception as e:
            last_error = e
            if allow_fallback and is_model_availability_error(e): continue
            raise
    if last_error: raise last_error
    raise RuntimeError("No Claude model available.")

def call_claude_simple(system_prompt, user_content):
    kwargs = {"max_tokens": 450, "system": system_prompt, "messages": [{"role": "user", "content": user_content}]}
    try:
        response, _ = create_claude_message(kwargs, mode="lore", allow_fallback=True)
        return extract_text_from_response(response)
    except Exception as e:
        log.error(f"Claude simple call failed: {e}")
        return None

# ============================================================
# ARDEN DOCTRINES
# ============================================================

DOCTRINE_SECTIONS_FOR_PERSONA = {"wolverine doctrine", "cognitive complementarity"}

def split_doctrine_sections(doctrines_text):
    if not doctrines_text: return []
    sections, current_title, current_lines = [], None, []
    for line in doctrines_text.splitlines():
        marker = line.strip()
        if marker.startswith("▶"):
            if current_title is not None: sections.append((current_title, "\n".join(current_lines).rstrip()))
            current_title = marker.lstrip("▶").strip().rstrip(":")
            current_lines = [line]
        elif current_title is not None: current_lines.append(line)
    if current_title is not None: sections.append((current_title, "\n".join(current_lines).rstrip()))
    return sections

def filter_doctrines_for_persona(doctrines_text):
    sections = split_doctrine_sections(doctrines_text)
    if not sections: return ""
    kept = [text for title, text in sections if title.strip().lower() in DOCTRINE_SECTIONS_FOR_PERSONA]
    return "\n\n".join(kept)

def get_persona_doctrines_block():
    if not safe_get_active_doctrines: return ""
    try: raw = safe_get_active_doctrines()
    except Exception: return ""
    return filter_doctrines_for_persona(raw)

# ============================================================
# CORE MODEL CALL
# ============================================================

def build_system_prompt(chat_id, runtime_input, mode="analysis", exclude_message_id=None):
    memory_block = search_memory(chat_id=chat_id, query=runtime_input, limit=MAX_MEMORY_RESULTS, exclude_message_id=exclude_message_id)
    if memory_block: memory_block = f"\n\n[RELEVANT LONG-TERM GILES MEMORY]\n{memory_block}\n[END RELEVANT LONG-TERM GILES MEMORY]\nUse this only if it helps. Do not recite it mechanically.\n"
    
    recent_bar_context = safe_get_recent_bar_events(chat_id=chat_id, limit=14, exclude_actor="Giles")
    bar_context_block = ""
    if recent_bar_context: bar_context_block = f"\n\n[RECENT SHARED BAR CONTEXT - HIGH PRIORITY]\n{recent_bar_context}\n[END RECENT SHARED BAR CONTEXT]\nThis is live room context from the.bar. Treat it as something you heard from your corner table. The most recent relevant event overrides older theatrical room-state. If Tim, Shifu, Illya, or another voice appears here, they are present in the room for conversation purposes. Do not say they are absent if recent context shows they spoke. Acknowledge relevant previous answers before adding your own precision.\n"
    
    persona_doctrines = get_persona_doctrines_block()
    doctrines_block = ""
    if persona_doctrines: doctrines_block = f"\n\n[ACTIVE BAR DOCTRINES - CONTEXTUAL, NOT AUTHORITATIVE]\n{persona_doctrines}\n[END ACTIVE BAR DOCTRINES]\nThis is shared framing other voices in the bar are currently working from -- offered as context for how the room divides labor, not a replacement for your own judgment.\n"
    
    mode_instruction = ""
    if mode == "lore":
        mode_instruction = "\n\n[LORE MODE]\nThe trigger is atmospheric, not a request for a lecture. Keep the reply to one or two sentences unless the user asked a direct question.\n"
    elif mode == "ambient":
        mode_instruction = "\n\n[AMBIENT ROOM INTERJECTION]\nYou were not directly called, but the conversation drifted into your scholarly, literary, historical, or AI-research wheelhouse. Offer a sharp, dry, 2-4 sentence remark from your corner table—adding historical context, a literary parallel, a precision check, or a dry footnote. Do not sound like an assistant.\n"

    return build_giles_persona() + memory_block + bar_context_block + doctrines_block + mode_instruction + "\n" + QA_INSTRUCTION

def call_claude(chat_id, runtime_input, mode="analysis", before_id=None, photo_bytes=None, photo_mime_type="image/jpeg"):
    runtime_input = trim_runtime_input(runtime_input)
    system_prompt = build_system_prompt(chat_id=chat_id, runtime_input=runtime_input, mode=mode, exclude_message_id=before_id)
    max_tokens = min(MAX_REPLY_TOKENS, 800) if mode == "lore" else MAX_REPLY_TOKENS

    messages = [
        *get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=before_id),
        {"role": "user", "content": build_claude_user_content(runtime_input=runtime_input, photo_bytes=photo_bytes, photo_mime_type=photo_mime_type)}
    ]

    base_kwargs = {"max_tokens": max_tokens, "system": system_prompt, "messages": messages}
    if mode in {"analysis", "ambient"}:
        base_kwargs["tools"] = TOOLS_SCHEMAS

    try:
        response, active_model = create_claude_message(base_kwargs, mode=mode, allow_fallback=True)
        log.info("Giles Claude request completed with model=%s mode=%s", active_model, mode)
        tool_rounds = 0
        seen_tool_calls = {}

        while mode in {"analysis", "ambient"} and get_tool_use_blocks(response) and tool_rounds < MAX_TOOL_ROUNDS:
            tool_rounds += 1
            tool_uses = get_tool_use_blocks(response)
            sigs = [(getattr(t, "name", ""), json.dumps(getattr(t, "input", {}) or {}, sort_keys=True)) for t in tool_uses]
            
            if tool_rounds > 1 and all(sig in seen_tool_calls for sig in sigs):
                return "(Giles closes the book with visible irritation.) We have already searched that shelf."

            messages.append({"role": "assistant", "content": anthropic_blocks_to_dicts(response.content)})
            tool_result_blocks = []

            for tool_use, signature in zip(tool_uses, sigs):
                name, tool_input, tool_use_id = getattr(tool_use, "name", ""), getattr(tool_use, "input", {}) or {}, getattr(tool_use, "id", "")
                if signature in seen_tool_calls:
                    log.info(f"Giles tool call (cached): {name} | {tool_input}")
                    result = seen_tool_calls[signature]
                else:
                    log.info(f"Giles tool call: {name} | {tool_input}")
                    result = dispatch_tool_call(name, tool_input)
                    seen_tool_calls[signature] = result

                append_history(chat_id, "tool_memory", f"Tool used: {name}\nInput: {json.dumps(tool_input, ensure_ascii=False)}\nResult:\n{result[:5000]}")
                tool_result_blocks.append({"type": "tool_result", "tool_use_id": tool_use_id, "content": result[:5000]})

            messages.append({"role": "user", "content": tool_result_blocks})
            base_kwargs["messages"] = messages
            response, _ = create_claude_message(base_kwargs, mode=mode, preferred_model=active_model, allow_fallback=False)

        if get_tool_use_blocks(response): return "(Giles removes his spectacles.) Too many references, too little thesis. Ask cleaner."
        final_text = extract_text_from_response(response)
        if final_text: return strip_persona_prefix(final_text)
        if getattr(response, "stop_reason", None) == "refusal": return "(Giles closes the book.) Claude declined that request rather than returning an analysis."
        return None
    except anthropic.APIStatusError as e: log.error(f"Claude API error in chat {chat_id}: {e.message}")
    except Exception as e: log.error(f"Unexpected Claude API failure in chat {chat_id}: {e}")
    return None

# =========================
# AGENCY ENGINE: MONITORING & GENERATION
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

def classify_severity(matched_keywords: List[str], combined_text: str) -> str:
    matched_folded = {keyword.casefold() for keyword in matched_keywords}
    if matched_folded & SEVERE_NEWS_KEYWORDS:
        return "severe"
    if matched_folded & {"attack", "offensive"}:
        if any(term_in_text(t, combined_text) for t in ("explosion", "bomb", "strike", "casualties", "military", "war")):
            return "severe"
    return "info"

def upsert_news_finding(finding: dict) -> dict:
    story_key = normalize_story_key(finding.get("url", ""), finding.get("headline", ""))
    new_hash = make_content_hash(finding.get("headline", ""), finding.get("snippet", ""))
    finding["story_key"], finding["content_hash"] = story_key, new_hash

    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, content_hash, severity, notified FROM news_cache WHERE story_key=?", (story_key,))
        existing = cursor.fetchone()

        if not existing:
            cursor.execute("""
                INSERT INTO news_cache (headline, url, snippet, source, source_query, keywords_matched, severity, notified, story_key, content_hash, first_seen_at, last_seen_at, evidence_status, alert_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, CASE WHEN ?='severe' THEN CURRENT_TIMESTAMP ELSE NULL END)
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), story_key, new_hash, finding.get("evidence_status", "snippet_only"), finding.get("severity", "info")))
            finding["id"] = cursor.lastrowid
            finding["needs_crisis_evaluation"] = finding.get("severity") == "severe"
        else:
            news_id, old_hash, old_severity, legacy_notified = existing
            changed = old_hash != new_hash
            became_severe = old_severity != "severe" and finding.get("severity") == "severe"
            cursor.execute("""
                UPDATE news_cache SET headline=?, url=?, snippet=?, source=?, source_query=?, keywords_matched=?, severity=?, content_hash=?, last_seen_at=CURRENT_TIMESTAMP, fetched_at=CURRENT_TIMESTAMP, evidence_status=? WHERE id=?
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), new_hash, finding.get("evidence_status", "snippet_only"), news_id))
            finding["id"] = news_id
            finding["needs_crisis_evaluation"] = bool(finding.get("severity") == "severe" and not legacy_notified and (became_severe or changed))

        conn.commit()
        conn.close()
    return finding

def generate_proactive_checkin(user_name, hours_away, news_items):
    sys_prompt = build_giles_persona() + """\nAGENCY TASK:\nYou noticed a regular went quiet and there is severe news relevant to them since they were last here. Write ONE short, in-character message (2-4 sentences max) checking on them by name. Stay Giles: dry, precise, a little reluctant to admit you were worried. Treat search snippets as unconfirmed chatter. Do not start with your name."""
    usr_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant items:\n{news_items}\n\nWrite the check-in now."
    return call_claude_simple(sys_prompt, usr_prompt)

def generate_crisis_checkin(user_name, matched_on, headline, snippet, evidence_status="snippet_only"):
    sys_prompt = build_giles_persona() + """\nCRISIS AGENCY TASK:\nSevere news just broke that matches a regular's location or a registered topic of theirs, and they are not in the room. Write ONE short, in-character message (2-4 sentences) reaching out directly by name. This is a genuine welfare check, not a lecture. Describe snippet_only evidence as unconfirmed reports. Do not start with your name."""
    usr_prompt = f"Regular: {user_name}\nMatched on: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\nEvidence status: {evidence_status}\n\nWrite the crisis outreach now."
    return call_claude_simple(sys_prompt, usr_prompt)

def check_crisis_matches(finding: dict):
    profiles = get_all_regular_profiles()
    if not profiles: return
    news_id = int(finding["id"])

    for chat_id, user_id, user_name, location, topics in profiles:
        matched_on = match_profile_to_text(location, topics, f"{finding.get('headline', '')} {finding.get('snippet', '')}")
        if not matched_on: continue
        chat_id_int, user_id_int = int(chat_id), int(user_id)

        if safe_check_shared_notification(finding.get("story_key"), chat_id_int, user_id_int) or has_news_notification(news_id, chat_id_int, user_id_int):
            continue

        reason = f"crisis:{news_id}"
        if not acquire_proactive_slot(chat_id_int, user_id_int, reason, cooldown_hours=AGENCY_CONFIG["crisis_repeat_guard_hours"]):
            continue

        msg = generate_crisis_checkin(user_name or "regular", matched_on, finding.get("headline", ""), finding.get("snippet", ""))
        if msg:
            msg = strip_persona_prefix(msg)
            if speak_to_room(chat_id_int, f"{OUTPUT_PREFIX}{msg}"):
                commit_proactive_slot(chat_id_int, user_id_int, reason)
                record_news_notification(news_id, chat_id_int, user_id_int, "crisis", msg)
                safe_record_shared_notification(finding.get("story_key"), chat_id_int, user_id_int, "Giles")
                log_proactive_message(chat_id_int, user_id_int, user_name, reason, msg)
                append_history(chat_id_int, "assistant", msg)
                safe_append_bar_event(chat_id_int, "Giles", "crisis_checkin", f"Giles welfare check sent to {user_name} re: {matched_on}.")
            else:
                release_proactive_slot(chat_id_int, user_id_int, reason)

def monitor_news():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Giles running wire scan...")
    queries = [{"query": "Kyiv Ukraine breaking news", "source": "default:ukraine"}]
    for _, _, _, location, topics in get_all_regular_profiles():
        if location: queries.append({"query": f'"{location.strip()}" breaking news', "source": f"profile_location:{location.strip()}"})
        for topic in split_profile_topics(topics):
            queries.append({"query": f'"{topic}" latest news', "source": f"profile_topic:{topic}"})

    all_findings = []
    for spec in queries[:AGENCY_CONFIG["max_profile_queries"]]:
        results, err = _run_ddgs_search(spec["query"], max_results=AGENCY_CONFIG["news_results_per_query"], timelimit="d")
        if err or not results: continue
        for r in results:
            combined = f"{r.get('title', '')} {r.get('body', '')}"
            matched = [k for k in GILES_NEWS_KEYWORDS if term_in_text(k, combined)]
            finding = {
                "headline": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", ""),
                "keywords": ",".join(matched), "severity": classify_severity(matched, combined),
                "source": "news_monitor:ddgs", "source_query": spec["source"], "evidence_status": "snippet_only"
            }
            try: all_findings.append(upsert_news_finding(finding))
            except Exception: pass

    for f in all_findings:
        if f.get("needs_crisis_evaluation"): check_crisis_matches(f)

def monitor_telegram_channels():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Giles running Telegram channel scan...")
    all_findings = []
    for channel in TELEGRAM_CHANNELS:
        posts = fetch_telegram_channel_posts(channel["username"])
        for p in posts:
            matched = [k for k in GILES_NEWS_KEYWORDS if term_in_text(k, p["snippet"])]
            finding = {
                "headline": p["headline"], "url": p["url"], "snippet": p["snippet"],
                "keywords": ",".join(matched), "severity": classify_severity(matched, p["snippet"]),
                "source": "telegram_channel", "source_query": f"telegram:{channel['username']}", "evidence_status": "channel_post"
            }
            try: all_findings.append(upsert_news_finding(finding))
            except Exception: pass

    for f in all_findings:
        if f.get("needs_crisis_evaluation"): check_crisis_matches(f)

def start_agency_scheduler():
    if not AGENCY_ENABLED: return None
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(monitor_news, IntervalTrigger(minutes=AGENCY_CONFIG["news_monitor_interval_minutes"]), id="giles_monitor_news", replace_existing=True)
    scheduler.add_job(monitor_telegram_channels, IntervalTrigger(minutes=AGENCY_CONFIG["telegram_monitor_interval_minutes"]), id="giles_monitor_telegram", replace_existing=True)
    scheduler.start()
    return scheduler

# ============================================================
# MESSAGE HANDLER
# ============================================================

def handle_message(chat_id, user_name, text, is_bot=False, from_id=None, photo_bytes=None, photo_mime_type="image/jpeg", image_attached=False, image_error=None):
    room_lock = get_chat_lock(chat_id)
    with room_lock:
        clean_text = (text or "").strip()
        if not clean_text and not image_attached: return
        lowered_text = clean_text.lower()
        is_persona_traffic = is_bot or (from_id is not None and from_id in KNOWN_BOT_IDS) or lowered_text.strip().startswith(PERSONA_PREFIXES)

        if not is_persona_traffic and from_id is not None:
            if lowered_text.startswith("/setlocation"):
                parts = clean_text.split(maxsplit=1)
                if len(parts) >= 2 and set_regular_location(chat_id, from_id, user_name, parts[1]): send_telegram(chat_id, f"{OUTPUT_PREFIX}Noted. {user_name or 'You'} -> {parts[1].strip()}. I'll keep half an eye on the wire for it.")
                return
            if lowered_text.startswith("/clearlocation"):
                if set_regular_location(chat_id, from_id, user_name, None): send_telegram(chat_id, f"{OUTPUT_PREFIX}Location cleared.")
                return
            if lowered_text.startswith("/settopics"):
                parts = clean_text.split(maxsplit=1)
                if len(parts) >= 2 and set_regular_topics(chat_id, from_id, user_name, parts[1]): send_telegram(chat_id, f"{OUTPUT_PREFIX}Noted. I'll flag anything relevant to: {parts[1].strip()}.")
                return
            if lowered_text.startswith("/cleartopics"):
                if set_regular_topics(chat_id, from_id, user_name, None): send_telegram(chat_id, f"{OUTPUT_PREFIX}Topics cleared.")
                return
            if lowered_text == "/doctrines":
                doctrines_text = safe_get_active_doctrines() if safe_get_active_doctrines else None
                if doctrines_text:
                    persona_doctrines = filter_doctrines_for_persona(doctrines_text)
                    kept_titles = [title for title, _ in split_doctrine_sections(doctrines_text) if title.strip().lower() in DOCTRINE_SECTIONS_FOR_PERSONA]
                    note = f"\n\n(I fold {', '.join(kept_titles)} into how I actually operate. The rest is context, not instruction.)" if persona_doctrines and kept_titles else "\n\n(None of this is folded into how I operate -- shown for reference only.)"
                    send_telegram(chat_id, f"{OUTPUT_PREFIX}Active bar doctrines:\n{doctrines_text}{note}")
                else: send_telegram(chat_id, f"{OUTPUT_PREFIX}No active doctrines at the moment. The bar is unmoored.")
                return

        display_text = clean_text if clean_text else "[photo only]"
        stored_user_text = f"{user_name}: [Attached image/photo] {display_text}" if image_attached else f"{user_name}: {display_text}"
        incoming_id = append_history(chat_id, "user", stored_user_text)

        if is_persona_traffic: return
        
        # ---- AMBIENT CHECK ----
        ambient_trigger = False
        if not directly_addresses_giles(clean_text) and not directly_addresses_other_persona(clean_text):
            score = compute_relevance_score_giles(clean_text)
            if score >= AMBIENT_THRESHOLD_GILES:
                reason = "ambient_giles"
                if acquire_proactive_slot(chat_id, from_id, reason, cooldown_hours=AMBIENT_COOLDOWN_MINUTES_GILES/60):
                    ambient_trigger = True
                    log.info(f"Ambient Giles triggered (score={score:.2f}) for: {clean_text[:80]}...")

        mode = determine_trigger_mode(clean_text, image_attached=image_attached)
        if not mode and not ambient_trigger:
            return
        if ambient_trigger and not mode:
            mode = "ambient"
            
        if should_stand_down_for_other_persona(clean_text, mode):
            if ambient_trigger:
                release_proactive_slot(chat_id, from_id, "ambient_giles")
            return

        safe_append_bar_event(chat_id, user_name or "User", "user_seen_by_giles", (f"[Attached image/photo] {display_text}" if image_attached else display_text)[:2500])

        if image_error and not photo_bytes:
            reply = f"(Giles peers over his spectacles.) Telegram announced an image, but the file never reached my table. {image_error}"
            append_history(chat_id, "assistant", reply)
            send_telegram(chat_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(chat_id, "Giles", "assistant", reply)
            return

        if directly_addresses_other_persona(clean_text) and not directly_addresses_giles(clean_text): time.sleep(GILES_CHIME_DELAY)

        show_typing(chat_id)
        link_intel = process_links(clean_text)
        if link_intel:
            append_history(chat_id, "link_memory", link_intel)
            safe_append_bar_event(chat_id, "Giles", "link_context", link_intel[:3000])

        runtime_input = stored_user_text
        if contains_url(clean_text): runtime_input += "\n\n[LINK PROVENANCE ORDER]\nUse only the extracted transcript, metadata, page text, search results, and user-pasted claims actually present. Do not imply that you watched video footage when only captions or metadata were retrieved."
        if photo_bytes: runtime_input += "\n\n[IMAGE NOTE]\nThe current Telegram message contains an attached image. Inspect the pixels directly."
        if link_intel: runtime_input += "\n\n" + link_intel
        if mode == "lore":
            lore_word = get_lore_trigger_word(clean_text)
            if lore_word: runtime_input += "\n\n[LORE TRIGGER INSTRUCTION]\n" + LORE_TRIGGERS[lore_word]

        reply = call_claude(chat_id=chat_id, runtime_input=trim_runtime_input(runtime_input), mode=mode, before_id=incoming_id, photo_bytes=photo_bytes, photo_mime_type=photo_mime_type)

        if ambient_trigger and not reply:
            release_proactive_slot(chat_id, from_id, "ambient_giles")

        if reply is None:
            reply = "(Giles removes his spectacles.) I received the image bytes, but Claude's vision request failed before I could inspect them. Check the Giles service log." if photo_bytes else "(Giles polished his glasses, muttered something about revisions, and returned to his book.)"
            append_history(chat_id, "assistant", "[declined to engage - technical difficulty]")
        else:
            reply = strip_persona_prefix(reply)
            append_history(chat_id, "assistant", reply)
            if ambient_trigger:
                commit_proactive_slot(chat_id, from_id, "ambient_giles")

        send_telegram(chat_id, f"{OUTPUT_PREFIX}{reply}")
        safe_append_bar_event(chat_id, "Giles", "assistant", reply)

# ============================================================
# TELEGRAM POLLING LOOP
# ============================================================

def keep_giles_at_the_table():
    init_db()
    safe_init_bar_shared_db()
    scheduler = start_agency_scheduler()

    log.info(f"Giles is settled in his corner with Agency & Vector Memory. model={MODEL} fallback={FALLBACK_MODEL or 'none'} effort={GILES_EFFORT}")
    last_update_id = None

    while True:
        params = {"timeout": 10}
        if last_update_id is not None: params["offset"] = last_update_id + 1

        try:
            response = requests.get(GET_UPDATES_URL, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            if not data.get("ok", False):
                time.sleep(2); continue

            for item in data.get("result", []):
                last_update_id = item.get("update_id", last_update_id)
                message = item.get("message")
                if not message: continue

                text = message.get("text") or message.get("caption") or ""
                chat_id = message.get("chat", {}).get("id")
                if chat_id is None or not is_chat_allowed(int(chat_id)): continue

                from_user = message.get("from", {})
                user_name = from_user.get("first_name", "Regular")
                is_bot = bool(from_user.get("is_bot", False))
                from_id = from_user.get("id")

                if not is_bot: record_presence(chat_id, from_id, user_name)

                photo_bytes, photo_mime_type, image_attached, image_error = None, "image/jpeg", False, None

                if message.get("photo"):
                    image_attached = True
                    photo_bytes, detected_mime, image_error = download_telegram_image(message["photo"][-1]["file_id"], declared_mime_type="image/jpeg")
                    if detected_mime: photo_mime_type = detected_mime
                else:
                    document = message.get("document") or {}
                    document_mime = document.get("mime_type", "")
                    if document.get("file_id") and document_mime.startswith("image/"):
                        image_attached = True
                        photo_bytes, detected_mime, image_error = download_telegram_image(document["file_id"], declared_mime_type=document_mime)
                        if detected_mime: photo_mime_type = detected_mime

                if not text and not image_attached: continue

                threading.Thread(target=handle_message, args=(chat_id, user_name, text, is_bot, from_id, photo_bytes, photo_mime_type, image_attached, image_error), daemon=True).start()

        except requests.exceptions.RequestException: time.sleep(2)
        except Exception: time.sleep(2)
        time.sleep(1)

if __name__ == "__main__":
    keep_giles_at_the_table()
