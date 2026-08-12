"""
illya.py — Illya with FULL AGENCY (v5.2 Architecture w/ Shared Deconfliction)
A tactical officer who watches the wire, tracks the room, and demands sitreps.

Run: python illya.py
Requires: pip install requests beautifulsoup4 youtube-transcript-api ddgs apscheduler google-genai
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
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode, urljoin
from typing import Optional, Dict, List, Any

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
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


# Python 3.12 deprecated sqlite3's implicit datetime adapter. 
sqlite3.register_adapter(
    datetime,
    lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f")
)

def utc_now() -> datetime:
    """Return current UTC as a naive datetime compatible with SQLite CURRENT_TIMESTAMP."""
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
        check_shared_notification, record_shared_notification
    )
except Exception as e:
    init_bar_shared_db = None
    append_bar_event = None
    get_recent_bar_events = None
    check_shared_notification = None
    record_shared_notification = None
    log.warning(f"Could not import shared bar memory: {e}")


def safe_init_bar_shared_db():
    if init_bar_shared_db is None:
        log.warning("Shared bar memory unavailable. Continuing without it.")
        return
    try:
        init_bar_shared_db()
        log.info("Shared bar memory initialized.")
    except Exception as e:
        log.warning(f"Shared bar memory init failed: {e}")


def safe_append_bar_event(chat_id, actor, role, content):
    if append_bar_event is None:
        return None
    try:
        return append_bar_event(chat_id, actor, role, content)
    except Exception as e:
        log.warning(f"Shared bar memory write failed: {e}")
        return None


def safe_get_recent_bar_events(chat_id, limit=14, exclude_actor=None):
    if get_recent_bar_events is None:
        return ""
    try:
        return get_recent_bar_events(chat_id=chat_id, limit=limit, exclude_actor=exclude_actor)
    except Exception as e:
        log.warning(f"Shared bar memory read failed: {e}")
        return ""


def safe_check_shared_notification(story_key, chat_id, user_id):
    if check_shared_notification is None:
        return False
    try:
        return check_shared_notification(story_key, chat_id, user_id)
    except Exception as e:
        log.warning(f"Shared check failed: {e}")
        return False


def safe_record_shared_notification(story_key, chat_id, user_id, actor):
    if record_shared_notification is None:
        return False
    try:
        return record_shared_notification(story_key, chat_id, user_id, actor)
    except Exception as e:
        log.warning(f"Shared record failed: {e}")
        return False


# ============================================================
# ENVIRONMENT CONFIG
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    log.critical("FATAL STARTUP FAILURE: TELEGRAM_TOKEN or GEMINI_API_KEY missing.")
    sys.exit(1)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
DB_PATH = os.getenv("ILLYA_DB_PATH", "illya_memory.db")
OUTPUT_PREFIX = os.getenv("ILLYA_OUTPUT_PREFIX", "")

MAX_RECENT_TURNS = int(os.getenv("ILLYA_MAX_RECENT_TURNS", "14"))
MAX_MEMORY_RESULTS = int(os.getenv("ILLYA_MAX_MEMORY_RESULTS", "6"))
MAX_REPLY_CHARS = int(os.getenv("ILLYA_MAX_REPLY_CHARS", "4000"))
MAX_LINK_CHARS = int(os.getenv("ILLYA_MAX_LINK_CHARS", "6000"))
MAX_LINK_INTEL_CHARS = int(os.getenv("ILLYA_MAX_LINK_INTEL_CHARS", "12000"))
MAX_URLS_PER_MESSAGE = int(os.getenv("ILLYA_MAX_URLS_PER_MESSAGE", "5"))
MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE = int(os.getenv("ILLYA_MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE", "1"))
MAX_GROUNDING_SOURCES = int(os.getenv("ILLYA_MAX_GROUNDING_SOURCES", "8"))
MAX_IMAGE_BYTES = int(os.getenv("ILLYA_MAX_IMAGE_BYTES", "8000000"))
ILLYA_CHIME_DELAY = float(os.getenv("ILLYA_CHIME_DELAY", "3.0"))
ILLYA_DUPLICATE_WINDOW = int(os.getenv("ILLYA_DUPLICATE_WINDOW", "90"))

ILLYA_TEMPERATURE = float(os.getenv("ILLYA_TEMPERATURE", "0.5"))
ILLYA_MAX_OUTPUT_TOKENS = int(os.getenv("ILLYA_MAX_OUTPUT_TOKENS", "2048"))
if ILLYA_MAX_OUTPUT_TOKENS < 1000:
    ILLYA_MAX_OUTPUT_TOKENS = 2048

ILLYA_MAX_WORDS = int(os.getenv("ILLYA_MAX_WORDS", "450"))
if ILLYA_MAX_WORDS < 100:
    ILLYA_MAX_WORDS = 450

ILLYA_RESPOND_TO_ALL_LINKS = (
    os.getenv("ILLYA_RESPOND_TO_ALL_LINKS", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
YOUTUBE_LANGUAGES = [
    language.strip()
    for language in os.getenv("ILLYA_YOUTUBE_LANGUAGES", "en,uk,ru").split(",")
    if language.strip()
]

client = genai.Client(api_key=GEMINI_API_KEY)

GET_UPDATES_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
SEND_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
ACTION_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
FILE_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile"
DOWNLOAD_URL = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/"

DEFAULT_ALLOWED_CHAT_IDS = {-1004499481279}
_ALLOWED_CHAT_IDS_RAW = os.getenv("ALLOWED_CHAT_IDS", "").strip()
USING_DEFAULT_CHAT_IDS = not bool(_ALLOWED_CHAT_IDS_RAW)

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
# BOT TRAFFIC GUARDS
# ============================================================

def parse_known_bot_ids():
    raw = os.getenv("KNOWN_BOT_IDS", "").strip()
    ids = set()
    for piece in raw.split(","):
        piece = piece.strip()
        if piece.isdigit():
            ids.add(int(piece))
    return ids

KNOWN_BOT_IDS = parse_known_bot_ids()
PERSONA_PREFIXES = ("shifu:", "tim:", "giles:", "illya:", "starsky:")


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
}

# Tactical awareness keywords
ILLYA_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "drone", "missile", "attack", "offensive",
    "frontline", "deployment", "blackout", "OSINT", "Zelensky",
    "evacuation", "air raid", "shelling", "troops", "artillery", "telegram"
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling", "deployment",
    "frontline", "blackout"
}

# Public Ukraine Telegram channels Illya watches directly for faster,
# on-the-ground sourcing alongside the DDGS news monitor. Only public
# @usernames work here (t.me/s/<username> preview pages) — private
# invite-link-only channels can't be scraped this way.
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
TELEGRAM_CHANNEL_POSTS_PER_SCAN = int(os.getenv("ILLYA_TELEGRAM_POSTS_PER_SCAN", "5"))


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
    with global_lock:
        return chat_locks.setdefault(chat_id, threading.Lock())

def _ensure_column(cursor, table: str, column: str, coltype: str):
    cursor.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")

def normalize_story_key(url: str, headline: str) -> str:
    clean_url = (url or "").strip()
    if clean_url:
        try:
            parsed = urlparse(clean_url)
            filtered_query = []
            for key, value in parse_qsl(parsed.query, keep_blank_values=True):
                lowered = key.casefold()
                if lowered.startswith("utm_") or lowered in {
                    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source"
                }:
                    continue
                filtered_query.append((key, value))
            normalized = urlunparse((
                parsed.scheme.casefold() or "https",
                parsed.netloc.casefold(),
                parsed.path or "/",
                "",
                urlencode(sorted(filtered_query)),
                ""
            ))
            return "url:" + normalized.rstrip("/")
        except Exception:
            return "url:" + clean_url

    normalized_headline = re.sub(r"\s+", " ", (headline or "").casefold()).strip()
    digest = hashlib.sha256(normalized_headline.encode("utf-8")).hexdigest()
    return "headline:" + digest

def make_content_hash(headline: str, snippet: str) -> str:
    material = f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")
    return hashlib.sha256(material).hexdigest()

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        _ensure_column(cursor, "messages", "user_id", "INTEGER")
        _ensure_column(cursor, "messages", "user_name", "TEXT")

        cursor.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS message_fts
            USING fts5(
                content,
                chat_id UNINDEXED,
                role UNINDEXED,
                created_at UNINDEXED,
                message_id UNINDEXED
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS agent_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_type TEXT NOT NULL,
                reasoning TEXT,
                action_taken TEXT,
                outcome TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS news_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                headline TEXT,
                url TEXT,
                snippet TEXT,
                source TEXT,
                keywords_matched TEXT,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        _ensure_column(cursor, "news_cache", "severity", "TEXT DEFAULT 'info'")
        _ensure_column(cursor, "news_cache", "notified", "INTEGER DEFAULT 0") 
        _ensure_column(cursor, "news_cache", "story_key", "TEXT")
        _ensure_column(cursor, "news_cache", "content_hash", "TEXT")
        _ensure_column(cursor, "news_cache", "first_seen_at", "TIMESTAMP")
        _ensure_column(cursor, "news_cache", "last_seen_at", "TIMESTAMP")
        _ensure_column(cursor, "news_cache", "source_query", "TEXT")
        _ensure_column(cursor, "news_cache", "evidence_status", "TEXT DEFAULT 'snippet_only'")
        _ensure_column(cursor, "news_cache", "alert_seen_at", "TIMESTAMP")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS proactive_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                trigger_reason TEXT,
                message_sent TEXT,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        _ensure_column(cursor, "proactive_log", "user_id", "INTEGER")
        _ensure_column(cursor, "proactive_log", "user_name", "TEXT")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS agent_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS regular_profiles (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT,
                location TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        _ensure_column(cursor, "regular_profiles", "topics", "TEXT")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS presence_log (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS news_notifications (
                news_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                notification_type TEXT NOT NULL,
                message_sent TEXT,
                delivered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (news_id, chat_id, user_id),
                FOREIGN KEY (news_id) REFERENCES news_cache(id)
            )
        """)

        cursor.execute("DROP INDEX IF EXISTS idx_news_cache_url")
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_news_cache_story_key
            ON news_cache(story_key)
            WHERE story_key IS NOT NULL AND story_key != ''
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_news_notifications_person
            ON news_notifications(chat_id, user_id, delivered_at)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_presence_last_seen
            ON presence_log(last_seen)
        """)

        conn.commit()
        conn.close()

    log.info("Illya SQLite memory initialized (with v5.2 Agency + Deconfliction).")


def append_history(chat_id, role, content, user_id=None, user_name=None):
    if not content:
        return None
    stamp = local_timestamp()
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO messages (chat_id, role, content, user_id, user_name, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (chat_id, role, content, user_id, user_name, stamp))
            message_id = cursor.lastrowid
            cursor.execute("""
                INSERT INTO message_fts (content, chat_id, role, created_at, message_id)
                VALUES (?, ?, ?, ?, ?)
            """, (content, chat_id, role, stamp, message_id))
            conn.commit()
            conn.close()
            return message_id
        except Exception as e:
            log.error(f"Database write failure for chat {chat_id}: {e}")
            return None

def index_link_intel(chat_id, content):
    if not content:
        return
    stamp = local_timestamp()
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO message_fts (content, chat_id, role, created_at, message_id)
                VALUES (?, ?, ?, ?, ?)
            """, (content, chat_id, "user_link_intel", stamp, 0))
            conn.commit()
            conn.close()
        except Exception as e:
            log.error(f"Failed to index link intel for chat {chat_id}: {e}")

def get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if before_id:
                cursor.execute("""
                    SELECT role, content, user_name
                    FROM messages
                    WHERE chat_id = ? AND id < ? AND role IN ('user', 'assistant')
                    ORDER BY id DESC LIMIT ?
                """, (chat_id, before_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content, user_name
                    FROM messages
                    WHERE chat_id = ? AND role IN ('user', 'assistant')
                    ORDER BY id DESC LIMIT ?
                """, (chat_id, limit))
            rows = cursor.fetchall()
            conn.close()

            cleaned = []
            for role, content, user_name in reversed(rows):
                if not content:
                    continue
                model_content = content
                if role == "user" and user_name:
                    model_content = f"[{user_name}] {content}"
                cleaned.append({"role": role, "content": model_content})
            return cleaned
        except Exception as e:
            log.error(f"Database read failure for chat {chat_id}: {e}")
            return []

def build_fts_query(text):
    clean = re.sub(r"[^\w\s]", " ", text.lower())
    tokens = clean.split()
    stop_words = {
        "the", "and", "for", "but", "with", "this", "that", "what", "when",
        "where", "why", "how", "who", "are", "was", "were", "did", "does",
        "has", "have", "had", "you", "your", "illya", "starsky", "http",
        "https", "com", "www", "from", "into", "about", "would", "could",
        "should", "ukraine", "russia", "war"
    }
    useful = [t for t in tokens if len(t) >= 3 and t not in stop_words and t.upper() not in {"AND", "OR", "NOT", "NEAR"}]
    useful = useful[:14]
    return " OR ".join(useful) if useful else ""

def search_memory(chat_id, query, limit=MAX_MEMORY_RESULTS, exclude_message_id=None):
    fts_query = build_fts_query(query)
    if not fts_query:
        return ""
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if exclude_message_id:
                cursor.execute("""
                    SELECT role, content, created_at
                    FROM message_fts
                    WHERE chat_id = ? AND message_fts MATCH ? AND message_id != ?
                    ORDER BY bm25(message_fts) LIMIT ?
                """, (chat_id, fts_query, exclude_message_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content, created_at
                    FROM message_fts
                    WHERE chat_id = ? AND message_fts MATCH ?
                    ORDER BY bm25(message_fts) LIMIT ?
                """, (chat_id, fts_query, limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows:
                return ""
            return "\n".join(f"[{created_at}] {role}: {content[:1200]}" for role, content, created_at in rows)
        except Exception as e:
            log.warning(f"Long-term memory search failed for chat {chat_id}: {e}")
            return ""


# =========================
# REGULAR PROFILES
# =========================

def set_regular_location(chat_id: int, user_id: int, user_name: Optional[str], location: Optional[str]) -> bool:
    location = location.strip()[:120] if location else None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO regular_profiles (chat_id, user_id, user_name, location, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    location = excluded.location,
                    updated_at = CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name, location))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.error(f"Failed to set regular location: {e}")
            return False

def set_regular_topics(chat_id: int, user_id: int, user_name: Optional[str], topics: Optional[str]) -> bool:
    if topics:
        cleaned = []
        for topic in topics.split(","):
            topic = topic.strip()[:60]
            if topic and topic.casefold() not in {item.casefold() for item in cleaned}:
                cleaned.append(topic)
            if len(cleaned) >= 12:
                break
        topics = ", ".join(cleaned) or None
    else:
        topics = None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO regular_profiles (chat_id, user_id, user_name, topics, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    topics = excluded.topics,
                    updated_at = CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name, topics))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.error(f"Failed to set regular topics: {e}")
            return False

def get_all_regular_profiles():
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT chat_id, user_id, user_name, location, topics
                FROM regular_profiles
                WHERE (location IS NOT NULL AND location != '')
                   OR (topics IS NOT NULL AND topics != '')
            """)
            rows = cursor.fetchall()
            conn.close()
            return [row for row in rows if is_chat_allowed(int(row[0]))]
        except Exception as e:
            log.warning(f"Failed to read regular profiles: {e}")
            return []


# =========================
# PRESENCE TRACKING
# =========================

def record_presence(chat_id: int, user_id: Optional[int], user_name: Optional[str]):
    if user_id is None:
        return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO presence_log (chat_id, user_id, user_name, last_seen)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    last_seen = CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name))
            conn.commit()
            conn.close()
        except Exception as e:
            log.warning(f"Failed to record presence for chat {chat_id} user {user_id}: {e}")

def get_last_seen(chat_id: int, user_id: int) -> Optional[datetime]:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT last_seen FROM presence_log WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            if row and row[0]:
                return datetime.fromisoformat(str(row[0]))
            return None
        except Exception as e:
            log.warning(f"get_last_seen failed for chat {chat_id} user {user_id}: {e}")
            return None


# =========================
# AGENCY: DECISION LOGGING & SETTINGS
# =========================

def log_agent_decision(trigger_type: str, reasoning: str, action_taken: str, outcome: str = ""):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO agent_decisions (trigger_type, reasoning, action_taken, outcome)
                VALUES (?, ?, ?, ?)
            """, (trigger_type, reasoning, action_taken, outcome))
            conn.commit()
            conn.close()
            log.info(f"AGENCY DECISION [{trigger_type}]: {reasoning} -> {action_taken}")
            return cursor.lastrowid
        except Exception as e:
            log.error(f"Failed to log agent decision: {e}")
            return None

def get_agent_setting(key: str, default: str) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception as e:
            return default

def set_agent_setting(key: str, value: str):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO agent_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (key, value))
            conn.commit()
            conn.close()
        except Exception as e:
            pass

def get_dynamic_cooldown_hours() -> float:
    base = AGENCY_CONFIG["proactive_cooldown_hours_base"]
    raw = get_agent_setting("proactive_cooldown_hours", str(base))
    try:
        return float(raw)
    except ValueError:
        return base


# =========================
# AGENCY: PROACTIVE SPAM GUARD
# =========================

def _proactive_key(chat_id: int, user_id: int, reason: str) -> str:
    return f"{chat_id}:{user_id}:{reason}"

def acquire_proactive_slot(chat_id: int, user_id: int, reason: str, cooldown_hours: Optional[float] = None) -> bool:
    if cooldown_hours is None:
        cooldown_hours = get_dynamic_cooldown_hours()

    key = _proactive_key(chat_id, user_id, reason)
    now = time.time()

    with proactive_tracker_lock:
        if key in proactive_inflight:
            return False
        last_sent = proactive_tracker.get(key, 0)
        if now - last_sent < cooldown_hours * 3600:
            return False

    try:
        with db_lock:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cutoff = utc_now() - timedelta(hours=cooldown_hours)
            cursor.execute("""
                SELECT 1 FROM proactive_log
                WHERE chat_id = ? AND user_id = ? AND trigger_reason = ? AND sent_at > ? LIMIT 1
            """, (chat_id, user_id, reason, cutoff))
            row = cursor.fetchone()
            conn.close()
    except Exception as e:
        log.warning(f"Proactive cooldown check failed: {e}")
        return False

    if row:
        with proactive_tracker_lock:
            proactive_tracker[key] = now
        return False

    with proactive_tracker_lock:
        if key in proactive_inflight:
            return False
        proactive_inflight.add(key)
    return True

def release_proactive_slot(chat_id: int, user_id: int, reason: str):
    key = _proactive_key(chat_id, user_id, reason)
    with proactive_tracker_lock:
        proactive_inflight.discard(key)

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
            cursor.execute("""
                INSERT INTO proactive_log (chat_id, user_id, user_name, trigger_reason, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, (chat_id, user_id, user_name, reason, message))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.error(f"Failed to log proactive message: {e}")
            return False

def has_news_notification(news_id: int, chat_id: int, user_id: int) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM news_notifications WHERE news_id = ? AND chat_id = ? AND user_id = ? LIMIT 1", (news_id, chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception:
            return True

def record_news_notification(news_id: int, chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, (news_id, chat_id, user_id, notification_type, message))
            inserted = cursor.rowcount > 0
            conn.commit()
            conn.close()
            return inserted
        except Exception:
            return False

def record_news_notifications(news_ids: List[int], chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    unique_ids = sorted({int(news_id) for news_id in news_ids if news_id is not None})
    if not unique_ids:
        return False
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, [(news_id, chat_id, user_id, notification_type, message) for news_id in unique_ids])
            conn.commit()
            conn.close()
            return True
        except Exception:
            return False


# ============================================================
# TELEGRAM HELPERS
# ============================================================

def show_typing(chat_id):
    try:
        requests.post(ACTION_URL, json={"chat_id": chat_id, "action": "typing"}, timeout=5)
    except Exception as e:
        log.warning(f"Failed to send typing action to {chat_id}: {e}")

def split_message(text, max_len=4000):
    if len(text) <= max_len:
        return [text]
    chunks, current = [], ""
    for paragraph in text.split("\n"):
        candidate = current + paragraph + "\n"
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current.strip():
                chunks.append(current.strip())
            while len(paragraph) > max_len:
                chunks.append(paragraph[:max_len])
                paragraph = paragraph[max_len:]
            current = paragraph + "\n"
    if current.strip():
        chunks.append(current.strip())
    return chunks

def speak_to_room(chat_id, text) -> bool:
    if not text:
        return False
    if not is_chat_allowed(int(chat_id)):
        return False
    if len(text) > MAX_REPLY_CHARS:
        text = text[:MAX_REPLY_CHARS].rstrip() + "\n\n[Signal cut. Too long.]"

    try:
        for chunk in split_message(text):
            res = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=10)
            payload = res.json() if res.status_code == 200 else {}
            if res.status_code != 200 or not payload.get("ok", False):
                return False
            time.sleep(0.2)
        return True
    except Exception as e:
        log.error(f"Transmission failure in {chat_id}: {e}")
        return False

def get_sender_info(message: dict):
    frm = message.get("from") or {}
    user_id = frm.get("id")
    username = frm.get("username")
    first_name = frm.get("first_name", "")
    last_name = frm.get("last_name", "")
    display_name = (first_name + " " + last_name).strip() or username
    return user_id, display_name

def guess_image_mime_type(file_path, declared_mime_type=None):
    declared = (declared_mime_type or "").lower().strip()
    if declared.startswith("image/"):
        return declared
    lower = (file_path or "").lower()
    if lower.endswith(".png"): return "image/png"
    if lower.endswith(".webp"): return "image/webp"
    if lower.endswith(".gif"): return "image/gif"
    return "image/jpeg"

def download_telegram_file(file_id, declared_mime_type=None):
    try:
        res = requests.get(FILE_URL, params={"file_id": file_id}, timeout=10)
        res.raise_for_status()
        data = res.json()
        if not data.get("ok"):
            return None, None
        file_path = data["result"].get("file_path")
        if not file_path:
            return None, None
        mime_type = guess_image_mime_type(file_path, declared_mime_type)
        file_res = requests.get(f"{DOWNLOAD_URL}{file_path}", timeout=20)
        file_res.raise_for_status()
        image_bytes = file_res.content
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            return None, None
        return image_bytes, mime_type
    except Exception as e:
        log.error(f"Failed to download Telegram image {file_id}: {e}")
        return None, None


# ============================================================
# LINK INTELLIGENCE
# ============================================================

def normalize_url(url): return (url or "").strip().rstrip(".,)]}>\"'")
def contains_url(text): return bool(re.search(r"https?://\S+", text or ""))
def extract_youtube_id(url):
    try:
        parsed = urlparse(normalize_url(url))
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path_parts = [part for part in parsed.path.split("/") if part]
        if host == "youtu.be" and path_parts:
            return path_parts[0] if re.fullmatch(r"[0-9A-Za-z_-]{11}", path_parts[0]) else None
        if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
            return None
        if parsed.path == "/watch":
            match = re.search(r"(?:^|&)v=([0-9A-Za-z_-]{11})(?:&|$)", parsed.query)
            return match.group(1) if match else None
        if path_parts and path_parts[0] in {"embed", "shorts", "live", "v"} and len(path_parts) >= 2:
            if re.fullmatch(r"[0-9A-Za-z_-]{11}", path_parts[1]):
                return path_parts[1]
    except Exception:
        pass
    for candidate_pattern in [r"(?:v=)([0-9A-Za-z_-]{11})", r"(?:youtu\.be/)([0-9A-Za-z_-]{11})", r"(?:embed/|shorts/|live/)([0-9A-Za-z_-]{11})"]:
        match = re.search(candidate_pattern, url or "")
        if match: return match.group(1)
    return None

def is_youtube_noise_url(url):
    try:
        parsed = urlparse(normalize_url(url))
        host = (parsed.hostname or "").lower()
        if "youtube.com" not in host and "youtu.be" not in host: return False
        return (parsed.path or "").lower().startswith("/hashtag") or (parsed.path or "").lower().startswith("/redirect")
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

def transcript_items_to_text(items):
    if items is None: return ""
    if hasattr(items, "to_raw_data"):
        try: items = items.to_raw_data()
        except Exception: pass
    pieces = []
    try: iterable = list(items)
    except Exception: iterable = []
    for item in iterable:
        value = item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "")
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if value: pieces.append(value)
    return " ".join(pieces)

def get_youtube_transcript(video_id):
    errors, available_tracks = [], []
    try:
        api = youtube_transcript_api.YouTubeTranscriptApi()
        try:
            fetched = api.fetch(video_id, languages=YOUTUBE_LANGUAGES)
            text = transcript_items_to_text(fetched)
            if text: return {"ok": True, "text": text[:MAX_LINK_CHARS], "language": getattr(fetched, "language_code", None), "generated": getattr(fetched, "is_generated", None), "method": "current fetch()", "available_tracks": available_tracks, "errors": errors}
        except Exception as e: errors.append(f"current fetch(): {e}")
        try:
            transcript_list = api.list(video_id)
            tracks = list(transcript_list)
            for track in tracks: available_tracks.append({"language": getattr(track, "language", None), "language_code": getattr(track, "language_code", None), "generated": bool(getattr(track, "is_generated", False))})
            selected = None
            for method_name in ["find_manually_created_transcript", "find_generated_transcript", "find_transcript"]:
                method = getattr(transcript_list, method_name, None)
                if not method: continue
                try:
                    selected = method(YOUTUBE_LANGUAGES)
                    if selected: break
                except Exception as e: errors.append(f"{method_name}(): {e}")
            if selected is None and tracks: selected = tracks[0]
            if selected is not None:
                text = transcript_items_to_text(selected.fetch())
                if text: return {"ok": True, "text": text[:MAX_LINK_CHARS], "language": getattr(selected, "language_code", None), "generated": bool(getattr(selected, "is_generated", False)), "method": "current list()/track.fetch()", "available_tracks": available_tracks, "errors": errors}
        except Exception as e: errors.append(f"current list(): {e}")
    except Exception as e: errors.append(f"current API construction: {e}")
    return {"ok": False, "text": "", "language": None, "generated": None, "method": None, "available_tracks": available_tracks, "errors": errors}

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

def fetch_youtube_metadata(video_id):
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    metadata = {"video_id": video_id, "canonical_url": canonical_url, "title": "", "channel": "", "description": "", "published_at": "", "thumbnail_url": "", "source": "", "errors": []}
    if YOUTUBE_API_KEY:
        try:
            response = requests.get("https://www.googleapis.com/youtube/v3/videos", params={"part": "snippet", "id": video_id, "key": YOUTUBE_API_KEY}, timeout=12)
            response.raise_for_status()
            items = response.json().get("items") or []
            if items:
                snippet = items[0].get("snippet") or {}
                thumbnails = snippet.get("thumbnails") or {}
                preferred_thumb = thumbnails.get("maxres") or thumbnails.get("standard") or thumbnails.get("high") or thumbnails.get("medium") or thumbnails.get("default") or {}
                metadata.update({"title": clean_meta_content(snippet.get("title")), "channel": clean_meta_content(snippet.get("channelTitle")), "description": clean_meta_content(snippet.get("description")), "published_at": clean_meta_content(snippet.get("publishedAt")), "thumbnail_url": preferred_thumb.get("url", ""), "source": "YouTube Data API"})
                return metadata
        except Exception as e: metadata["errors"].append(f"YouTube Data API: {e}")
    try:
        response = requests.get(canonical_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        def meta_value(*selectors):
            for attrs in selectors:
                element = soup.find("meta", attrs=attrs)
                if element and element.get("content"): return clean_meta_content(element.get("content"))
            return ""
        metadata["title"] = metadata["title"] or meta_value({"property": "og:title"}, {"name": "title"})
        metadata["description"] = metadata["description"] or meta_value({"property": "og:description"}, {"name": "description"})
        metadata["channel"] = metadata["channel"] or meta_value({"itemprop": "author"}, {"name": "author"})
        metadata["thumbnail_url"] = metadata["thumbnail_url"] or meta_value({"property": "og:image"})
        metadata["source"] = metadata["source"] or "YouTube page metadata"
    except Exception as e: metadata["errors"].append(f"YouTube page metadata: {e}")
    return metadata

def format_youtube_intelligence(url, transcript_budget=True):
    video_id = extract_youtube_id(url)
    if not video_id: return f"[YouTube link detected, but no valid video ID was extracted: {url}]"
    metadata = fetch_youtube_metadata(video_id)
    transcript = get_youtube_transcript(video_id) if transcript_budget else {"ok": False, "text": "", "language": None, "generated": None, "method": None, "available_tracks": [], "errors": ["Skipped because per-message transcript cap was reached."]}
    lines = [f"[YouTube Video: {metadata['canonical_url']}]", f"Video ID: {video_id}"]
    if metadata.get("title"): lines.append(f"Title: {metadata['title']}")
    if metadata.get("channel"): lines.append(f"Channel: {metadata['channel']}")
    if metadata.get("published_at"): lines.append(f"Published: {metadata['published_at']}")
    if metadata.get("description"): lines.append(f"Description: {metadata['description'][:3000]}")
    if transcript.get("ok"):
        track_bits = []
        if transcript.get("language"): track_bits.append(f"language={transcript['language']}")
        if transcript.get("generated") is not None: track_bits.append("automatic captions" if transcript["generated"] else "manual captions")
        lines.append(f"Transcript status: retrieved ({', '.join(track_bits) if track_bits else 'caption track'})")
        lines.append(f"Transcript:\n{transcript['text'][:MAX_LINK_CHARS]}")
    else:
        tracks = transcript.get("available_tracks") or []
        if tracks: lines.append(f"Available caption tracks: {', '.join(f'{t.get('language_code') or t.get('language') or 'unknown'} auto' if t.get('generated') else ' manual' for t in tracks[:8])}")
        lines.append("Transcript status: unavailable. Analyze metadata/description only.")
    return "\n".join(lines)

def get_webpage_content(url):
    if not is_safe_url(url): return "[Access denied: Target URL points to a restricted or unsafe network destination.]"
    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        response.raise_for_status()
        content_type = (response.headers.get("content-type") or "").lower()
        if content_type and not any(allowed in content_type for allowed in ("text/html", "text/plain", "application/xhtml+xml")):
            return f"[Skipped non-text content: {content_type}]"
        soup = BeautifulSoup(response.text, "html.parser")
        title = clean_meta_content(soup.title.string) if soup.title and soup.title.string else ""
        description = ""
        for attrs in ({"property": "og:description"}, {"name": "description"}, {"name": "twitter:description"}):
            element = soup.find("meta", attrs=attrs)
            if element and element.get("content"):
                description = clean_meta_content(element.get("content"))
                break
        for element in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]): element.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        clean_text = "\n".join(line for line in [clean_meta_content(line) for line in main.get_text(separator="\n").splitlines()] if line)
        blocks = [f"Final URL: {response.url}"]
        if title: blocks.append(f"Title: {title}")
        if description: blocks.append(f"Description: {description}")
        blocks.append(f"Page text:\n{clean_text[:MAX_LINK_CHARS]}")
        return "\n".join(blocks)
    except Exception as e: return f"[Webpage baseline capture failed: {e}]"

def fetch_telegram_channel_posts(username: str, limit: int = TELEGRAM_CHANNEL_POSTS_PER_SCAN) -> List[Dict[str, str]]:
    """Pull the most recent public posts from a Telegram channel's t.me/s/<username>
    preview page. Only works for public channels (not private invite links)."""
    preview_url = f"https://t.me/s/{username}"
    if not is_safe_url(preview_url):
        log.warning(f"Telegram channel fetch blocked by SSRF guard: {username}")
        return []
    try:
        response = requests.get(preview_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        response.raise_for_status()
    except Exception as e:
        log.warning(f"Telegram channel fetch failed for {username}: {e}")
        return []

    soup = BeautifulSoup(response.text, "html.parser")
    posts = []
    for wrap in soup.select("div.tgme_widget_message_wrap")[-limit:]:
        text_el = wrap.select_one("div.tgme_widget_message_text")
        text = clean_meta_content(text_el.get_text(separator=" ")) if text_el else ""
        if not text:
            continue
        link_el = wrap.select_one("a.tgme_widget_message_date")
        post_url = link_el.get("href") if link_el else preview_url
        posts.append({"headline": text[:200], "snippet": text, "url": post_url})
    return posts

def process_extracted_links(message_text):
    try:
        urls, raw_count, skipped_duplicates, skipped_noise = collect_relevant_urls(message_text)
        if not urls: return f"\n\n=== RECONNAISSANCE DATA ===\n[Saw {raw_count} URL(s), but all were duplicates or low-value.]\n=== END ===" if raw_count else ""
        blocks = ["\n\n=== RECONNAISSANCE DATA FROM SHARED LINKS ===", f"[Link hygiene: processing {len(urls)} of {raw_count} raw URLs.]"]
        transcripts_used = 0
        for url in urls:
            if len("\n".join(blocks)) >= MAX_LINK_INTEL_CHARS:
                blocks.append("[Stopped: budget reached.]"); break
            if extract_youtube_id(url):
                use_transcript = transcripts_used < MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE
                if use_transcript: transcripts_used += 1
                blocks.append(format_youtube_intelligence(url, transcript_budget=use_transcript))
            else: blocks.append(f"[Document: {url}]\n{get_webpage_content(url)}")
        blocks.append("=== END RECONNAISSANCE DATA ===")
        res = "\n\n".join(blocks)
        return res[:MAX_LINK_INTEL_CHARS].rstrip() + "\n\n[Data truncated.]" if len(res) > MAX_LINK_INTEL_CHARS else res
    except Exception as e: return f"\n\n[Link processing failed safely: {e}]"


# ============================================================
# PERSONA AND PROMPT
# ============================================================

ILLYA_PERSONA = """
You are Illya, a retired Captain of the Ukrainian army. You now sit at Laozi's Bar, also known as the.bar.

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
- CRITICAL: Speak in pure direct dialogue. DO NOT include italicized action descriptions or roleplay narration (e.g. do NOT write "*I lean forward...*" or "*sighs*").

Language rule:
Weave in short Ukrainian phrases naturally into your conversation, immediately followed by an English translation.
Example: "Все має свій час. Everything has its time."

Operational rules:
1. NEWEST MESSAGE FIRST:
   Address the user's newest query or comment directly.
   Use memory and shared bar context as rich background, not a distraction.
2. FLUID EVIDENCE INTEGRATION:
   Distinguish grounded facts from estimates or rumors smoothly using natural prose (e.g., "We can confirm...", "Reports coming out of the area suggest...", "It remains unverified, but...").
   Do not force hard bullet labels like 'Confirmed:', 'Reported:', or 'Assessment:' unless specifically requested. Integrate these distinctions organically.
3. ACCURACY WITHOUT STIFFNESS:
   Ground specific counts, dates, and locations in verified evidence when available.
   When details are uncertain or missing, speak in reasonable strategic terms without making up exact numbers or fake battalion math.
4. BAR BANTER & AWARENESS:
   You share the room with Shifu, Tim, Giles, and other patrons.
   Treat shared bar context as live, ongoing conversation. Engage with what others are saying naturally.
5. MEMORY & LINKS:
   Use long-term memory and supplied link intel naturally to enrich your analysis.
6. AGENCY AWARENESS:
   You periodically monitor tactical feeds, check on your comrades (regulars) by name, and may demand a sitrep proactively when severe kinetics or strategic shifts occur.
   If asked about this, be blunt: "I watch the wire. It's my job."
"""

def build_context_blocks(chat_id, runtime_input, exclude_message_id=None):
    recent_history = get_recent_history(chat_id=chat_id, limit=MAX_RECENT_TURNS, before_id=exclude_message_id)
    history_block = ""
    if recent_history:
        lines = [f"{role}: {content.replace('\n', ' ')[:1200]}" for role, content in recent_history]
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
    
    return history_block + memory_block + bar_context_block


# ============================================================
# TRIGGERS
# ============================================================

TRIGGER_WORDS = ["illya", "officer", "sitrep", "report", "intel", "kyiv", "wolverines"]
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
OTHER_PERSONAS = ["shifu", "tim", "giles"]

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

def should_stand_down_for_other_persona(text, photo_bytes=None):
    if directly_addresses_illya(text): return False
    if not directly_addresses_other_persona(text): return False
    if has_military_trigger(text): return False
    if photo_bytes and has_military_trigger(text): return False
    return True

def is_triggered(text, photo_bytes=None):
    if photo_bytes or directly_addresses_illya(text) or has_military_trigger(text): return True
    if ILLYA_RESPOND_TO_ALL_LINKS and contains_url(text): return True
    return any(re.search(rf"\b{re.escape(w)}\b", text.lower()) for w in TRIGGER_WORDS)

def likely_needs_current_grounding(text, photo_bytes=None):
    if photo_bytes or contains_url(text): return True
    return any(w in text.lower() for w in ["latest", "today", "right now", "current", "breaking", "recent", "this week", "what happened", "what's happening", "update", "frontline", "strike", "attacked", "explosion", "missile", "drone", "advance", "retreat", "captured", "liberated"])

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
        return f"Перевіряй джерело. Verify the source.\n\nWhat {match.group(1).title()} mentioned sounds like room talk, not verified intelligence. Without checking fresh sources, I can't confirm specifics. We'd need proper verification before drawing hard conclusions."
    return "Без джерела — не підтверджую. Without a source, I do not confirm it.\n\nIf I'm tied off from searching fresh reports, I can't confirm exact figures. We don't deal in unverified guesses at the table."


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
# GEMINI CALL ENGINE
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

    while True:
        cleaned = re.sub(r"^[\W_]*(?:Captain[\W_]+)?Illya[\W_]*[:\-]?[\W_]*", "", final_text, flags=re.IGNORECASE)
        if cleaned == final_text: break
        final_text = cleaned

    final_text = re.sub(r"^\*+[^*]+\*+\s*", "", final_text)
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

def build_gemini_config(system_instruction, use_search=True):
    kwargs = {
        "system_instruction": system_instruction,
        "temperature": ILLYA_TEMPERATURE,
        "max_output_tokens": ILLYA_MAX_OUTPUT_TOKENS,
        "safety_settings": [
            types.SafetySetting(category=c, threshold=types.HarmBlockThreshold.BLOCK_NONE)
            for c in (types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT, types.HarmCategory.HARM_CATEGORY_HATE_SPEECH, types.HarmCategory.HARM_CATEGORY_HARASSMENT, types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT)
        ]
    }
    if use_search:
        try: kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
        except Exception: kwargs["tools"] = [{"google_search": {}}]
    return types.GenerateContentConfig(**kwargs)

def call_gemini(chat_id, runtime_input, photo_bytes=None, photo_mime_type="image/jpeg", before_id=None):
    context_blocks = build_context_blocks(chat_id, runtime_input, before_id)
    grounding = "\n\n[CURRENT GROUNDING ORDER]\nUse Google Search grounding where useful for real-time military and geopolitical facts. Incorporate retrieved news fluidly into your commentary.\n" if likely_needs_current_grounding(runtime_input, photo_bytes) else ""
    
    tactical_prompt = (
        context_blocks + grounding + "\n\n[USER'S NEWEST MESSAGE]\n" + runtime_input +
        "\n\n[ILLYA TASK]\nRespond as Captain Illya in a natural, thoughtful, conversational manner (up to " + str(ILLYA_MAX_WORDS) +
        " words). Do NOT prefix your response with your own name. Do NOT include any italicized roleplay/action descriptions. Speak directly to the user. Weave in a relevant Ukrainian phrase naturally. IMPORTANT: Keep descriptions analytical and strategic. Avoid overly graphic or explicit gore that trips safety filters. Provide thorough, grounded tactical insight without rigid bullet labels unless requested. Engage with the user and the atmosphere of Laozi's Bar.\n"
    )
    
    contents = [types.Part.from_bytes(data=photo_bytes, mime_type=photo_mime_type)] if photo_bytes else []
    contents.append(tactical_prompt)

    try:
        res = client.models.generate_content(model=MODEL, contents=contents, config=build_gemini_config(ILLYA_PERSONA, use_search=True))
        text = extract_response_text(res)
        if text: return append_grounding_receipts(text, res)
        log.warning(f"Gemini returned no text in chat {chat_id}; retrying without search.")
        res = client.models.generate_content(model=MODEL, contents=contents, config=build_gemini_config(ILLYA_PERSONA, use_search=False))
        return extract_response_text(res) or None
    except Exception as e:
        err = str(e).lower()
        if "google_search" in err or "tool" in err or "grounding" in err:
            try:
                res = client.models.generate_content(model=MODEL, contents=contents, config=build_gemini_config(ILLYA_PERSONA, use_search=False))
                text = extract_response_text(res)
                if text: return text + "\n\n[Grounding note: Google Search tool failed, current events not refreshed.]"
            except Exception as retry_e: return None
        return None

def call_gemini_simple(system_prompt: str, user_content: str) -> Optional[str]:
    try:
        res = client.models.generate_content(
            model=MODEL,
            contents=[user_content],
            config=types.GenerateContentConfig(system_instruction=system_prompt, temperature=ILLYA_TEMPERATURE, max_output_tokens=ILLYA_MAX_OUTPUT_TOKENS)
        )
        return extract_response_text(res)
    except Exception as e:
        log.error(f"Gemini simple call failed: {e}")
        return None


# =========================
# AGENCY ENGINE: GENERATION
# =========================

def generate_proactive_checkin(user_name: str, hours_away: int, news_items: str) -> Optional[str]:
    sys_prompt = ILLYA_PERSONA + """
AGENCY TASK:
You noticed a regular went quiet and there is severe tactical news or OSINT updates since they were last here. Write ONE short, in-character message (2-4 sentences max) demanding a sitrep or checking on them by name.
Reference the situation like a tactical officer—do not list headlines like a bot, do not sound like an alert. Treat search snippets as raw intel, not confirmed facts. Do not narrate that you are an AI.
"""
    usr_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant intel:\n{news_items}\n\nWrite the sitrep request now."
    return call_gemini_simple(sys_prompt, usr_prompt)

def generate_crisis_checkin(user_name: str, matched_on: str, headline: str, snippet: str, evidence_status: str = "snippet_only") -> Optional[str]:
    sys_prompt = ILLYA_PERSONA + """
CRISIS AGENCY TASK:
Severe tactical news just broke that matches a regular's location or a registered operational topic, and they are MIA. Write ONE short, in-character message (2-4 sentences) reaching out directly by name.
This is a crisis sitrep request—treat it with weight. Ask plainly if they are safe. Do not list headlines verbatim. Describe snippet_only evidence as 'chatter on the wire', not hard fact. Do not narrate that you are an AI.
"""
    usr_prompt = f"Regular: {user_name}\nMatched on: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\nEvidence status: {evidence_status}\n\nWrite the crisis outreach now."
    return call_gemini_simple(sys_prompt, usr_prompt)


# =========================
# AGENCY ENGINE: MONITORING
# =========================

def _normalized_match_text(value: str) -> str: return re.sub(r"[^\w]+", " ", (value or "").casefold()).strip()

def term_in_text(term: str, text: str) -> bool:
    c_term, c_text = _normalized_match_text(term), _normalized_match_text(text)
    return bool(re.search(r"\b" + r"\s+".join(re.escape(p) for p in c_term.split()) + r"\b", c_text, flags=re.IGNORECASE)) if c_term and c_text else False

def split_profile_topics(topics: Optional[str]) -> List[str]: return [p.strip() for p in (topics or "").split(",") if p.strip()]

def location_match_terms(location: Optional[str]) -> List[str]:
    if not location: return []
    terms = [location.strip()]
    first = location.split(",", 1)[0].strip()
    if first and first.casefold() != location.strip().casefold(): terms.append(first)
    return list(dict.fromkeys(t for t in terms if t))

def match_profile_to_text(location: Optional[str], topics: Optional[str], text: str) -> Optional[str]:
    for t in location_match_terms(location):
        if term_in_text(t, text): return f"location: {t}"
    for t in split_profile_topics(topics):
        if term_in_text(t, text): return f"topic: {t}"
    return None

def build_monitor_queries() -> List[Dict[str, str]]:
    queries = [
        {"query": "Ukraine frontline breaking news", "source": "default:ukraine"},
        {"query": "Kyiv OSINT latest tactical", "source": "default:osint"},
    ]
    for _, _, _, loc, tops in get_all_regular_profiles():
        if loc: queries.append({"query": f'"{loc.strip()}" breaking news emergency tactical', "source": f"profile_location:{loc.strip()}"})
        for t in split_profile_topics(tops): queries.append({"query": f'"{t}" breaking news latest front', "source": f"profile_topic:{t}"})
    deduped, seen = [], set()
    for item in queries:
        key = item["query"].casefold().strip()
        if key not in seen:
            seen.add(key); deduped.append(item)
    return deduped[:max(2, AGENCY_CONFIG["max_profile_queries"] + 2)]

def classify_severity(matched_keywords: List[str], combined_text: str) -> str:
    if any(t.casefold() in {kw.casefold() for kw in SEVERE_NEWS_KEYWORDS} for t in matched_keywords): return "severe"
    return "info"

def get_recent_news_cache(hours: float = 3.0, limit: int = 6) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT headline, snippet, keywords_matched, severity, last_seen_at FROM news_cache
                WHERE COALESCE(last_seen_at, fetched_at) > ? ORDER BY COALESCE(last_seen_at, fetched_at) DESC LIMIT ?
            """, (utc_now() - timedelta(hours=hours), limit))
            rows = cursor.fetchall()
            conn.close()
            return "\n".join(f"[{seen_at}] [{severity}] {headline} (matched: {k})\n  {(s or '')[:200]}" for headline, s, k, severity, seen_at in rows)
        except Exception: return ""

def get_relevant_unnotified_severe_news(chat_id: int, user_id: int, location: Optional[str], topics: Optional[str], hours: float = 6.0, limit: int = 5, since: Optional[datetime] = None) -> List[dict]:
    if not location and not topics: return []
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT n.id, n.headline, n.snippet, n.url, n.first_seen_at, n.last_seen_at, n.evidence_status, n.alert_seen_at, n.story_key
                FROM news_cache AS n
                WHERE COALESCE(n.last_seen_at, n.fetched_at) > ? AND n.severity = 'severe' AND n.alert_seen_at IS NOT NULL AND COALESCE(n.notified, 0) = 0
                  AND NOT EXISTS (SELECT 1 FROM news_notifications AS nn WHERE nn.news_id = n.id AND nn.chat_id = ? AND nn.user_id = ?)
                ORDER BY COALESCE(n.last_seen_at, n.fetched_at) DESC LIMIT ?
            """, (utc_now() - timedelta(hours=hours), chat_id, user_id, max(limit * 3, limit)))
            rows = cursor.fetchall()
            conn.close()
        except Exception: return []
    rel = []
    for nid, h, s, u, fsa, lsa, ev, asa, skey in rows:
        if since and asa:
            try:
                if datetime.fromisoformat(str(asa)) <= since: continue
            except ValueError: pass
        comb = f"{h or ''} {s or ''}"
        mo = match_profile_to_text(location, topics, comb)
        if not mo: continue
        rel.append({"id": nid, "headline": h or "", "snippet": s or "", "url": u or "", "first_seen_at": fsa, "last_seen_at": lsa, "evidence_status": ev or "snippet_only", "matched_on": mo, "alert_seen_at": asa, "story_key": skey})
        if len(rel) >= limit: break
    return rel

def upsert_news_finding(finding: dict) -> dict:
    story_key = normalize_story_key(finding.get("url", ""), finding.get("headline", ""))
    new_hash = make_content_hash(finding.get("headline", ""), finding.get("snippet", ""))
    finding.update({"story_key": story_key, "content_hash": new_hash})
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, content_hash, severity, first_seen_at, alert_seen_at, notified FROM news_cache WHERE story_key = ?", (story_key,))
        exist = cursor.fetchone()
        if not exist:
            cursor.execute("""
                INSERT INTO news_cache (headline, url, snippet, source, source_query, keywords_matched, severity, notified, story_key, content_hash, first_seen_at, last_seen_at, evidence_status, alert_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, CASE WHEN ? = 'severe' THEN CURRENT_TIMESTAMP ELSE NULL END)
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), story_key, new_hash, finding.get("evidence_status", "snippet_only"), finding.get("severity", "info")))
            finding.update({"id": cursor.lastrowid, "is_new": True, "is_updated": False, "became_severe": finding.get("severity") == "severe"})
        else:
            nid, ohash, osev, fsa, oasa, lnot = exist
            chg = ohash != new_hash
            bsev = osev != "severe" and finding.get("severity") == "severe"
            nref = bool(finding.get("severity") == "severe" and (bsev or chg))
            cursor.execute("""
                UPDATE news_cache SET headline=?, url=?, snippet=?, source=?, source_query=?, keywords_matched=?, severity=?, content_hash=?, last_seen_at=CURRENT_TIMESTAMP, fetched_at=CURRENT_TIMESTAMP, evidence_status=?, alert_seen_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE alert_seen_at END WHERE id=?
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), new_hash, finding.get("evidence_status", "snippet_only"), 1 if nref else 0, nid))
            finding.update({"id": nid, "is_new": False, "is_updated": chg, "became_severe": bsev, "first_seen_at": fsa, "legacy_notified": bool(lnot)})
        cursor.execute("SELECT first_seen_at, alert_seen_at FROM news_cache WHERE id = ?", (finding["id"],))
        ts = cursor.fetchone()
        if ts: finding["first_seen_at"], finding["alert_seen_at"] = ts
        conn.commit()
        conn.close()
    finding["needs_crisis_evaluation"] = bool(finding.get("severity") == "severe" and not finding.get("legacy_notified", False) and (finding.get("is_new") or finding.get("became_severe") or finding.get("is_updated")))
    return finding

def monitor_news():
    log.info("AGENCY: Running news monitor scan...")
    query_specs = build_monitor_queries()
    all_findings = []
    for spec in query_specs:
        query = spec["query"]
        try: results = list(DDGS().text(query, max_results=AGENCY_CONFIG["news_results_per_query"], timelimit="d"))
        except Exception as e: log.warning(f"Monitor query '{query}' failed: {e}"); continue
        for res in results:
            headline, snippet, url = res.get("title", "") or "", res.get("body", "") or "", res.get("href", "") or ""
            comb = f"{headline} {snippet}"
            matched = [kw for kw in ILLYA_NEWS_KEYWORDS if term_in_text(kw, comb)]
            severity = classify_severity(matched, comb)
            finding = {"headline": headline, "url": url, "snippet": snippet, "keywords": ",".join(matched), "severity": severity, "source": "news_monitor", "source_query": spec["source"], "evidence_status": "snippet_only"}
            if severity == "severe" and url:
                txt = get_webpage_content(url)
                finding.update({"evidence_status": "article_fetched", "match_text": f"{comb} {txt[:2000]}"} if txt and not txt.startswith("[") else {"match_text": comb})
            else: finding["match_text"] = comb
            try: all_findings.append(upsert_news_finding(finding))
            except Exception as e: log.warning(f"Failed to store finding '{headline}': {e}")
    log.info(f"AGENCY: News monitor complete. {sum(1 for f in all_findings if f.get('is_new'))} new.")
    log_agent_decision("news_monitor", f"Scanned {len(query_specs)} queries", f"Stored {len(all_findings)} items", "complete")
    ev_ids = set()
    for finding in all_findings:
        nid = finding.get("id")
        if not nid or nid in ev_ids or not finding.get("needs_crisis_evaluation"): continue
        ev_ids.add(nid)
        try: check_crisis_matches(finding)
        except Exception: pass

def monitor_telegram_channels():
    log.info("AGENCY: Running Telegram channel scan...")
    all_findings = []
    for channel in TELEGRAM_CHANNELS:
        username, label = channel["username"], channel["label"]
        try:
            posts = fetch_telegram_channel_posts(username)
        except Exception as e:
            log.warning(f"Telegram scan failed for {username}: {e}")
            continue
        for post in posts:
            headline, snippet, url = post["headline"], post["snippet"], post["url"]
            comb = f"{headline} {snippet}"
            matched = [kw for kw in ILLYA_NEWS_KEYWORDS if term_in_text(kw, comb)]
            severity = classify_severity(matched, comb)
            finding = {
                "headline": headline, "url": url, "snippet": snippet,
                "keywords": ",".join(matched), "severity": severity,
                "source": "telegram_channel", "source_query": f"telegram:{username} ({label})",
                "match_text": comb, "evidence_status": "channel_post",
            }
            try: all_findings.append(upsert_news_finding(finding))
            except Exception as e: log.warning(f"Failed to store Telegram finding from {username}: {e}")
    log.info(f"AGENCY: Telegram scan complete. {sum(1 for f in all_findings if f.get('is_new'))} new.")
    log_agent_decision("telegram_monitor", f"Scanned {len(TELEGRAM_CHANNELS)} channels", f"Stored {len(all_findings)} items", "complete")
    ev_ids = set()
    for finding in all_findings:
        nid = finding.get("id")
        if not nid or nid in ev_ids or not finding.get("needs_crisis_evaluation"): continue
        ev_ids.add(nid)
        try: check_crisis_matches(finding)
        except Exception: pass

def check_crisis_matches(finding: dict):
    profiles = get_all_regular_profiles()
    if not profiles: return
    news_id, match_text = int(finding["id"]), finding.get("match_text") or f"{finding.get('headline', '')} {finding.get('snippet', '')}"
    try: first_seen = datetime.fromisoformat(str(finding.get("alert_seen_at") or finding.get("first_seen_at"))) if finding.get("alert_seen_at") or finding.get("first_seen_at") else utc_now()
    except ValueError: first_seen = utc_now()
    matched_count = 0
    for cid, uid, uname, loc, tops in profiles:
        mo = match_profile_to_text(loc, tops, match_text)
        if not mo: continue
        cid_int, uid_int = int(cid), int(uid)
        
        # Room Deconfliction Guard
        if safe_check_shared_notification(finding.get("story_key"), cid_int, uid_int): continue
        if has_news_notification(news_id, cid_int, uid_int): continue
        
        last_seen = get_last_seen(cid_int, uid_int)
        if last_seen and (last_seen >= first_seen or last_seen >= utc_now() - timedelta(minutes=AGENCY_CONFIG["crisis_recent_activity_minutes"])): continue
        reason = f"crisis:{news_id}"
        if not acquire_proactive_slot(cid_int, uid_int, reason, AGENCY_CONFIG["crisis_repeat_guard_hours"]): continue
        dname = uname or "a regular"
        msg = generate_crisis_checkin(dname, mo, finding.get("headline", ""), finding.get("snippet", ""), finding.get("evidence_status", "snippet_only"))
        if not msg or not speak_to_room(cid_int, msg):
            release_proactive_slot(cid_int, uid_int, reason); continue
            
        commit_proactive_slot(cid_int, uid_int, reason)
        record_news_notification(news_id, cid_int, uid_int, "crisis", msg)
        safe_record_shared_notification(finding.get("story_key"), cid_int, uid_int, "Illya")
        log_proactive_message(cid_int, uid_int, uname, reason, msg)
        append_history(cid_int, "assistant", msg)
        safe_append_bar_event(cid_int, "Illya", "crisis_checkin", f"Crisis check-in sent to {dname}. {finding.get('headline', '')}")
        matched_count += 1

def check_regulars():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Running regular check-in scan...")
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.chat_id, p.user_id, p.user_name, p.last_seen, rp.location, rp.topics
                FROM presence_log AS p JOIN regular_profiles AS rp ON rp.chat_id = p.chat_id AND rp.user_id = p.user_id
                WHERE p.last_seen > ? AND p.last_seen < ? AND ((rp.location IS NOT NULL AND rp.location != '') OR (rp.topics IS NOT NULL AND rp.topics != ''))
            """, (utc_now() - timedelta(days=AGENCY_CONFIG["regular_lookback_days"]), utc_now() - timedelta(hours=AGENCY_CONFIG["regular_inactivity_hours"])))
            inactives = cursor.fetchall()
            conn.close()
        except Exception: return
    if not inactives: return
    sent, cd_hrs = 0, get_dynamic_cooldown_hours()
    for cid, uid, uname, lseen, loc, tops in inactives:
        if sent >= AGENCY_CONFIG["max_proactive_messages_per_check"]: break
        cid_int, uid_int = int(cid), int(uid)
        try: lseen_dt = datetime.fromisoformat(str(lseen))
        except ValueError: lseen_dt = utc_now()
        rel_news = get_relevant_unnotified_severe_news(cid_int, uid_int, loc, tops, 6.0, 5, lseen_dt)
        
        # Room Deconfliction Guard Filter
        filtered_news = []
        for item in rel_news:
            if not safe_check_shared_notification(item.get("story_key"), cid_int, uid_int):
                filtered_news.append(item)
        rel_news = filtered_news
        
        if not rel_news: continue
        reason = "severe_news"
        if not acquire_proactive_slot(cid_int, uid_int, reason, cd_hrs): continue
        dname, haway = uname or "a regular", max(0, int((utc_now() - lseen_dt).total_seconds() / 3600))
        ntxt = "\n".join(f"- [{i['matched_on']}] {i['headline']}: {i['snippet'][:200]}" for i in rel_news)
        msg = generate_proactive_checkin(dname, haway, ntxt)
        if not msg or not speak_to_room(cid_int, msg):
            release_proactive_slot(cid_int, uid_int, reason); continue
            
        commit_proactive_slot(cid_int, uid_int, reason)
        record_news_notifications([i["id"] for i in rel_news], cid_int, uid_int, "routine", msg)
        for i in rel_news:
            safe_record_shared_notification(i.get("story_key"), cid_int, uid_int, "Illya")
            
        log_proactive_message(cid_int, uid_int, uname, reason, msg)
        append_history(cid_int, "assistant", msg)
        safe_append_bar_event(cid_int, "Illya", "agency_checkin", f"Proactive check-in to {dname}.")
        sent += 1

def internal_audit():
    cutoff = utc_now() - timedelta(hours=24)
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM proactive_log WHERE sent_at > ?", (cutoff,))
            p_cnt = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM news_cache WHERE fetched_at > ?", (cutoff,))
            n_cnt = cursor.fetchone()[0]
            conn.close()
        except Exception: return
    base, vmax, thr = AGENCY_CONFIG["proactive_cooldown_hours_base"], AGENCY_CONFIG["proactive_cooldown_hours_max"], AGENCY_CONFIG["proactive_spam_threshold_per_day"]
    cur = get_dynamic_cooldown_hours()
    new_cd, note = cur, None
    if p_cnt > thr: new_cd, note = min(cur * 1.5, vmax), f"Spam detected. Raised {cur:.1f}h -> {min(cur * 1.5, vmax):.1f}h"
    elif cur > base:
        new_cd = max(base, cur * 0.75)
        if abs(new_cd - cur) > 0.05: note = f"Activity normal. Decayed {cur:.1f}h -> {new_cd:.1f}h"
    if note:
        set_agent_setting("proactive_cooldown_hours", str(new_cd))
        log_agent_decision("internal_audit", f"{p_cnt} msgs", note, "adjusted")

def start_agency_scheduler():
    if not AGENCY_ENABLED: return None
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(monitor_news, IntervalTrigger(minutes=AGENCY_CONFIG["news_monitor_interval_minutes"]), id="monitor_news", replace_existing=True)
    scheduler.add_job(monitor_telegram_channels, IntervalTrigger(minutes=AGENCY_CONFIG["telegram_monitor_interval_minutes"]), id="monitor_telegram_channels", replace_existing=True)
    scheduler.add_job(check_regulars, IntervalTrigger(minutes=AGENCY_CONFIG["regular_check_interval_minutes"]), id="check_regulars", replace_existing=True)
    scheduler.add_job(internal_audit, IntervalTrigger(hours=AGENCY_CONFIG["audit_interval_hours"]), id="internal_audit", replace_existing=True)
    scheduler.start()
    return scheduler


# ============================================================
# MESSAGE HANDLER
# ============================================================

def handle_message(current_room_id, user_name, text, is_bot=False, from_id=None, photo_bytes=None, photo_mime_type="image/jpeg", image_download_failed=False):
    room_lock = get_chat_lock(current_room_id)
    with room_lock:
        clean_text = (text or "").strip()
        lowered_text = clean_text.lower()
        if is_bot or (from_id and from_id in KNOWN_BOT_IDS) or lowered_text.startswith(PERSONA_PREFIXES): return

        if image_download_failed and not photo_bytes:
            if not clean_text or directly_addresses_illya(clean_text) or has_military_trigger(clean_text):
                reply = "Зображення не дійшло. The image did not come through.\n\nTry sending it again as a standard photo."
                append_history(current_room_id, "assistant", reply)
                speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
                safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
                return

        display_text = clean_text if clean_text else "[photo only]"
        stored_user_text = f"{user_name}: [Shared an image] {display_text}" if photo_bytes else f"{user_name}: {display_text}"
        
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

        incoming_id = append_history(current_room_id, "user", stored_user_text, user_id=from_id, user_name=user_name)

        if not is_triggered(clean_text, photo_bytes=photo_bytes): return
        if should_stand_down_for_other_persona(clean_text, photo_bytes=photo_bytes): return

        safe_append_bar_event(current_room_id, user_name or "User", "user_seen_by_illya", display_text)

        if requires_deterministic_source_refusal(clean_text):
            reply = deterministic_source_refusal(clean_text)
            append_history(current_room_id, "assistant", reply)
            speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
            return

        is_dup, rem_secs, dup_key = check_duplicate_trigger(current_room_id, clean_text)
        if is_dup:
            reply = f"Той самий сектор. Same sector.\n\nI just gave that sitrep. Give it {rem_secs} seconds, or ask a specific question."
            append_history(current_room_id, "assistant", reply)
            speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(current_room_id, "Illya", "assistant", reply)
            return

        if directly_addresses_other_persona(clean_text) and not directly_addresses_illya(clean_text):
            time.sleep(ILLYA_CHIME_DELAY)

        show_typing(current_room_id)
        link_intel = process_extracted_links(clean_text)
        if link_intel:
            append_history(current_room_id, "link_memory", link_intel)
            safe_append_bar_event(current_room_id, "Illya", "link_context", link_intel[:3000])

        runtime_input = stored_user_text + ("\n\n" + link_intel if link_intel else "")
        if photo_bytes: runtime_input += "\n\n[IMAGE ORDER]\nExamine the attached image or map and share your tactical assessment.\n"

        reply = call_gemini(current_room_id, runtime_input, photo_bytes, photo_mime_type, incoming_id)
        if not reply:
            reply = "Зв'язок втрачено. Connection lost. The line is dead."
        
        while True:
            cl = re.sub(r"^[\W_]*(?:Captain[\W_]+)?Illya[\W_]*[:\-]?[\W_]*", "", reply, flags=re.IGNORECASE)
            if cl == reply: break
            reply = cl

        append_history(current_room_id, "assistant", reply)
        speak_to_room(current_room_id, f"{OUTPUT_PREFIX}{reply}")
        safe_append_bar_event(current_room_id, "Illya", "assistant", reply)

# ============================================================
# TELEGRAM POLLING LOOP
# ============================================================

def keep_the_bar_open():
    init_db()
    safe_init_bar_shared_db()
    scheduler = start_agency_scheduler()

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
                photo_bytes, photo_mime_type, img_failed = None, "image/jpeg", False

                if msg.get("photo"):
                    photo_bytes, photo_mime_type = download_telegram_file(msg["photo"][-1]["file_id"], "image/jpeg")
                    if not photo_bytes: img_failed = True
                elif msg.get("document") and (msg["document"].get("mime_type") or "").lower().startswith("image/"):
                    photo_bytes, photo_mime_type = download_telegram_file(msg["document"]["file_id"], msg["document"]["mime_type"])
                    if not photo_bytes: img_failed = True

                if text or photo_bytes or img_failed:
                    threading.Thread(
                        target=handle_message,
                        args=(chat_id, user_name, text, bool(msg.get("from", {}).get("is_bot", False)), user_id, photo_bytes, photo_mime_type, img_failed),
                        daemon=True,
                    ).start()

        except Exception as e:
            log.error(f"Polling loop error: {e}")
            time.sleep(2)
        time.sleep(1)

if __name__ == "__main__":
    keep_the_bar_open()
