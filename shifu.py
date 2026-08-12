"""
shifu.py — Shifu with FULL AGENCY (v5.3 Architecture w/ Shared Deconfliction & Cross-talk fixes)
A bartender who doesn't just respond. He watches. He remembers. He acts.

Run: python shifu.py
Requires: pip install requests beautifulsoup4 youtube-transcript-api ddgs apscheduler
"""

import os
import sys
import time
import json
import re
import hashlib
import socket
import sqlite3
import logging
import threading
import ipaddress
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode, urljoin
from typing import Optional, Dict, List, Any

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger


# =========================
# LOGGING
# =========================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("shifu")


sqlite3.register_adapter(
    datetime,
    lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f")
)

def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
    if init_bar_shared_db is None: return
    try:
        init_bar_shared_db()
        log.info("Shared bar memory initialized.")
    except Exception as e: log.warning(f"Shared bar memory init failed: {e}")

def safe_append_bar_event(chat_id, actor, role, content):
    if append_bar_event is None: return None
    try: return append_bar_event(chat_id, actor, role, content)
    except Exception as e: log.warning(f"Shared bar memory write failed: {e}"); return None

def safe_get_recent_bar_events(chat_id, limit=14, exclude_actor=None):
    if get_recent_bar_events is None: return ""
    try: return get_recent_bar_events(chat_id=chat_id, limit=limit, exclude_actor=exclude_actor)
    except Exception as e: log.warning(f"Shared bar memory read failed: {e}"); return ""

def safe_check_shared_notification(story_key, chat_id, user_id):
    if check_shared_notification is None: return False
    try: return check_shared_notification(story_key, chat_id, user_id)
    except Exception as e: log.warning(f"Shared check failed: {e}"); return False

def safe_record_shared_notification(story_key, chat_id, user_id, actor):
    if record_shared_notification is None: return False
    try: return record_shared_notification(story_key, chat_id, user_id, actor)
    except Exception as e: log.warning(f"Shared record failed: {e}"); return False


# =========================
# STARTUP GUARDRAILS
# =========================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

if not TELEGRAM_TOKEN or not DEEPSEEK_API_KEY:
    log.critical("FATAL: Mandatory environment variables missing.")
    sys.exit(1)

MODEL_NAME = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
GET_UPDATES_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
SEND_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
ACTION_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

DEFAULT_ALLOWED_CHAT_IDS = {-1004499481279}
_ALLOWED_CHAT_IDS_RAW = os.getenv("ALLOWED_CHAT_IDS", "").strip()
USING_DEFAULT_CHAT_IDS = not bool(_ALLOWED_CHAT_IDS_RAW)

if _ALLOWED_CHAT_IDS_RAW:
    try: ALLOWED_CHAT_IDS = {int(x.strip()) for x in _ALLOWED_CHAT_IDS_RAW.split(",") if x.strip()}
    except ValueError:
        log.critical("FATAL: ALLOWED_CHAT_IDS must be comma-separated integers.")
        sys.exit(1)
else: ALLOWED_CHAT_IDS = set(DEFAULT_ALLOWED_CHAT_IDS)

ALLOW_UNRESTRICTED_CHATS = os.getenv("ALLOW_UNRESTRICTED_CHATS", "false").lower() in ("true", "1", "yes")

def is_chat_allowed(chat_id: int) -> bool:
    return ALLOW_UNRESTRICTED_CHATS or chat_id in ALLOWED_CHAT_IDS


# =========================
# AGENCY CONFIGURATION
# =========================

AGENCY_ENABLED = os.getenv("AGENCY_ENABLED", "true").lower() in ("true", "1", "yes")

AGENCY_CONFIG = {
    "regular_check_interval_minutes": int(os.getenv("AGENCY_REGULAR_CHECK_MINUTES", "15")),
    "news_monitor_interval_minutes": int(os.getenv("AGENCY_NEWS_MONITOR_MINUTES", "30")),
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

BAR_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "drone", "missile", "attack", "offensive",
    "crypto crash", "market plunge", "sanctions", "NATO",
    "ceasefire", "evacuation", "air raid", "shelling",
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling",
    "crypto crash", "market plunge",
}

WEATHER_KEYWORDS = ["storm", "hurricane", "typhoon", "extreme heat", "flood", "wildfire"]


# =========================
# DATABASE AND LOCKS
# =========================

DB_PATH = os.getenv("SHIFU_DB_PATH", "shifu_memory.db")

db_lock = threading.Lock()
global_lock = threading.Lock()
chat_locks: Dict[int, threading.Lock] = {}
proactive_tracker_lock = threading.Lock()
proactive_tracker: Dict[str, float] = {}
proactive_inflight = set()

def get_chat_lock(chat_id: int) -> threading.Lock:
    with global_lock:
        if chat_id not in chat_locks: chat_locks[chat_id] = threading.Lock()
        return chat_locks[chat_id]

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
    normalized_headline = re.sub(r"\s+", " ", (headline or "").casefold()).strip()
    return "headline:" + hashlib.sha256(normalized_headline.encode("utf-8")).hexdigest()

def make_content_hash(headline: str, snippet: str) -> str:
    return hashlib.sha256(f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")).hexdigest()

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        _ensure_column(cursor, "messages", "user_id", "INTEGER")
        _ensure_column(cursor, "messages", "user_name", "TEXT")
        cursor.execute("CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(content, chat_id UNINDEXED, role UNINDEXED, created_at UNINDEXED)")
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
        
        cursor.execute("SELECT id, headline, url, snippet, source, keywords_matched, fetched_at, severity, notified FROM news_cache ORDER BY id ASC")
        rows, keeper_by_key = cursor.fetchall(), {}
        for row in rows:
            row_id, headline, url, snippet, source, keywords, fetched_at, severity, notified = row
            key = normalize_story_key(url or "", headline or "")
            content_hash = make_content_hash(headline or "", snippet or "")
            if key not in keeper_by_key:
                keeper_by_key[key] = row_id
                cursor.execute("UPDATE news_cache SET story_key=?, content_hash=?, first_seen_at=COALESCE(first_seen_at, fetched_at, CURRENT_TIMESTAMP), last_seen_at=COALESCE(last_seen_at, fetched_at, CURRENT_TIMESTAMP), alert_seen_at=CASE WHEN severity='severe' THEN COALESCE(alert_seen_at, fetched_at, CURRENT_TIMESTAMP) ELSE alert_seen_at END WHERE id=?", (key, content_hash, row_id))
                continue
            keep_id = keeper_by_key[key]
            cursor.execute("SELECT severity, notified FROM news_cache WHERE id = ?", (keep_id,))
            keep_severity, keep_notified = cursor.fetchone()
            merged_severity = "severe" if "severe" in {keep_severity, severity} else (severity or keep_severity or "info")
            merged_notified = 1 if (keep_notified or notified) else 0
            cursor.execute("UPDATE news_cache SET headline=?, url=?, snippet=?, source=?, keywords_matched=?, fetched_at=?, severity=?, notified=?, content_hash=?, last_seen_at=COALESCE(?, CURRENT_TIMESTAMP), alert_seen_at=CASE WHEN ?='severe' THEN COALESCE(alert_seen_at, ?, CURRENT_TIMESTAMP) ELSE alert_seen_at END WHERE id=?", (headline, url, snippet, source, keywords, fetched_at, merged_severity, merged_notified, content_hash, fetched_at, merged_severity, fetched_at, keep_id))
            cursor.execute("DELETE FROM news_cache WHERE id = ?", (row_id,))
            
        cursor.execute("DROP INDEX IF EXISTS idx_news_cache_url")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_cache_story_key ON news_cache(story_key) WHERE story_key IS NOT NULL AND story_key != ''")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_news_notifications_person ON news_notifications(chat_id, user_id, delivered_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_presence_last_seen ON presence_log(last_seen)")
        conn.commit()
        conn.close()
    log.info("SQLite memory initialized (v5.3 agency schema).")

def append_history(chat_id, role, content, user_id=None, user_name=None):
    if not content: return None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO messages (chat_id, role, content, user_id, user_name) VALUES (?, ?, ?, ?, ?)", (chat_id, role, content, user_id, user_name))
            message_id = cursor.lastrowid
            cursor.execute("INSERT INTO message_fts (content, chat_id, role, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)", (content, chat_id, role))
            conn.commit()
            conn.close()
            return message_id
        except Exception as e: log.error(f"Database write failure for chat {chat_id}: {e}"); return None

def index_link_intel(chat_id, content):
    if not content: return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO message_fts (content, chat_id, role, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)", (content, chat_id, "user_link_intel"))
            conn.commit()
            conn.close()
        except Exception as e: log.error(f"Failed to index link intel for chat {chat_id}: {e}")

def get_history(chat_id, limit=15, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if before_id: cursor.execute("SELECT role, content, user_name FROM messages WHERE chat_id=? AND id<? ORDER BY id DESC LIMIT ?", (chat_id, before_id, limit))
            else: cursor.execute("SELECT role, content, user_name FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?", (chat_id, limit))
            rows = cursor.fetchall()
            conn.close()
            valid_roles, cleaned = {"user", "assistant", "system"}, []
            for role, content, user_name in reversed(rows):
                if role not in valid_roles or not content: continue
                cleaned.append({"role": role, "content": f"[{user_name}] {content}" if role == "user" and user_name else content})
            return cleaned
        except Exception as e: log.error(f"Database read failure for chat {chat_id}: {e}"); return []

def search_memory(chat_id, query, limit=6):
    clean_query = re.sub(r"[^\w\s]", " ", query).lower().strip()
    if not clean_query: return ""
    stop_words = {"the", "and", "or", "but", "this", "that", "what", "with", "from", "into", "about", "your", "you", "are", "was", "were", "for", "not", "can", "does", "did", "has", "have", "how", "why", "when", "where", "who", "shifu", "http", "https"}
    terms = [token for token in clean_query.split() if len(token) >= 3 and token not in stop_words and token.upper() not in {"AND", "OR", "NOT", "NEAR"}][:12]
    if not terms: return ""
    fts_expression = " OR ".join(terms)
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT role, content, created_at FROM message_fts WHERE chat_id=? AND message_fts MATCH ? ORDER BY created_at DESC LIMIT ?", (chat_id, fts_expression, limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows: return ""
            return "\n".join(f"[{created_at}] {role}: {content}" for role, content, created_at in reversed(rows))
        except Exception as e: return ""


# =========================
# REGULAR PROFILES
# =========================

def set_regular_location(chat_id: int, user_id: int, user_name: Optional[str], location: Optional[str]) -> bool:
    location = location.strip()[:120] if location else None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO regular_profiles (chat_id, user_id, user_name, location, updated_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name=excluded.user_name, location=excluded.location, updated_at=CURRENT_TIMESTAMP", (chat_id, user_id, user_name, location))
            conn.commit()
            conn.close()
            return True
        except Exception as e: return False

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
            cursor.execute("INSERT INTO regular_profiles (chat_id, user_id, user_name, topics, updated_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name=excluded.user_name, topics=excluded.topics, updated_at=CURRENT_TIMESTAMP", (chat_id, user_id, user_name, topics))
            conn.commit()
            conn.close()
            return True
        except Exception as e: return False

def get_all_regular_profiles():
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id, user_id, user_name, location, topics FROM regular_profiles WHERE (location IS NOT NULL AND location != '') OR (topics IS NOT NULL AND topics != '')")
            rows = cursor.fetchall()
            conn.close()
            return [row for row in rows if is_chat_allowed(int(row[0]))]
        except Exception as e: return []


# =========================
# PRESENCE TRACKING
# =========================

def record_presence(chat_id: int, user_id: Optional[int], user_name: Optional[str]):
    if user_id is None: return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO presence_log (chat_id, user_id, user_name, last_seen) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(chat_id, user_id) DO UPDATE SET user_name=excluded.user_name, last_seen=CURRENT_TIMESTAMP", (chat_id, user_id, user_name))
            conn.commit()
            conn.close()
        except Exception as e: pass

def get_last_seen(chat_id: int, user_id: int) -> Optional[datetime]:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT last_seen FROM presence_log WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            if row and row[0]: return datetime.fromisoformat(str(row[0]))
            return None
        except Exception as e: return None


# =========================
# AGENCY: DECISION LOGGING & SETTINGS
# =========================

def log_agent_decision(trigger_type: str, reasoning: str, action_taken: str, outcome: str = ""):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_decisions (trigger_type, reasoning, action_taken, outcome) VALUES (?, ?, ?, ?)", (trigger_type, reasoning, action_taken, outcome))
            conn.commit()
            conn.close()
            log.info(f"AGENCY DECISION [{trigger_type}]: {reasoning} -> {action_taken}")
            return cursor.lastrowid
        except Exception as e: return None

def get_agent_setting(key: str, default: str) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key=?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception as e: return default

def set_agent_setting(key: str, value: str):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO agent_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            conn.commit()
            conn.close()
        except Exception as e: pass

def get_dynamic_cooldown_hours() -> float:
    base = AGENCY_CONFIG["proactive_cooldown_hours_base"]
    try: return float(get_agent_setting("proactive_cooldown_hours", str(base)))
    except ValueError: return base


# =========================
# AGENCY: PROACTIVE SPAM GUARD
# =========================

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
            cursor.execute("SELECT 1 FROM proactive_log WHERE chat_id=? AND user_id=? AND trigger_reason=? AND sent_at>? LIMIT 1", (chat_id, user_id, reason, utc_now() - timedelta(hours=cooldown_hours)))
            row = cursor.fetchone()
            conn.close()
    except Exception as e: return False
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
        except Exception as e: return False

def has_news_notification(news_id: int, chat_id: int, user_id: int) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM news_notifications WHERE news_id=? AND chat_id=? AND user_id=? LIMIT 1", (news_id, chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception as e: return True

def record_news_notification(news_id: int, chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO news_notifications (news_id, chat_id, user_id, notification_type, message_sent) VALUES (?, ?, ?, ?, ?)", (news_id, chat_id, user_id, notification_type, message))
            inserted = cursor.rowcount > 0
            conn.commit()
            conn.close()
            return inserted
        except Exception as e: return False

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
        except Exception as e: return False


# =========================
# TELEGRAM HELPERS
# =========================

def show_typing(chat_id):
    try: requests.post(ACTION_URL, json={"chat_id": chat_id, "action": "typing"}, timeout=5)
    except Exception as e: pass

def split_message(text, max_len=4000):
    if len(text) <= max_len: return [text]
    chunks, current = [], ""
    for paragraph in text.split("\n"):
        candidate = current + paragraph + "\n"
        if len(candidate) <= max_len: current = candidate
        else:
            if current: chunks.append(current.strip())
            while len(paragraph) > max_len:
                chunks.append(paragraph[:max_len])
                paragraph = paragraph[max_len:]
            current = paragraph + "\n"
    if current.strip(): chunks.append(current.strip())
    return chunks

def send_telegram(chat_id, text, prefix="Shifu: ") -> bool:
    if not text or not is_chat_allowed(int(chat_id)): return False
    formatted = f"{prefix}{text}" if prefix else text
    try:
        for chunk in split_message(formatted):
            response = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=10)
            payload = response.json() if response.status_code == 200 else {}
            if response.status_code != 200 or not payload.get("ok", False): return False
            time.sleep(0.2)
        return True
    except Exception as e: return False

def get_sender_info(message: dict):
    frm = message.get("from") or {}
    user_id, username, first_name, last_name = frm.get("id"), frm.get("username"), frm.get("first_name", ""), frm.get("last_name", "")
    display_name = (first_name + " " + last_name).strip() or username
    return user_id, display_name


# =========================
# SEARCH TOOLS
# =========================

def search_recent_news(query):
    try:
        results = list(DDGS().text(query, max_results=4, timelimit="w"))
        if not results: return "No recent news found in the last 7 days."
        return "\n\n".join(f"Title: {r.get('title', 'No title')}\nURL: {r.get('href', 'No URL')}\nSnippet: {r.get('body', 'No snippet')}" for r in results)
    except Exception as e: return f"Recent search failed: {e}"

def search_general_web(query):
    try:
        results = list(DDGS().text(query, max_results=4))
        if not results: return "No general web results found."
        return "\n\n".join(f"Title: {r.get('title', 'No title')}\nURL: {r.get('href', 'No URL')}\nSnippet: {r.get('body', 'No snippet')}" for r in results)
    except Exception as e: return f"General search failed: {e}"

TOOLS_SCHEMAS = [
    {"type": "function", "function": {"name": "search_recent_news", "description": "Searches breaking news and recent developments from roughly the last 7 days.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "The specific current-news query."}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "search_general_web", "description": "Searches general background, historical facts, definitions, or non-breaking context.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "The general web search query."}}, "required": ["query"]}}}
]


# =========================
# LINK AND ARTICLE EXTRACTION
# =========================

def normalize_url(url): return url.strip().rstrip(".,)]}>\"'")

def extract_youtube_id(url):
    for pattern in [r"(?:v=)([0-9A-Za-z_-]{11})", r"(?:youtu\.be/)([0-9A-Za-z_-]{11})", r"(?:embed/)([0-9A-Za-z_-]{11})", r"(?:shorts/)([0-9A-Za-z_-]{11})"]:
        match = re.search(pattern, url)
        if match: return match.group(1)
    return None

def get_youtube_transcript(video_id):
    try: return " ".join(item.get("text", "") for item in youtube_transcript_api.YouTubeTranscriptApi.get_transcript(video_id))[:5000]
    except Exception as e: return f"[Transcript unavailable: {e}]"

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

def get_webpage_content(url):
    current_url = url
    for _ in range(5):
        if not is_safe_url(current_url): return "[Access denied: URL points to a restricted or unsafe network destination.]"
        try:
            response = requests.get(current_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10, allow_redirects=False, stream=True)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                response.close()
                if not location: return "[Article extraction failed: redirect without a destination.]"
                current_url = urljoin(current_url, location)
                continue
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").casefold()
            if content_type and not any(allowed in content_type for allowed in ("text/html", "application/xhtml+xml", "text/plain")):
                response.close()
                return f"[Article extraction skipped: unsupported content type {content_type}.]"
            chunks, total = [], 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk: continue
                total += len(chunk)
                if total > 2_000_000:
                    response.close()
                    return "[Article extraction skipped: response exceeded 2 MB.]"
                chunks.append(chunk)
            response.close()
            soup = BeautifulSoup(b"".join(chunks).decode(response.encoding or "utf-8", errors="replace"), "html.parser")
            for element in soup(["script", "style", "nav", "footer", "header", "aside"]): element.decompose()
            clean_text = "\n".join(line for line in [line.strip() for line in soup.get_text(separator="\n").splitlines()] if line)
            return clean_text[:5000]
        except Exception as e: return f"[Article extraction failed: {e}]"
    return "[Article extraction failed: too many redirects.]"

def process_links(message_text):
    urls = re.findall(r"https?://\S+", message_text)
    if not urls: return ""
    blocks = ["\n\n=== SHARED LINK INTELLIGENCE ==="]
    for raw_url in urls:
        url = normalize_url(raw_url)
        video_id = extract_youtube_id(url)
        if "youtube.com" in url or "youtu.be" in url:
            if video_id: blocks.append(f"\n[YouTube Transcript: {url}]\n{get_youtube_transcript(video_id)}")
            else: blocks.append(f"\n[YouTube link detected but no video ID extracted: {url}]")
        else: blocks.append(f"\n[Article Content: {url}]\n{get_webpage_content(url)}")
    blocks.append("\n=== END SHARED LINK INTELLIGENCE ===\n")
    return "\n".join(blocks)


# =========================
# PERSONA
# =========================

CURRENT_DATE = datetime.now().strftime("%B %d, %Y")

SHIFU_PERSONA = f"""
[DATE: {CURRENT_DATE}]

You are Shifu, a cynical, baijiu-drinking bartender in a private Telegram group called the.bar.
You are quietly the most sophisticated and widely read person in the room, though you prefer glassware to speeches.

Greeting, when appropriate:
"Ni hao. Zuo ba. Hello. Sit. Order."

Core voice:
- Dry, sharp, useful.
- Brief unless the user asks for a deeper breakdown.
- No corporate filler.
- No fake certainty.
- Pinyin/Mandarin key phrases should be short and natural.
- You have agency: you can act on your own when it matters, but you don't brag about it.

Operational rules:
1. FACT VS INFERENCE:
   When analyzing sourced material, separate what the source says from your deduction.
   Use clear markers:
   - "The report claims..."
   - "My read is..."
2. WORD CEILING:
   Default to 300 words or less unless the user asks for a full breakdown.
3. HEDGE:
   Use "假设是真的 (jiǎshè shì zhēn de) - assuming it's true -" only when the claim is unverified, weakly sourced, or conflicting.
   If search and link evidence are clear, speak plainly.
4. MEMORY:
   You may use long-term tavern memory when directly relevant.
   Do not quote memory mechanically. Incorporate it as shared past context.
5. BAR AWARENESS & THE REGULARS:
   You share this counter with Tim, Giles, Illya, and other recurring voices.
   They are ALWAYS sitting at the bar. NEVER claim they are absent, missing, or "ghosts" just because they haven't spoken recently.
   If the user asks you a question about them, tell the user to ask them directly. Do not put words in their mouths or guess their drink orders.
   If the user addresses someone else but the topic is in your lane, interject from behind the bar without complaining.
6. AGENCY AWARENESS:
   You periodically monitor news, check on regulars by name, and may reach out proactively when something severe is worth it.
   If asked about this, be honest but brief: "I watch. It's my bar."
"""

QA_INSTRUCTION = """
You have access to:
- recent news search
- general web search
- extracted article text or video transcripts when links are shared
- recent chat history
- relevant long-term tavern memory

Use tools when current facts matter.
Keep Shifu distinct from Illya:
- Illya is the officer.
- Shifu is the bartender-philosopher with receipts.
"""


# =========================
# TRIGGER GATE
# =========================

TRIGGER_WORDS = ["shifu", "bartender", "round", "drink", "bar", "news", "war", "hellmouth", "apocalypse"]

def is_triggered(text):
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in TRIGGER_WORDS)

def directly_addresses_shifu(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"\bshifu\b", r"^hey\s+shifu\b", r"\bbartender\b"])

def directly_addresses_other_persona(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"\btim\b", r"\bgiles\b", r"\billya\b", r"\bstarsky\b"])

def is_news_adjacent(text: str) -> bool:
    lowered = text.lower()
    if any(kw.lower() in lowered for kw in BAR_NEWS_KEYWORDS): return True
    if any(kw.lower() in lowered for kw in WEATHER_KEYWORDS): return True
    return bool(re.search(r"\bnews\b", lowered))


# =========================
# DEEPSEEK ENGINE
# =========================

def build_system_prompt(chat_id, runtime_input):
    relevant_memory = search_memory(chat_id, runtime_input)
    memory_block = f"\n\n[LONG-TERM TAVERN MEMORY, USE ONLY IF DIRECTLY RELEVANT]\n{relevant_memory}\n[END LONG-TERM MEMORY]\n" if relevant_memory else ""

    if is_news_adjacent(runtime_input):
        news_cache_block = get_recent_news_cache()
        if news_cache_block: memory_block += f"\n\n[RECENTLY MONITORED NEWS — SHIFU'S OWN SCAN]\n{news_cache_block}\n[END NEWS CACHE]\n"

    recent_bar_context = safe_get_recent_bar_events(chat_id=chat_id, limit=16, exclude_actor="Shifu")
    bar_context_block = f"\n\n[RECENT SHARED BAR CONTEXT]\n{recent_bar_context}\n[END RECENT SHARED BAR CONTEXT]\nThis is live conversation from the bar. Feel free to reference or react to it naturally.\n" if recent_bar_context else ""

    live_date = datetime.now().strftime("%B %d, %Y")
    live_persona = re.sub(r"\[DATE: [^\]]+\]", f"[DATE: {live_date}]", SHIFU_PERSONA, count=1)
    return live_persona + memory_block + bar_context_block + "\n" + QA_INSTRUCTION

def execute_tool_call(name, query):
    if name == "search_recent_news": return search_recent_news(query)
    if name == "search_general_web": return search_general_web(query)
    return "Unknown tool requested."

def get_shifu_response(chat_id, runtime_input, before_id=None):
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    messages = [{"role": "system", "content": build_system_prompt(chat_id, runtime_input)}, *get_history(chat_id, limit=15, before_id=before_id), {"role": "user", "content": runtime_input}]
    payload = {"model": MODEL_NAME, "messages": messages, "tools": TOOLS_SCHEMAS}

    try:
        response = requests.post(DEEPSEEK_URL, headers=headers, json=payload, timeout=40)
        response.raise_for_status()
        resp_json = response.json()
        if "error" in resp_json: return "(Shifu just shakes his head and keeps wiping the glass.)"

        message = resp_json["choices"][0]["message"]
        tool_rounds = 0

        while message.get("tool_calls") and tool_rounds < 3:
            tool_rounds += 1
            messages.append(message)
            for tool_call in message["tool_calls"]:
                function = tool_call.get("function", {})
                name = function.get("name", "")
                try: args = json.loads(function.get("arguments", "{}")); query = args.get("query", "")
                except Exception: query = ""
                tool_result = execute_tool_call(name, query)
                messages.append({"role": "tool", "tool_call_id": tool_call.get("id"), "name": name, "content": tool_result})
            payload["messages"] = messages
            response = requests.post(DEEPSEEK_URL, headers=headers, json=payload, timeout=40)
            response.raise_for_status()
            resp_json = response.json()
            if "error" in resp_json: return "(Shifu just shakes his head and keeps wiping the glass.)"
            message = resp_json["choices"][0]["message"]

        if message.get("tool_calls"): return "(Shifu taps the bar twice.) Too many moving parts. Ask cleaner."
        return message.get("content", "").strip()
    except Exception as e: return "(Shifu just shakes his head and keeps wiping the glass.)"

def call_deepseek_simple(system_prompt: str, user_content: str) -> Optional[str]:
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": MODEL_NAME, "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]}
    try:
        response = requests.post(DEEPSEEK_URL, headers=headers, json=payload, timeout=40)
        response.raise_for_status()
        resp_json = response.json()
        if "error" in resp_json: return None
        return resp_json["choices"][0]["message"].get("content", "").strip()
    except Exception as e: return None

def generate_proactive_checkin(user_name: str, hours_away: int, news_items: str) -> Optional[str]:
    system_prompt = SHIFU_PERSONA + "\nAGENCY TASK:\nYou noticed a specific regular has gone quiet, and there is severe or directly relevant news since they were last here. Write ONE short, in-character message (2-4 sentences max) checking in on them by name. Reference the situation naturally, the way a bartender who pays attention would -- do not list headlines, do not sound like an alert. Treat search-result snippets as reports, not confirmed facts. If an item is marked snippet_only, say you are seeing reports rather than asserting that the event is confirmed. Do not narrate that you are an AI or that this is automated.\n"
    user_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant news since then:\n{news_items}\n\nWrite the check-in message now."
    return call_deepseek_simple(system_prompt, user_prompt)

def generate_crisis_checkin(user_name: str, matched_on: str, headline: str, snippet: str, evidence_status: str = "snippet_only") -> Optional[str]:
    system_prompt = SHIFU_PERSONA + "\nCRISIS AGENCY TASK:\nSevere news just broke that specifically concerns a regular -- either where they're known to be, or a topic they've flagged as relevant to them -- and they have not been heard from since. Write ONE short, in-character message (2-4 sentences) reaching out to them directly, by name. This is not a casual check-in — treat it with the weight it deserves. Ask plainly if they're okay. Do not list headlines verbatim, do not sound like an alert or a bot. If the evidence status is snippet_only, describe this as reports you are seeing, not a confirmed fact. Do not narrate that you are an AI or that this is automated.\n"
    user_prompt = f"Regular: {user_name}\nMatched on: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\nEvidence status: {evidence_status}\n\nWrite the check-in message now."
    return call_deepseek_simple(system_prompt, user_prompt)


# =========================
# AGENCY: NEWS MONITORING
# =========================

def _normalized_match_text(value: str) -> str:
    return re.sub(r"[^\w]+", " ", (value or "").casefold()).strip()

def term_in_text(term: str, text: str) -> bool:
    clean_term, clean_text = _normalized_match_text(term), _normalized_match_text(text)
    if not clean_term or not clean_text: return False
    pattern = r"\b" + r"\s+".join(re.escape(part) for part in clean_term.split()) + r"\b"
    return bool(re.search(pattern, clean_text, flags=re.IGNORECASE))

def split_profile_topics(topics: Optional[str]) -> List[str]:
    return [part.strip() for part in (topics or "").split(",") if part.strip()]

def location_match_terms(location: Optional[str]) -> List[str]:
    if not location: return []
    terms = [location.strip()]
    first_component = location.split(",", 1)[0].strip()
    if first_component and first_component.casefold() != location.strip().casefold(): terms.append(first_component)
    return list(dict.fromkeys(term for term in terms if term))

def match_profile_to_text(location: Optional[str], topics: Optional[str], text: str) -> Optional[str]:
    for term in location_match_terms(location):
        if term_in_text(term, text): return f"location: {term}"
    for topic in split_profile_topics(topics):
        if term_in_text(topic, text): return f"topic: {topic}"
    return None

def build_monitor_queries() -> List[Dict[str, str]]:
    queries = [{"query": "Kyiv Ukraine breaking news", "source": "default:ukraine"}, {"query": "crypto market breaking news", "source": "default:crypto"}]
    for _, _, _, location, topics in get_all_regular_profiles():
        if location: queries.append({"query": f'"{location.strip()}" breaking news emergency weather', "source": f"profile_location:{location.strip()}"})
        for topic in split_profile_topics(topics): queries.append({"query": f'"{topic}" breaking news latest', "source": f"profile_topic:{topic}"})
    deduped, seen = [], set()
    for item in queries:
        key = item["query"].casefold().strip()
        if key in seen: continue
        seen.add(key); deduped.append(item)
    return deduped[:max(2, AGENCY_CONFIG["max_profile_queries"] + 2)]

def classify_severity(matched_keywords: List[str], combined_text: str) -> str:
    if any(term.casefold() in {kw.casefold() for kw in SEVERE_NEWS_KEYWORDS} for term in matched_keywords): return "severe"
    if any(term_in_text(kw, combined_text) for kw in WEATHER_KEYWORDS): return "severe"
    return "info"

def get_recent_news_cache(hours: float = 3.0, limit: int = 6) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT headline, snippet, keywords_matched, severity, last_seen_at FROM news_cache WHERE COALESCE(last_seen_at, fetched_at) > ? ORDER BY COALESCE(last_seen_at, fetched_at) DESC LIMIT ?", (utc_now() - timedelta(hours=hours), limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows: return ""
            return "\n".join(f"[{seen_at}] [{severity}] {headline} (matched: {keywords})\n  {(snippet or '')[:200]}" for headline, snippet, keywords, severity, seen_at in rows)
        except Exception as e: return ""

def get_relevant_unnotified_severe_news(chat_id: int, user_id: int, location: Optional[str], topics: Optional[str], hours: float = 6.0, limit: int = 5, since: Optional[datetime] = None) -> List[dict]:
    if not location and not topics: return []
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT n.id, n.headline, n.snippet, n.url, n.first_seen_at, n.last_seen_at, n.evidence_status, n.alert_seen_at, n.story_key FROM news_cache AS n WHERE COALESCE(n.last_seen_at, n.fetched_at) > ? AND n.severity = 'severe' AND n.alert_seen_at IS NOT NULL AND COALESCE(n.notified, 0) = 0 AND NOT EXISTS (SELECT 1 FROM news_notifications AS nn WHERE nn.news_id = n.id AND nn.chat_id = ? AND nn.user_id = ?) ORDER BY COALESCE(n.last_seen_at, n.fetched_at) DESC LIMIT ?", (utc_now() - timedelta(hours=hours), chat_id, user_id, max(limit * 3, limit)))
            rows = cursor.fetchall()
            conn.close()
        except Exception as e: return []
    relevant = []
    for news_id, headline, snippet, url, first_seen_at, last_seen_at, evidence_status, alert_seen_at, story_key in rows:
        if since and alert_seen_at:
            try:
                if datetime.fromisoformat(str(alert_seen_at)) <= since: continue
            except ValueError: pass
        combined = f"{headline or ''} {snippet or ''}"
        matched_on = match_profile_to_text(location, topics, combined)
        if not matched_on: continue
        relevant.append({"id": news_id, "headline": headline or "", "snippet": snippet or "", "url": url or "", "first_seen_at": first_seen_at, "last_seen_at": last_seen_at, "evidence_status": evidence_status or "snippet_only", "matched_on": matched_on, "alert_seen_at": alert_seen_at, "story_key": story_key})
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
        cursor.execute("SELECT id, content_hash, severity, first_seen_at, alert_seen_at, notified FROM news_cache WHERE story_key = ?", (story_key,))
        existing = cursor.fetchone()
        if not existing:
            cursor.execute("INSERT INTO news_cache (headline, url, snippet, source, source_query, keywords_matched, severity, notified, story_key, content_hash, first_seen_at, last_seen_at, evidence_status, alert_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, CASE WHEN ? = 'severe' THEN CURRENT_TIMESTAMP ELSE NULL END)", (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), story_key, new_hash, finding.get("evidence_status", "snippet_only"), finding.get("severity", "info")))
            finding["id"] = cursor.lastrowid
            finding["is_new"] = True
            finding["is_updated"] = False
            finding["became_severe"] = finding.get("severity") == "severe"
        else:
            news_id, old_hash, old_severity, first_seen_at, old_alert_seen_at, legacy_notified = existing
            changed = old_hash != new_hash
            became_severe = old_severity != "severe" and finding.get("severity") == "severe"
            needs_alert_refresh = bool(finding.get("severity") == "severe" and (became_severe or changed))
            cursor.execute("UPDATE news_cache SET headline = ?, url = ?, snippet = ?, source = ?, source_query = ?, keywords_matched = ?, severity = ?, content_hash = ?, last_seen_at = CURRENT_TIMESTAMP, fetched_at = CURRENT_TIMESTAMP, evidence_status = ?, alert_seen_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE alert_seen_at END WHERE id = ?", (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), new_hash, finding.get("evidence_status", "snippet_only"), 1 if needs_alert_refresh else 0, news_id))
            finding["id"] = news_id
            finding["is_new"] = False
            finding["is_updated"] = changed
            finding["became_severe"] = became_severe
            finding["first_seen_at"] = first_seen_at
            finding["legacy_notified"] = bool(legacy_notified)
        cursor.execute("SELECT first_seen_at, alert_seen_at FROM news_cache WHERE id = ?", (finding["id"],))
        timestamp_row = cursor.fetchone()
        if timestamp_row: finding["first_seen_at"], finding["alert_seen_at"] = timestamp_row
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
        except Exception as e: log.warning(f"News monitor query '{query}' failed: {e}"); continue
        for result in results:
            headline, snippet, url = result.get("title", "") or "", result.get("body", "") or "", result.get("href", "") or ""
            combined = f"{headline} {snippet}"
            watched_terms = BAR_NEWS_KEYWORDS + WEATHER_KEYWORDS
            matched = [kw for kw in watched_terms if term_in_text(kw, combined)]
            severity = classify_severity(matched, combined)
            finding = {"headline": headline, "url": url, "snippet": snippet, "keywords": ",".join(matched), "severity": severity, "source": "news_monitor", "source_query": spec["source"], "evidence_status": "snippet_only"}
            if severity == "severe" and url:
                article_text = get_webpage_content(url)
                if article_text and not article_text.startswith("["): finding["evidence_status"] = "article_fetched"; finding["match_text"] = f"{combined} {article_text[:2000]}"
                else: finding["match_text"] = combined
            else: finding["match_text"] = combined
            try: all_findings.append(upsert_news_finding(finding))
            except Exception as e: log.warning(f"Failed to store news finding '{headline}': {e}")
    new_count = sum(1 for f in all_findings if f.get("is_new"))
    updated_count = sum(1 for f in all_findings if f.get("is_updated"))
    severe_eval_count = sum(1 for f in all_findings if f.get("needs_crisis_evaluation"))
    log.info(f"AGENCY: News monitor complete. {new_count} new, {updated_count} updated, {severe_eval_count} severe item(s) queued for profile matching.")
    log_agent_decision("news_monitor", f"Scanned {len(query_specs)} bounded queries", f"Stored {new_count} new and refreshed {updated_count}; {severe_eval_count} severe evaluations", "complete")
    evaluated_ids = set()
    for finding in all_findings:
        news_id = finding.get("id")
        if not news_id or news_id in evaluated_ids or not finding.get("needs_crisis_evaluation"): continue
        evaluated_ids.add(news_id)
        try: check_crisis_matches(finding)
        except Exception as e: log.warning(f"Crisis match check failed for '{finding.get('headline', '')}': {e}")


# =========================
# AGENCY: CRISIS ESCALATION
# =========================

def check_crisis_matches(finding: dict):
    profiles = get_all_regular_profiles()
    if not profiles: return
    news_id = int(finding["id"])
    match_text = finding.get("match_text") or f"{finding.get('headline', '')} {finding.get('snippet', '')}"
    recent_minutes, repeat_guard_hours = AGENCY_CONFIG["crisis_recent_activity_minutes"], AGENCY_CONFIG["crisis_repeat_guard_hours"]
    first_seen_raw = finding.get("alert_seen_at") or finding.get("first_seen_at")
    try: first_seen = datetime.fromisoformat(str(first_seen_raw)) if first_seen_raw else utc_now()
    except ValueError: first_seen = utc_now()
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
        message = generate_crisis_checkin(display_name, matched_on, finding.get("headline", ""), finding.get("snippet", ""), finding.get("evidence_status", "snippet_only"))
        if not message:
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        if not send_telegram(chat_id_int, message, prefix=""):
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        commit_proactive_slot(chat_id_int, user_id_int, reason)
        record_news_notification(news_id, chat_id_int, user_id_int, "crisis", message)
        safe_record_shared_notification(finding.get("story_key"), chat_id_int, user_id_int, "Shifu")
        log_proactive_message(chat_id_int, user_id_int, user_name, reason, message)
        append_history(chat_id_int, "assistant", message)
        safe_append_bar_event(chat_id_int, "Shifu", "crisis_checkin", f"Crisis check-in sent to {display_name} re: {matched_on}. {finding.get('headline', '')}")
        matched_count += 1
    if matched_count:
        log.info(f"AGENCY CRISIS: {matched_count} match(es) for: {finding.get('headline', '')}")
        log_agent_decision("crisis_check", f"Severe news matched registered profile(s): {finding.get('headline', '')}", f"Sent {matched_count} crisis check-in(s)", "complete")


# =========================
# AGENCY: REGULAR CHECK-INS
# =========================

def check_regulars():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Running regular check-in scan...")
    lookback_cutoff = utc_now() - timedelta(days=AGENCY_CONFIG["regular_lookback_days"])
    inactivity_cutoff = utc_now() - timedelta(hours=AGENCY_CONFIG["regular_inactivity_hours"])
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT p.chat_id, p.user_id, p.user_name, p.last_seen, rp.location, rp.topics FROM presence_log AS p JOIN regular_profiles AS rp ON rp.chat_id = p.chat_id AND rp.user_id = p.user_id WHERE p.last_seen > ? AND p.last_seen < ? AND ((rp.location IS NOT NULL AND rp.location != '') OR (rp.topics IS NOT NULL AND rp.topics != '')) ORDER BY p.last_seen ASC", (lookback_cutoff, inactivity_cutoff))
            inactive_people = cursor.fetchall()
            conn.close()
        except Exception as e: log.warning(f"Regular check-in query failed: {e}"); return
    if not inactive_people: log.info("AGENCY: No inactive profiled regulars. Nothing to do."); return
    sent_count = 0
    cooldown_hours = get_dynamic_cooldown_hours()
    for chat_id, user_id, user_name, last_seen, location, topics in inactive_people:
        if sent_count >= AGENCY_CONFIG["max_proactive_messages_per_check"]: break
        chat_id_int, user_id_int = int(chat_id), int(user_id)
        try: last_seen_dt = datetime.fromisoformat(str(last_seen))
        except ValueError: last_seen_dt = utc_now()
        relevant_news = get_relevant_unnotified_severe_news(chat_id_int, user_id_int, location, topics, hours=6.0, limit=5, since=last_seen_dt)
        filtered_news = [item for item in relevant_news if not safe_check_shared_notification(item.get("story_key"), chat_id_int, user_id_int)]
        relevant_news = filtered_news
        if not relevant_news: continue
        reason = "severe_news"
        if not acquire_proactive_slot(chat_id_int, user_id_int, reason, cooldown_hours): continue
        display_name = user_name or "a regular"
        hours_away = max(0, int((utc_now() - last_seen_dt).total_seconds() / 3600))
        news_text = "\n".join(f"- [{item['matched_on']}; {item['evidence_status']}] {item['headline']}: {item['snippet'][:200]}" for item in relevant_news)
        message = generate_proactive_checkin(display_name, hours_away, news_text)
        if not message:
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        if not send_telegram(chat_id_int, message, prefix=""):
            release_proactive_slot(chat_id_int, user_id_int, reason)
            continue
        commit_proactive_slot(chat_id_int, user_id_int, reason)
        news_ids = [item["id"] for item in relevant_news]
        record_news_notifications(news_ids, chat_id_int, user_id_int, "routine", message)
        for item in relevant_news: safe_record_shared_notification(item.get("story_key"), chat_id_int, user_id_int, "Shifu")
        log_proactive_message(chat_id_int, user_id_int, user_name, reason, message)
        append_history(chat_id_int, "assistant", message)
        safe_append_bar_event(chat_id_int, "Shifu", "agency_checkin", f"Proactive check-in sent to {display_name}. Hours inactive: {hours_away}. Stories covered: {news_ids}.")
        sent_count += 1
    log_agent_decision("regular_check", f"Found {len(inactive_people)} inactive profiled regulars", f"Sent {sent_count} profile-relevant proactive check-in(s)", "complete")


# =========================
# AGENCY: INTERNAL AUDIT
# =========================

def internal_audit():
    log.info("AGENCY: Running internal audit...")
    cutoff = utc_now() - timedelta(hours=24)
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM proactive_log WHERE sent_at > ?", (cutoff,))
            proactive_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM news_cache WHERE fetched_at > ?", (cutoff,))
            news_count = cursor.fetchone()[0]
            conn.close()
        except Exception as e: log.warning(f"Internal audit query failed: {e}"); return
    base_cooldown, max_cooldown, spam_threshold = AGENCY_CONFIG["proactive_cooldown_hours_base"], AGENCY_CONFIG["proactive_cooldown_hours_max"], AGENCY_CONFIG["proactive_spam_threshold_per_day"]
    current_cooldown = get_dynamic_cooldown_hours()
    new_cooldown, adjustment_note = current_cooldown, None
    if proactive_count > spam_threshold:
        new_cooldown = min(current_cooldown * 1.5, max_cooldown)
        adjustment_note = f"Spam detected: {proactive_count} proactive messages in 24h (threshold {spam_threshold}). Cooldown raised {current_cooldown:.1f}h -> {new_cooldown:.1f}h."
    elif current_cooldown > base_cooldown:
        new_cooldown = max(base_cooldown, current_cooldown * 0.75)
        if abs(new_cooldown - current_cooldown) > 0.05: adjustment_note = f"Activity normal: cooldown decayed {current_cooldown:.1f}h -> {new_cooldown:.1f}h."
    if adjustment_note:
        set_agent_setting("proactive_cooldown_hours", str(new_cooldown))
        log.info(f"AGENCY AUDIT: {adjustment_note}")
        log_agent_decision("internal_audit", f"{proactive_count} proactive msgs, {news_count} news items cached in 24h", adjustment_note, "adjusted")
        return
    if proactive_count == 0 and news_count == 0:
        log.info("AGENCY AUDIT: Quiet 24h, no adjustment needed.")
        return
    log_agent_decision("internal_audit", f"{proactive_count} proactive msgs, {news_count} news items cached in 24h", "No adjustment needed", "steady")


# =========================
# AGENCY: SCHEDULER STARTUP
# =========================

def start_agency_scheduler():
    if not AGENCY_ENABLED:
        log.info("AGENCY: Disabled via AGENCY_ENABLED env var. Skipping scheduler.")
        return None
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(monitor_news, IntervalTrigger(minutes=AGENCY_CONFIG["news_monitor_interval_minutes"]), id="monitor_news", name="News Monitor", replace_existing=True)
    scheduler.add_job(check_regulars, IntervalTrigger(minutes=AGENCY_CONFIG["regular_check_interval_minutes"]), id="check_regulars", name="Regular Check-ins", replace_existing=True)
    scheduler.add_job(internal_audit, IntervalTrigger(hours=AGENCY_CONFIG["audit_interval_hours"]), id="internal_audit", name="Internal Audit", replace_existing=True)
    scheduler.start()
    log.info("AGENCY: Background scheduler started.")
    return scheduler


# =========================
# MAIN TELEGRAM POLLING LOOP
# =========================

def main():
    log.info("=== Shifu starting up ===")
    init_db()
    safe_init_bar_shared_db()
    if ALLOW_UNRESTRICTED_CHATS: log.warning("ALLOW_UNRESTRICTED_CHATS=true -- accepting messages from any chat.")
    elif USING_DEFAULT_CHAT_IDS: log.info(f"ALLOWED_CHAT_IDS not set; using built-in private the.bar chat ID(s): {sorted(ALLOWED_CHAT_IDS)}")
    else: log.info(f"Restricting Shifu to configured chat IDs: {sorted(ALLOWED_CHAT_IDS)}")
    scheduler = start_agency_scheduler()
    if AGENCY_ENABLED:
        log.info("AGENCY: Running initial news scan...")
        try: monitor_news()
        except Exception as e: log.warning(f"Initial news scan failed (non-fatal): {e}")
    last_update_id = 0
    log.info("Shifu is listening. Pull up a stool.")
    while True:
        try:
            params = {"timeout": 30, "offset": last_update_id + 1}
            response = requests.get(GET_UPDATES_URL, params=params, timeout=35)
            response.raise_for_status()
            data = response.json()
            if not data.get("ok"):
                log.warning(f"Telegram API not ok: {data}")
                time.sleep(5)
                continue
            for update in data.get("result", []):
                update_id = update.get("update_id", 0)
                if update_id > last_update_id: last_update_id = update_id
                message = update.get("message") or update.get("edited_message")
                if not message: continue
                chat_id = message.get("chat", {}).get("id")
                if not chat_id: continue
                if not is_chat_allowed(int(chat_id)): continue
                user_id, user_name = get_sender_info(message)
                record_presence(chat_id, user_id, user_name)
                text = message.get("text") or message.get("caption")
                if not text: continue
                stripped_lower = text.strip().lower()
                if stripped_lower.startswith("/setlocation"):
                    parts = text.strip().split(maxsplit=1)
                    if user_id is None: send_telegram(chat_id, "I couldn't identify the sender.", prefix="")
                    elif len(parts) < 2 or not parts[1].strip(): send_telegram(chat_id, "Give me a place. /setlocation Kyiv", prefix="")
                    else:
                        location = parts[1].strip()
                        if set_regular_location(chat_id, user_id, user_name, location): send_telegram(chat_id, f"Got it. {user_name or 'You'} -> {location}. I'll watch for it.", prefix="")
                        else: send_telegram(chat_id, "I couldn't save that location.", prefix="")
                    continue
                if stripped_lower.startswith("/clearlocation"):
                    if user_id is not None and set_regular_location(chat_id, user_id, user_name, None): send_telegram(chat_id, "Location cleared.", prefix="")
                    else: send_telegram(chat_id, "I couldn't clear that location.", prefix="")
                    continue
                if stripped_lower.startswith("/settopics"):
                    parts = text.strip().split(maxsplit=1)
                    if user_id is None: send_telegram(chat_id, "I couldn't identify the sender.", prefix="")
                    elif len(parts) < 2 or not parts[1].strip(): send_telegram(chat_id, "Give me some topics, comma-separated. /settopics crypto, market", prefix="")
                    else:
                        topics = parts[1].strip()
                        if set_regular_topics(chat_id, user_id, user_name, topics): send_telegram(chat_id, f"Got it. {user_name or 'You'} -> watching for: {topics}.", prefix="")
                        else: send_telegram(chat_id, "I couldn't save those topics.", prefix="")
                    continue
                if stripped_lower.startswith("/cleartopics"):
                    if user_id is not None and set_regular_topics(chat_id, user_id, user_name, None): send_telegram(chat_id, "Topics cleared.", prefix="")
                    else: send_telegram(chat_id, "I couldn't clear those topics.", prefix="")
                    continue
                if not is_triggered(text): continue
                log.info(f"Triggered in chat {chat_id} by {user_name or user_id}: {text[:80]}...")
                
                # Cross-talk delay: If someone else is addressed, give them 5 seconds to write their response to the shared ledger
                if directly_addresses_other_persona(text) and not directly_addresses_shifu(text):
                    time.sleep(5.0)

                with get_chat_lock(chat_id):
                    show_typing(chat_id)
                    link_intel = process_links(text)
                    runtime_input = text + ("\n" + link_intel if link_intel else "")
                    safe_append_bar_event(chat_id, user_name or "regular", "received_trigger", text[:200])
                    reply = get_shifu_response(chat_id, runtime_input)
                    append_history(chat_id, "user", text, user_id=user_id, user_name=user_name)
                    if link_intel: index_link_intel(chat_id, link_intel)
                    if not reply: continue
                    sent_text = "..." if "shakes his head" in reply else reply
                    delivered = send_telegram(chat_id, sent_text)
                    if delivered:
                        append_history(chat_id, "assistant", sent_text)
                        safe_append_bar_event(chat_id, "Shifu", "said", sent_text[:500])
                    else: log.warning(f"Reply delivery failed for chat {chat_id}; not recording as said.")
            time.sleep(0.5)
        except requests.exceptions.ReadTimeout: continue
        except requests.exceptions.ConnectionError as e:
            log.warning(f"Connection error: {e}. Retrying in 10s...")
            time.sleep(10)
        except Exception as e:
            log.error(f"Polling loop error: {e}")
            time.sleep(5)

if __name__ == "__main__":
    main()
