import os
import sys
import base64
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
from urllib.parse import urlparse, urljoin, urlunparse, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
import anthropic
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger


# Giles maximum-capability media upgrade: 2026-07-12
# - Claude Sonnet 5 default with effort-aware compatibility
# - direct Telegram image vision
# - hardened article extraction and bounded link intake
# - current and legacy YouTube transcript support plus metadata fallback
#
# Giles network-hardening pass: 2026-07-23
# - manual per-hop SSRF validation across redirects in get_webpage_content
#   (closes a gap where an initially-safe URL could 302 into a private/
#   link-local/metadata destination without being re-checked)
# - streamed download with a hard byte cap instead of buffering the full
#   response body before truncation
# - one short-backoff retry on transient DDGS search failures
#
# Giles DNS Rebinding Patch: Thread-Safe IP Pinning
# - validates the hostname against private IP ranges and pins the exact 
#   resolved safe IP to prevent TOCTOU DNS rebinding during the requests.get call
#
# Giles Agency Upgrade: 2026-08-05
# - background scheduler (news monitor, regular check-ins, internal audit)
#   ported from the illya.py / shifu.py agency architecture
# - regular_profiles + presence_log so Giles notices when a regular goes quiet
# - self-tuning proactive cooldown with spam guard
# - shared cross-persona deconfliction so Giles doesn't repeat a check-in
#   Illya or Shifu already delivered in the room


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
        check_shared_notification, record_shared_notification
    )
except Exception as e:
    init_bar_shared_db = None
    append_bar_event = None
    get_recent_bar_events = None
    check_shared_notification = None
    record_shared_notification = None
    print(f"WARNING: Could not import shared bar memory: {e}")


# ============================================================
# ENVIRONMENT CONFIG
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

if not TELEGRAM_TOKEN or not ANTHROPIC_API_KEY:
    log.critical("FATAL STARTUP FAILURE: TELEGRAM_TOKEN or ANTHROPIC_API_KEY missing.")
    log.critical('Run: export TELEGRAM_TOKEN="..."')
    log.critical('Run: export ANTHROPIC_API_KEY="..."')
    sys.exit(1)

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5")
FALLBACK_MODEL = os.getenv(
    "GILES_FALLBACK_MODEL",
    "claude-haiku-4-5-20251001",
).strip()
DB_PATH = os.getenv("GILES_DB_PATH", "giles_memory.db")
OUTPUT_PREFIX = os.getenv("GILES_OUTPUT_PREFIX", "Giles: ")

MAX_RECENT_TURNS = int(os.getenv("GILES_MAX_RECENT_TURNS", "14"))
MAX_MEMORY_RESULTS = int(os.getenv("GILES_MAX_MEMORY_RESULTS", "6"))
# Sonnet 5 adaptive thinking shares this hard output ceiling with visible text.
MAX_REPLY_TOKENS = int(os.getenv("GILES_MAX_REPLY_TOKENS", "4096"))
MAX_TOOL_ROUNDS = int(os.getenv("GILES_MAX_TOOL_ROUNDS", "3"))
MAX_LINK_CHARS = int(os.getenv("GILES_MAX_LINK_CHARS", "6000"))
MAX_LINK_INTEL_CHARS = int(os.getenv("GILES_MAX_LINK_INTEL_CHARS", "12000"))
MAX_URLS_PER_MESSAGE = int(os.getenv("GILES_MAX_URLS_PER_MESSAGE", "5"))
MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE = int(
    os.getenv("GILES_MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE", "1")
)
MAX_RUNTIME_INPUT_CHARS = int(os.getenv("GILES_MAX_RUNTIME_INPUT_CHARS", "24000"))
# Keep raw bytes below Anthropic's 10 MB base64 image ceiling.
MAX_IMAGE_BYTES = int(os.getenv("GILES_MAX_IMAGE_BYTES", "7000000"))
GILES_CHIME_DELAY = float(os.getenv("GILES_CHIME_DELAY", "4.0"))

# Hard cap on webpage bytes actually pulled off the wire, checked while
# streaming rather than after the fact.
MAX_WEBPAGE_BYTES = int(os.getenv("GILES_MAX_WEBPAGE_BYTES", "3000000"))
# Every redirect hop is re-validated against is_safe_url(); this bounds
# how many hops we'll follow before giving up.
MAX_REDIRECT_HOPS = int(os.getenv("GILES_MAX_REDIRECT_HOPS", "4"))

GILES_RESPOND_TO_ALL_LINKS = (
    os.getenv("GILES_RESPOND_TO_ALL_LINKS", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
YOUTUBE_LANGUAGES = [
    language.strip()
    for language in os.getenv("GILES_YOUTUBE_LANGUAGES", "en,uk,ru").split(",")
    if language.strip()
]

GILES_EFFORT = os.getenv("GILES_EFFORT", "high").strip().lower()
if GILES_EFFORT not in {"low", "medium", "high", "xhigh", "max"}:
    log.warning("Invalid GILES_EFFORT=%r; using high.", GILES_EFFORT)
    GILES_EFFORT = "high"

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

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

# Same room-wide crisis signal set Illya and Shifu watch (so all three agree
# on what counts as "severe" and don't fragment the deconfliction guard),
# plus a Giles-flavored layer for the historical/authoritarian material his
# persona already tracks via INTELLECTUAL_TRIGGERS below.
GILES_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling", "ceasefire", "sanctions", "NATO",
    "coup", "martial law", "crackdown", "authoritarian", "censorship",
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive",
    "evacuation", "air raid", "shelling",
    "coup", "martial law", "crackdown",
}

GET_UPDATES_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
SEND_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
ACTION_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
FILE_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile"
DOWNLOAD_URL = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/"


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
PERSONA_PREFIXES = ("shifu:", "tim:", "illya:", "giles:")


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
    with global_lock:
        return chat_locks.setdefault(chat_id, threading.Lock())


def _ensure_column(cursor, table, column, coltype):
    cursor.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def normalize_story_key(url, headline):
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


def make_content_hash(headline, snippet):
    material = f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")
    return hashlib.sha256(material).hexdigest()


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


def safe_get_recent_bar_events(chat_id, limit=12, exclude_actor=None):
    if get_recent_bar_events is None:
        return ""

    try:
        return get_recent_bar_events(
            chat_id=chat_id,
            limit=limit,
            exclude_actor=exclude_actor
        )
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


def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def utc_now():
    """Return current UTC as a naive datetime compatible with SQLite CURRENT_TIMESTAMP."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Python 3.12 deprecated sqlite3's implicit datetime adapter.
sqlite3.register_adapter(
    datetime,
    lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f")
)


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

    log.info("Giles SQLite memory initialized (with Agency + Deconfliction).")


def append_history(chat_id, role, content):
    if not content:
        return None

    stamp = local_timestamp()

    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()

            cursor.execute("""
                INSERT INTO messages (chat_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
            """, (chat_id, role, content, stamp))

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


def get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()

            if before_id:
                cursor.execute("""
                    SELECT role, content
                    FROM messages
                    WHERE chat_id = ?
                    AND id < ?
                    AND role IN ('user', 'assistant')
                    ORDER BY id DESC
                    LIMIT ?
                """, (chat_id, before_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content
                    FROM messages
                    WHERE chat_id = ?
                    AND role IN ('user', 'assistant')
                    ORDER BY id DESC
                    LIMIT ?
                """, (chat_id, limit))

            rows = cursor.fetchall()
            conn.close()

            return [
                {"role": role, "content": content}
                for role, content in reversed(rows)
            ]

        except Exception as e:
            log.error(f"Database read failure for chat {chat_id}: {e}")
            return []


def build_fts_query(text):
    clean = re.sub(r"[^\w\s]", " ", text.lower())
    tokens = clean.split()

    stop_words = {
        "the", "and", "for", "but", "with", "this", "that", "what", "when",
        "where", "why", "how", "who", "are", "was", "were", "did", "does",
        "has", "have", "had", "you", "your", "giles", "http", "https",
        "com", "www", "from", "into", "about", "would", "could", "should",
        "history", "archive", "archives", "scholar", "intellectual"
    }

    useful = []

    for token in tokens:
        if len(token) < 3:
            continue
        if token in stop_words:
            continue
        if token.upper() in {"AND", "OR", "NOT", "NEAR"}:
            continue
        useful.append(token)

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
                    WHERE chat_id = ?
                    AND message_fts MATCH ?
                    AND message_id != ?
                    ORDER BY bm25(message_fts)
                    LIMIT ?
                """, (chat_id, fts_query, exclude_message_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content, created_at
                    FROM message_fts
                    WHERE chat_id = ?
                    AND message_fts MATCH ?
                    ORDER BY bm25(message_fts)
                    LIMIT ?
                """, (chat_id, fts_query, limit))

            rows = cursor.fetchall()
            conn.close()

            if not rows:
                return ""

            return "\n".join(
                f"[{created_at}] {role}: {content[:1200]}"
                for role, content, created_at in rows
            )

        except Exception as e:
            log.warning(f"Long-term memory search failed for chat {chat_id}: {e}")
            return ""


# =========================
# REGULAR PROFILES
# =========================

def set_regular_location(chat_id, user_id, user_name, location):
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


def set_regular_topics(chat_id, user_id, user_name, topics):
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
            return rows
        except Exception as e:
            log.warning(f"Failed to read regular profiles: {e}")
            return []


# =========================
# PRESENCE TRACKING
# =========================

def record_presence(chat_id, user_id, user_name):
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


def get_last_seen(chat_id, user_id):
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

def log_agent_decision(trigger_type, reasoning, action_taken, outcome=""):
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


def get_agent_setting(key, default):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key = ?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception:
            return default


def set_agent_setting(key, value):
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
        except Exception:
            pass


def get_dynamic_cooldown_hours():
    base = AGENCY_CONFIG["proactive_cooldown_hours_base"]
    raw = get_agent_setting("proactive_cooldown_hours", str(base))
    try:
        return float(raw)
    except ValueError:
        return base


# =========================
# AGENCY: PROACTIVE SPAM GUARD
# =========================

def _proactive_key(chat_id, user_id, reason):
    return f"{chat_id}:{user_id}:{reason}"


def acquire_proactive_slot(chat_id, user_id, reason, cooldown_hours=None):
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


def release_proactive_slot(chat_id, user_id, reason):
    key = _proactive_key(chat_id, user_id, reason)
    with proactive_tracker_lock:
        proactive_inflight.discard(key)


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


def has_news_notification(news_id, chat_id, user_id):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM news_notifications WHERE news_id = ? AND chat_id = ? AND user_id = ? LIMIT 1",
                (news_id, chat_id, user_id)
            )
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception:
            return True


def record_news_notification(news_id, chat_id, user_id, notification_type, message):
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


def record_news_notifications(news_ids, chat_id, user_id, notification_type, message):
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
        requests.post(
            ACTION_URL,
            json={"chat_id": chat_id, "action": "typing"},
            timeout=5
        )
    except Exception as e:
        log.warning(f"Typing action failed for chat {chat_id}: {e}")


def split_message(text, max_len=4000):
    if len(text) <= max_len:
        return [text]

    chunks = []
    current = ""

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


def send_telegram(chat_id, text):
    if not text:
        return

    try:
        for chunk in split_message(text):
            requests.post(
                SEND_URL,
                json={"chat_id": chat_id, "text": chunk},
                timeout=10
            )
            time.sleep(0.2)
    except Exception as e:
        log.error(f"Telegram send failure for chat {chat_id}: {e}")


def speak_to_room(chat_id, text):
    """Send an agency-initiated message and report whether delivery actually
    succeeded, so proactive-slot bookkeeping doesn't mark a check-in as sent
    when Telegram rejected it."""
    if not text:
        return False

    try:
        for chunk in split_message(text):
            res = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=10)
            payload = res.json() if res.status_code == 200 else {}
            if res.status_code != 200 or not payload.get("ok", False):
                return False
            time.sleep(0.2)
        return True
    except Exception as e:
        log.error(f"Agency transmission failure in {chat_id}: {e}")
        return False


SUPPORTED_IMAGE_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
}


def guess_image_mime_type(file_path, declared_mime_type=None):
    """Return an Anthropic-supported image MIME type."""
    if declared_mime_type in SUPPORTED_IMAGE_MIME_TYPES:
        return declared_mime_type

    lower = (file_path or "").lower()

    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".gif"):
        return "image/gif"
    if lower.endswith(".webp"):
        return "image/webp"

    # Telegram's normal photo field is delivered as a compressed JPEG.
    return "image/jpeg"


def download_telegram_image(file_id, declared_mime_type=None):
    """
    Download a Telegram photo/image document.

    Returns:
        (image_bytes, mime_type, error_message)
    """
    try:
        res = requests.get(
            FILE_URL,
            params={"file_id": file_id},
            timeout=10,
        )
        res.raise_for_status()

        data = res.json()
        if not data.get("ok"):
            error = f"Telegram getFile returned non-ok response: {data}"
            log.warning(error)
            return None, None, error

        file_path = data.get("result", {}).get("file_path")
        if not file_path:
            error = "Telegram getFile response contained no file_path."
            log.warning(error)
            return None, None, error

        mime_type = guess_image_mime_type(file_path, declared_mime_type)
        if mime_type not in SUPPORTED_IMAGE_MIME_TYPES:
            error = f"Unsupported image MIME type: {mime_type}"
            log.warning(error)
            return None, None, error

        file_res = requests.get(f"{DOWNLOAD_URL}{file_path}", timeout=20)
        file_res.raise_for_status()
        image_bytes = file_res.content

        if not image_bytes:
            error = "Telegram returned an empty image file."
            log.warning(error)
            return None, None, error

        if len(image_bytes) > MAX_IMAGE_BYTES:
            error = (
                f"Image is too large for Giles: {len(image_bytes)} bytes; "
                f"limit is {MAX_IMAGE_BYTES} bytes."
            )
            log.warning(error)
            return None, None, error

        log.info(
            "Giles downloaded Telegram image: %s bytes, MIME %s",
            len(image_bytes),
            mime_type,
        )
        return image_bytes, mime_type, None

    except Exception as e:
        error = f"Failed to download Telegram image {file_id}: {e}"
        log.error(error)
        return None, None, error


def build_claude_user_content(runtime_input, photo_bytes=None, photo_mime_type="image/jpeg"):
    """Build the newest Claude user message, including pixels when present."""
    if not photo_bytes:
        return runtime_input

    encoded = base64.b64encode(photo_bytes).decode("ascii")

    return [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": photo_mime_type,
                "data": encoded,
            },
        },
        {
            "type": "text",
            "text": (
                runtime_input
                + "\n\n[ATTACHED IMAGE]\n"
                + "Analyze the current Telegram image directly. Separate visible facts "
                + "from interpretation. Read visible text carefully, and say when text "
                + "or identities cannot be determined reliably."
            ),
        },
    ]


# ============================================================
# SEARCH TOOLS
# ============================================================

def format_search_results(results, source_label):
    if not results:
        return None

    now = datetime.now().strftime("%B %d, %Y %I:%M %p")
    cards = []

    for i, result in enumerate(results, 1):
        title = result.get("title", "No title")
        href = result.get("href", "No URL")
        body = result.get("body", "No snippet")

        cards.append(
            f"Source {i}:\n"
            f"Title: {title}\n"
            f"URL: {href}\n"
            f"Snippet: {body}"
        )

    return (
        "\n\n".join(cards)
        + f"\n\nSearch completed: {now}\n"
        + f"Search source: {source_label}\n"
        + "\nInstruction to Giles: If you use these results, cite source names or URLs plainly."
    )


def _run_ddgs_search(query, max_results=5, timelimit=None):
    """
    One attempt plus one short-backoff retry against DDGS.

    The lite backend occasionally throws a transient rate-limit error under
    load; without a retry that surfaces as a hard search failure to Claude
    for what is usually a one-off blip.

    Returns (results, error). error is None on success.
    """
    kwargs = {"max_results": max_results, "backend": "lite"}
    if timelimit:
        kwargs["timelimit"] = timelimit

    last_error = None
    attempts = 2

    for attempt in range(attempts):
        try:
            return list(DDGS().text(query, **kwargs)), None
        except Exception as e:
            last_error = e
            if attempt < attempts - 1:
                time.sleep(1.5)

    return None, last_error


def search_recent_news(query):
    results, error = _run_ddgs_search(query, max_results=5, timelimit="w")

    if error is not None:
        log.warning(f"Recent search failed: {error}")
        return f"Recent search failed: {error}"

    if not results:
        return (
            "No recent news found in the last 7 days. "
            "Do not claim this is current unless another source confirms it."
        )

    formatted = format_search_results(
        results,
        "DuckDuckGo/DDGS, 7-day filter"
    )
    return formatted or "Recent search returned no usable formatted results."


def search_general_web(query):
    results, error = _run_ddgs_search(query, max_results=5)

    if error is not None:
        log.warning(f"General search failed: {error}")
        return f"General search failed: {error}"

    if not results:
        return "No general web results found."

    formatted = format_search_results(
        results,
        "DuckDuckGo/DDGS general search"
    )
    return formatted or "General search returned no usable formatted results."


TOOLS_SCHEMAS = [
    {
        "name": "search_recent_news",
        "description": (
            "Search recent news, current events, political developments, war updates, "
            "and fast-moving public events from roughly the last 7 days."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The specific recent-news query."
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_general_web",
        "description": (
            "Search general background, historical facts, definitions, public figures, "
            "and non-breaking context."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The general web search query."
                }
            },
            "required": ["query"],
        },
    },
]


def dispatch_tool_call(tool_name, tool_input):
    query = ""

    if isinstance(tool_input, dict):
        query = tool_input.get("query", "")

    if tool_name == "search_recent_news":
        return search_recent_news(query)

    if tool_name == "search_general_web":
        return search_general_web(query)

    return f"Unknown tool requested: {tool_name}"


# ============================================================
# ============================================================
# LINK INTELLIGENCE
# ============================================================

def normalize_url(url):
    return (url or "").strip().rstrip(".,)]}>\"'")


def contains_url(text):
    return bool(re.search(r"https?://\S+", text or ""))


def extract_youtube_id(url):
    """Extract an 11-character YouTube ID from common URL shapes."""
    try:
        parsed = urlparse(normalize_url(url))
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path_parts = [part for part in parsed.path.split("/") if part]

        if host == "youtu.be" and path_parts:
            candidate = path_parts[0]
            return candidate if re.fullmatch(r"[0-9A-Za-z_-]{11}", candidate) else None

        youtube_hosts = {
            "youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtube-nocookie.com",
        }
        if host not in youtube_hosts:
            return None

        if parsed.path == "/watch":
            match = re.search(r"(?:^|&)v=([0-9A-Za-z_-]{11})(?:&|$)", parsed.query)
            return match.group(1) if match else None

        if path_parts and path_parts[0] in {"embed", "shorts", "live", "v"}:
            if len(path_parts) >= 2 and re.fullmatch(r"[0-9A-Za-z_-]{11}", path_parts[1]):
                return path_parts[1]

    except Exception:
        pass

    fallback_patterns = [
        r"(?:v=)([0-9A-Za-z_-]{11})",
        r"(?:youtu\.be/)([0-9A-Za-z_-]{11})",
        r"(?:embed/|shorts/|live/)([0-9A-Za-z_-]{11})",
    ]
    for candidate_pattern in fallback_patterns:
        match = re.search(candidate_pattern, url or "")
        if match:
            return match.group(1)

    return None


def is_youtube_url(url):
    return extract_youtube_id(url) is not None


def is_youtube_noise_url(url):
    try:
        parsed = urlparse(normalize_url(url))
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()

        if "youtube.com" not in host and "youtu.be" not in host:
            return False

        return path.startswith("/hashtag") or path.startswith("/redirect")
    except Exception:
        return False


def canonical_url_key(url):
    """Collapse timestamps, tracking fragments, and duplicate YouTube links."""
    normalized = normalize_url(url)
    video_id = extract_youtube_id(normalized)
    if video_id:
        return f"youtube:{video_id}"

    try:
        parsed = urlparse(normalized)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        return f"{parsed.scheme.lower()}://{host}{path.rstrip('/') or '/'}"
    except Exception:
        return normalized


def collect_relevant_urls(message_text):
    raw_urls = re.findall(r"https?://\S+", message_text or "")
    seen = set()
    kept = []
    skipped_noise = 0
    skipped_duplicates = 0

    for raw_url in raw_urls:
        url = normalize_url(raw_url)
        if not url:
            continue

        if is_youtube_noise_url(url):
            skipped_noise += 1
            continue

        key = canonical_url_key(url)
        if key in seen:
            skipped_duplicates += 1
            continue

        seen.add(key)
        kept.append(url)
        if len(kept) >= MAX_URLS_PER_MESSAGE:
            break

    return kept, len(raw_urls), skipped_duplicates, skipped_noise


def transcript_items_to_text(items):
    if items is None:
        return ""

    if hasattr(items, "to_raw_data"):
        try:
            items = items.to_raw_data()
        except Exception:
            pass

    pieces = []
    try:
        iterable = list(items)
    except Exception:
        iterable = []

    for item in iterable:
        if isinstance(item, dict):
            value = item.get("text", "")
        else:
            value = getattr(item, "text", "")
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if value:
            pieces.append(value)

    return " ".join(pieces)


def get_youtube_transcript(video_id):
    """
    Try the current youtube-transcript-api interface first, then older static
    methods for compatibility with an existing virtual environment.

    Returns a structured dictionary instead of flattening every failure into
    one opaque string.
    """
    errors = []
    available_tracks = []

    try:
        api = youtube_transcript_api.YouTubeTranscriptApi()

        try:
            fetched = api.fetch(video_id, languages=YOUTUBE_LANGUAGES)
            text = transcript_items_to_text(fetched)
            if text:
                return {
                    "ok": True,
                    "text": text[:MAX_LINK_CHARS],
                    "language": getattr(fetched, "language_code", None),
                    "generated": getattr(fetched, "is_generated", None),
                    "method": "current fetch()",
                    "available_tracks": available_tracks,
                    "errors": errors,
                }
        except Exception as e:
            errors.append(f"current fetch(): {e}")

        try:
            transcript_list = api.list(video_id)
            tracks = list(transcript_list)

            for track in tracks:
                available_tracks.append(
                    {
                        "language": getattr(track, "language", None),
                        "language_code": getattr(track, "language_code", None),
                        "generated": bool(getattr(track, "is_generated", False)),
                    }
                )

            selected = None
            preferred_methods = [
                "find_manually_created_transcript",
                "find_generated_transcript",
                "find_transcript",
            ]
            for method_name in preferred_methods:
                method = getattr(transcript_list, method_name, None)
                if not method:
                    continue
                try:
                    selected = method(YOUTUBE_LANGUAGES)
                    if selected:
                        break
                except Exception as e:
                    errors.append(f"{method_name}(): {e}")

            if selected is None and tracks:
                selected = tracks[0]

            if selected is not None:
                fetched = selected.fetch()
                text = transcript_items_to_text(fetched)
                if text:
                    return {
                        "ok": True,
                        "text": text[:MAX_LINK_CHARS],
                        "language": getattr(selected, "language_code", None),
                        "generated": bool(getattr(selected, "is_generated", False)),
                        "method": "current list()/track.fetch()",
                        "available_tracks": available_tracks,
                        "errors": errors,
                    }
        except Exception as e:
            errors.append(f"current list(): {e}")

    except Exception as e:
        errors.append(f"current API construction: {e}")

    legacy_class = getattr(youtube_transcript_api, "YouTubeTranscriptApi", None)
    legacy_method = getattr(legacy_class, "get_transcript", None)
    if callable(legacy_method):
        try:
            legacy_items = legacy_method(video_id, languages=YOUTUBE_LANGUAGES)
            text = transcript_items_to_text(legacy_items)
            if text:
                return {
                    "ok": True,
                    "text": text[:MAX_LINK_CHARS],
                    "language": None,
                    "generated": None,
                    "method": "legacy get_transcript()",
                    "available_tracks": available_tracks,
                    "errors": errors,
                }
        except Exception as e:
            errors.append(f"legacy get_transcript(): {e}")

    return {
        "ok": False,
        "text": "",
        "language": None,
        "generated": None,
        "method": None,
        "available_tracks": available_tracks,
        "errors": errors,
    }


def is_safe_url(url):
    """
    Validates a URL against loopback, private, and reserved network ranges.
    Returns: (is_safe: bool, safe_ip: str)
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False, None

        host = parsed.hostname
        if not host:
            return False, None

        resolved = socket.getaddrinfo(host, None)
        safe_ip = None
        for result in resolved:
            ip = result[4][0]
            ip_obj = ipaddress.ip_address(ip)
            if (
                ip_obj.is_loopback
                or ip_obj.is_private
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False, None
            if safe_ip is None:
                safe_ip = ip

        return True, safe_ip
    except Exception as e:
        log.warning(f"URL safety check failed for {url}: {e}")
        return False, None


def clean_meta_content(value):
    return re.sub(r"\s+", " ", value or "").strip()


def fetch_youtube_metadata(video_id):
    """
    Retrieve useful video metadata even when captions are disabled or blocked.
    Prefer the official YouTube Data API when a key is configured, then fall
    back to YouTube oEmbed and public page metadata.
    """
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    metadata = {
        "video_id": video_id,
        "canonical_url": canonical_url,
        "title": "",
        "channel": "",
        "description": "",
        "published_at": "",
        "thumbnail_url": "",
        "source": "",
        "errors": [],
    }

    if YOUTUBE_API_KEY:
        try:
            response = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "part": "snippet",
                    "id": video_id,
                    "key": YOUTUBE_API_KEY,
                },
                timeout=12,
            )
            response.raise_for_status()
            items = response.json().get("items") or []
            if items:
                snippet = items[0].get("snippet") or {}
                thumbnails = snippet.get("thumbnails") or {}
                preferred_thumb = (
                    thumbnails.get("maxres")
                    or thumbnails.get("standard")
                    or thumbnails.get("high")
                    or thumbnails.get("medium")
                    or thumbnails.get("default")
                    or {}
                )
                metadata.update(
                    {
                        "title": clean_meta_content(snippet.get("title")),
                        "channel": clean_meta_content(snippet.get("channelTitle")),
                        "description": clean_meta_content(snippet.get("description")),
                        "published_at": clean_meta_content(snippet.get("publishedAt")),
                        "thumbnail_url": preferred_thumb.get("url", ""),
                        "source": "YouTube Data API",
                    }
                )
                return metadata
        except Exception as e:
            metadata["errors"].append(f"YouTube Data API: {e}")

    try:
        response = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": canonical_url, "format": "json"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=12,
        )
        response.raise_for_status()
        data = response.json()
        metadata.update(
            {
                "title": clean_meta_content(data.get("title")),
                "channel": clean_meta_content(data.get("author_name")),
                "thumbnail_url": data.get("thumbnail_url", ""),
                "source": "YouTube oEmbed",
            }
        )
    except Exception as e:
        metadata["errors"].append(f"YouTube oEmbed: {e}")

    try:
        response = requests.get(
            canonical_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "Chrome/124.0 Safari/537.36"
                )
            },
            timeout=15,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        def meta_value(*selectors):
            for attrs in selectors:
                element = soup.find("meta", attrs=attrs)
                if element and element.get("content"):
                    return clean_meta_content(element.get("content"))
            return ""

        metadata["title"] = metadata["title"] or meta_value(
            {"property": "og:title"}, {"name": "title"}
        )
        metadata["description"] = metadata["description"] or meta_value(
            {"property": "og:description"}, {"name": "description"}
        )
        metadata["channel"] = metadata["channel"] or meta_value(
            {"itemprop": "author"}, {"name": "author"}
        )
        metadata["thumbnail_url"] = metadata["thumbnail_url"] or meta_value(
            {"property": "og:image"}
        )
        metadata["source"] = metadata["source"] or "YouTube page metadata"
    except Exception as e:
        metadata["errors"].append(f"YouTube page metadata: {e}")

    return metadata


def format_youtube_intelligence(url, transcript_budget=True):
    video_id = extract_youtube_id(url)
    if not video_id:
        return f"[YouTube link detected, but no valid video ID was extracted: {url}]"

    metadata = fetch_youtube_metadata(video_id)
    transcript = (
        get_youtube_transcript(video_id)
        if transcript_budget
        else {
            "ok": False,
            "text": "",
            "language": None,
            "generated": None,
            "method": None,
            "available_tracks": [],
            "errors": ["Skipped because the per-message transcript cap was reached."],
        }
    )

    lines = [f"[YouTube Video: {metadata['canonical_url']}]", f"Video ID: {video_id}"]
    if metadata.get("title"):
        lines.append(f"Title: {metadata['title']}")
    if metadata.get("channel"):
        lines.append(f"Channel: {metadata['channel']}")
    if metadata.get("published_at"):
        lines.append(f"Published: {metadata['published_at']}")
    if metadata.get("description"):
        lines.append(f"Description: {metadata['description'][:3000]}")
    if metadata.get("thumbnail_url"):
        lines.append(f"Thumbnail: {metadata['thumbnail_url']}")
    if metadata.get("source"):
        lines.append(f"Metadata source: {metadata['source']}")

    if transcript.get("ok"):
        track_bits = []
        if transcript.get("language"):
            track_bits.append(f"language={transcript['language']}")
        if transcript.get("generated") is not None:
            track_bits.append(
                "automatic captions" if transcript["generated"] else "manual captions"
            )
        if transcript.get("method"):
            track_bits.append(transcript["method"])
        label = ", ".join(track_bits) if track_bits else "caption track"
        lines.append(f"Transcript status: retrieved ({label})")
        lines.append(f"Transcript:\n{transcript['text'][:MAX_LINK_CHARS]}")
    else:
        tracks = transcript.get("available_tracks") or []
        if tracks:
            track_summary = ", ".join(
                f"{track.get('language_code') or track.get('language') or 'unknown'}"
                + (" auto" if track.get("generated") else " manual")
                for track in tracks[:8]
            )
            lines.append(f"Available caption tracks: {track_summary}")
        error_summary = "; ".join(transcript.get("errors") or [])
        lines.append(
            "Transcript status: unavailable. Analyze only the metadata, description, "
            "and any claims pasted by the user; do not claim to have watched the video."
        )
        if error_summary:
            lines.append(f"Transcript diagnostics: {error_summary[:1500]}")

    if metadata.get("errors"):
        lines.append(
            "Metadata diagnostics: " + "; ".join(metadata["errors"])[:1000]
        )

    return "\n".join(lines)


WEBPAGE_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "Chrome/124.0 Safari/537.36"
    )
}


def resolve_safe_redirect_chain(url, max_hops=MAX_REDIRECT_HOPS):
    """
    Manually walk redirects one hop at a time, re-running is_safe_url() on
    every hop before it is followed, and pinning the IP to prevent DNS rebinding.

    Returns (response, error). response is a streamed, not-yet-read
    requests.Response on success; error is a user-facing string on failure.
    """
    current_url = url

    for hop in range(max_hops + 1):
        is_safe, safe_ip = is_safe_url(current_url)
        if not is_safe or not safe_ip:
            return None, (
                "[Access denied: target URL points to a restricted or unsafe "
                f"network destination: {current_url}]"
            )

        parsed = urlparse(current_url)
        hostname = parsed.hostname

        with dns_patch_lock:
            original_getaddrinfo = socket.getaddrinfo

            def pinned_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
                if host == hostname:
                    return [(family, type, proto, '', (safe_ip, port))]
                return original_getaddrinfo(host, port, family, type, proto, flags)

            socket.getaddrinfo = pinned_getaddrinfo

            try:
                response = requests.get(
                    current_url,
                    headers=WEBPAGE_FETCH_HEADERS,
                    timeout=15,
                    allow_redirects=False,
                    stream=True,
                )
            finally:
                socket.getaddrinfo = original_getaddrinfo

        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location")
            response.close()

            if not location:
                return None, "[Redirect response contained no Location header.]"

            if hop >= max_hops:
                return None, f"[Too many redirects (limit {max_hops}) resolving {url}]"

            current_url = urljoin(current_url, location)
            continue

        return response, None

    return None, f"[Too many redirects (limit {max_hops}) resolving {url}]"


def get_webpage_content(url):
    try:
        response, error = resolve_safe_redirect_chain(url)
        if error:
            log.warning(f"SSRF/redirect block triggered for {url}: {error}")
            return error

        with response:
            response.raise_for_status()

            content_type = (response.headers.get("content-type") or "").lower()
            if content_type and not any(
                allowed in content_type for allowed in ("text/html", "text/plain", "application/xhtml+xml")
            ):
                return f"[Skipped non-text content: {content_type}]"

            declared_length = response.headers.get("content-length")
            if declared_length and declared_length.isdigit() and int(declared_length) > MAX_WEBPAGE_BYTES:
                return (
                    f"[Skipped: declared content length {declared_length} bytes "
                    f"exceeds the {MAX_WEBPAGE_BYTES}-byte fetch cap.]"
                )

            raw_chunks = []
            total_bytes = 0
            truncated = False

            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > MAX_WEBPAGE_BYTES:
                    truncated = True
                    break
                raw_chunks.append(chunk)

            raw_bytes = b"".join(raw_chunks)
            final_url = response.url
            encoding = response.encoding or "utf-8"

        html_text = raw_bytes.decode(encoding, errors="replace")
        soup = BeautifulSoup(html_text, "html.parser")

        title = ""
        if soup.title and soup.title.string:
            title = clean_meta_content(soup.title.string)

        description = ""
        for attrs in (
            {"property": "og:description"},
            {"name": "description"},
            {"name": "twitter:description"},
        ):
            element = soup.find("meta", attrs=attrs)
            if element and element.get("content"):
                description = clean_meta_content(element.get("content"))
                break

        for element in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            element.decompose()

        main = soup.find("article") or soup.find("main") or soup.body or soup
        raw_text = main.get_text(separator="\n")
        lines = [clean_meta_content(line) for line in raw_text.splitlines()]
        clean_text = "\n".join(line for line in lines if line)

        blocks = [f"Final URL: {final_url}"]
        if truncated:
            blocks.append(
                f"[Body stopped at the {MAX_WEBPAGE_BYTES}-byte fetch cap; "
                "content below may be incomplete.]"
            )
        if title:
            blocks.append(f"Title: {title}")
        if description:
            blocks.append(f"Description: {description}")
        blocks.append(f"Page text:\n{clean_text[:MAX_LINK_CHARS]}")
        return "\n".join(blocks)

    except Exception as e:
        log.warning(f"Failed scraping webpage {url}: {e}")
        return f"[Webpage baseline capture failed: {e}]"


def process_links(message_text):
    """Build bounded, deduplicated link intelligence from shared URLs."""
    try:
        urls, raw_count, skipped_duplicates, skipped_noise = collect_relevant_urls(
            message_text
        )
        if not urls:
            if raw_count:
                return (
                    "\n\n=== SHARED LINK INTELLIGENCE ===\n"
                    f"[Saw {raw_count} URL(s), but all were duplicates or low-value YouTube clutter.]\n"
                    "=== END RECONNAISSANCE DATA ==="
                )
            return ""

        blocks = [
            "\n\n=== SHARED LINK INTELLIGENCE ===",
            (
                f"[Link hygiene: saw {raw_count} raw URL(s), processing {len(urls)}, "
                f"skipped {skipped_duplicates} duplicate/timestamp URL(s), "
                f"skipped {skipped_noise} YouTube hashtag/redirect URL(s).]"
            ),
        ]

        transcripts_used = 0
        for url in urls:
            if len("\n".join(blocks)) >= MAX_LINK_INTEL_CHARS:
                blocks.append("[Stopped: link-intelligence character budget reached.]")
                break

            video_id = extract_youtube_id(url)
            if video_id:
                use_transcript = transcripts_used < MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE
                if use_transcript:
                    transcripts_used += 1
                blocks.append(format_youtube_intelligence(url, transcript_budget=use_transcript))
            else:
                blocks.append(f"[Document: {url}]\n{get_webpage_content(url)}")

        blocks.append("=== END RECONNAISSANCE DATA ===")
        result = "\n\n".join(blocks)
        if len(result) > MAX_LINK_INTEL_CHARS:
            result = result[:MAX_LINK_INTEL_CHARS].rstrip() + "\n\n[Link intelligence truncated.]"
        return result

    except Exception as e:
        log.exception(f"Link processing failed safely: {e}")
        return f"\n\n[Link processing failed safely: {e}]"


def trim_runtime_input(runtime_input):
    if len(runtime_input) <= MAX_RUNTIME_INPUT_CHARS:
        return runtime_input

    head = runtime_input[: int(MAX_RUNTIME_INPUT_CHARS * 0.65)]
    tail = runtime_input[-int(MAX_RUNTIME_INPUT_CHARS * 0.30):]

    return (
        head
        + "\n\n[Runtime input truncated in the middle to stay within the configured limit. "
        + "Use the visible source material first; do not invent missing content.]\n\n"
        + tail
    )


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
   Read extracted article text and retrieved YouTube captions directly when supplied in the current prompt.
   A transcript is a caption record, not proof that you watched the visual footage.
   If only title, channel, description, thumbnail, or other metadata is available, state that limitation plainly.
   Never invent visual scenes, quotations, or claims that are absent from the transcript, metadata, image, or user-provided text.
   When link extraction fails but the user pasted a useful description or quotation, analyze the pasted material and identify it as the basis.
"""


QA_INSTRUCTION = """
You have access to:
- search_recent_news
- search_general_web
- attached photos/images from the current Telegram message, when provided
- extracted article text, YouTube metadata, and YouTube transcripts from shared links
- explicit transcript diagnostics and available caption-track information
- recent chat history
- relevant long-term Giles memory
- recent shared bar context from other bots, if available

Use the user's newest message as the main task.
Use shared bar context to avoid acting like you did not hear the others.
Use tools when fresh facts matter.
Do not pretend a tool found something if it did not.
Do not say you watched a video. Say you read its transcript/captions, description, metadata, or pasted claims, whichever is actually present.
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
    "apocalypse": (
        "Someone said 'apocalypse'. Respond as Giles with one or two dry, world-weary sentences. "
        "Do not use search unless the user is asking about a real current event."
    ),
    "hellmouth": (
        "Someone said 'hellmouth'. Respond as Giles with one or two dry, unimpressed sentences. "
        "Do not use search unless the user is asking about a real current event."
    ),
    "demon": (
        "Someone said 'demon'. Respond as Giles with one or two dry, pedantic sentences. "
        "Do not use search unless the user is asking about a real current event."
    ),
    "ghost": (
        "Someone said 'ghost'. Respond as Giles with one or two dry, skeptical sentences. "
        "Do not use search unless the user is asking about a real current event."
    ),
}

INTELLECTUAL_TRIGGERS = [
    "history",
    "archives",
    "archive",
    "scholar",
    "scholarly",
    "intellectual",
    "vampire",
    "myth",
    "mythology",
    "doctrine",
    "ideology",
    "empire",
    "imperial",
    "fascism",
    "authoritarian",
    "authoritarianism",
    "theory",
    "thesis",
    "argument",
    "historiography",
    "primary source",
    "primary sources",
]

OTHER_PERSONAS = [
    "shifu",
    "tim",
    "illya",
]


def directly_addresses_giles(text):
    lowered = text.lower().strip()

    patterns = [
        r"^giles\b",
        r"^giles[,:\s]",
        r"^hey\s+giles\b",
        r"^oi\s+giles\b",
        r"^mr\.?\s+giles\b",
        r"^professor\s+giles\b",
    ]

    return any(re.search(pattern, lowered) for pattern in patterns)


def directly_addresses_other_persona(text):
    lowered = text.lower().strip()

    patterns = [
        r"^tim\b",
        r"^tim[,:\s]",
        r"^hey\s+tim\b",
        r"^shifu\b",
        r"^shifu[,:\s]",
        r"^hey\s+shifu\b",
        r"^illya\b",
        r"^illya[,:\s]",
        r"^hey\s+illya\b",
    ]

    return any(re.search(pattern, lowered) for pattern in patterns)


def has_intellectual_trigger(text):
    lowered = text.lower()

    return any(
        re.search(rf"\b{re.escape(word)}\b", lowered)
        for word in INTELLECTUAL_TRIGGERS
    )


def has_lore_trigger(text):
    lowered = text.lower()

    for word in LORE_TRIGGERS:
        if re.search(rf"\b{re.escape(word)}\b", lowered):
            return True

    return False


def get_lore_trigger_word(text):
    lowered = text.lower()

    for word in LORE_TRIGGERS:
        if re.search(rf"\b{re.escape(word)}\b", lowered):
            return word

    return None


def determine_trigger_mode(text, image_attached=False):
    """
    Returns:
    - "analysis" for direct Giles address or scholarly/current-analysis topics
    - "lore" for short atmospheric lore quips
    - "" for no response
    """

    if directly_addresses_giles(text):
        return "analysis"

    # A captionless image still needs a reader. Giles should inspect it.
    if image_attached:
        return "analysis"

    if GILES_RESPOND_TO_ALL_LINKS and contains_url(text):
        return "analysis"

    if has_lore_trigger(text):
        return "lore"

    if has_intellectual_trigger(text):
        return "analysis"

    return ""


def should_stand_down_for_other_persona(text, mode):
    """
    If the user starts by addressing Tim, Shifu, or Illya, Giles should not
    answer merely because his name was mentioned.

    Giles may still interject on genuine intellectual/history/lore triggers,
    but not on a passing mention of "Giles" inside another persona's prompt.
    """

    if directly_addresses_giles(text):
        return False

    if not directly_addresses_other_persona(text):
        return False

    if mode in {"analysis", "lore"} and (has_intellectual_trigger(text) or has_lore_trigger(text)):
        return False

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
            try:
                converted.append(model_dump(exclude_none=True))
                continue
            except Exception:
                pass

        to_dict = getattr(block, "to_dict", None)
        if callable(to_dict):
            try:
                converted.append(to_dict())
                continue
            except Exception:
                pass

        block_type = getattr(block, "type", None)

        if block_type == "text":
            converted.append({
                "type": "text",
                "text": getattr(block, "text", "")
            })
        elif block_type == "tool_use":
            converted.append({
                "type": "tool_use",
                "id": getattr(block, "id", ""),
                "name": getattr(block, "name", ""),
                "input": getattr(block, "input", {})
            })
        elif block_type == "thinking":
            converted.append({
                "type": "thinking",
                "thinking": getattr(block, "thinking", ""),
                "signature": getattr(block, "signature", ""),
            })
        elif block_type == "redacted_thinking":
            converted.append({
                "type": "redacted_thinking",
                "data": getattr(block, "data", ""),
            })

    return converted


def extract_text_from_response(response):
    pieces = []

    for block in response.content:
        if getattr(block, "type", None) == "text":
            text = getattr(block, "text", "")
            if text:
                pieces.append(text)

    return "\n".join(pieces).strip()


def get_tool_use_blocks(response):
    return [
        block
        for block in response.content
        if getattr(block, "type", None) == "tool_use"
    ]


def model_supports_effort(model_name):
    model_name = (model_name or "").lower()
    supported_fragments = (
        "claude-fable-5",
        "claude-mythos-5",
        "claude-mythos-preview",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-5",
        "claude-sonnet-4-6",
        "claude-opus-4-5",
    )
    return any(fragment in model_name for fragment in supported_fragments)


def is_model_availability_error(error):
    text = str(error).lower()
    return (
        "model" in text
        and any(token in text for token in ("not found", "does not exist", "invalid", "unavailable", "404"))
    )


def create_claude_message(base_kwargs, mode="analysis", preferred_model=None, allow_fallback=True):
    """
    Call Claude with a current effort setting when supported.

    Older SDKs may not recognize output_config yet, so retry without it. If the
    primary model is unavailable to this account, optionally fall back to the
    configured model rather than killing Giles outright.
    """
    candidates = [preferred_model or MODEL]
    if allow_fallback and FALLBACK_MODEL and FALLBACK_MODEL not in candidates:
        candidates.append(FALLBACK_MODEL)

    last_error = None

    for candidate in candidates:
        request_kwargs = dict(base_kwargs)
        request_kwargs["model"] = candidate

        effort = "low" if mode == "lore" else GILES_EFFORT
        if model_supports_effort(candidate):
            request_kwargs["output_config"] = {"effort": effort}

        try:
            response = client.messages.create(**request_kwargs)
            return response, candidate

        except TypeError as e:
            # Compatibility path for an older anthropic Python SDK.
            if "output_config" in request_kwargs:
                log.warning(
                    "Anthropic SDK rejected output_config; retrying %s without effort control: %s",
                    candidate,
                    e,
                )
                request_kwargs.pop("output_config", None)
                try:
                    response = client.messages.create(**request_kwargs)
                    return response, candidate
                except Exception as retry_error:
                    last_error = retry_error
                    if allow_fallback and is_model_availability_error(retry_error):
                        continue
                    raise
            last_error = e
            raise

        except anthropic.APIStatusError as e:
            last_error = e
            error_text = str(e).lower()

            if (
                "output_config" in request_kwargs
                and e.status_code == 400
                and any(token in error_text for token in ("output_config", "effort", "unknown field", "unexpected"))
            ):
                log.warning(
                    "Claude API rejected effort control for %s; retrying without it: %s",
                    candidate,
                    e,
                )
                request_kwargs.pop("output_config", None)
                response = client.messages.create(**request_kwargs)
                return response, candidate

            if allow_fallback and is_model_availability_error(e):
                log.warning("Claude model %s unavailable; trying fallback model.", candidate)
                continue

            raise

        except Exception as e:
            last_error = e
            if allow_fallback and is_model_availability_error(e):
                log.warning("Claude model %s unavailable; trying fallback model.", candidate)
                continue
            raise

    if last_error:
        raise last_error
    raise RuntimeError("No Claude model candidate was available.")


# ============================================================
# CORE MODEL CALL
# ============================================================

def build_system_prompt(chat_id, runtime_input, mode="analysis", exclude_message_id=None):
    relevant_memory = search_memory(
        chat_id=chat_id,
        query=runtime_input,
        limit=MAX_MEMORY_RESULTS,
        exclude_message_id=exclude_message_id
    )

    memory_block = ""
    if relevant_memory:
        memory_block = (
            "\n\n[RELEVANT LONG-TERM GILES MEMORY]\n"
            f"{relevant_memory}\n"
            "[END RELEVANT LONG-TERM GILES MEMORY]\n"
            "Use this only if it helps. Do not recite it mechanically.\n"
        )

    recent_bar_context = safe_get_recent_bar_events(
        chat_id=chat_id,
        limit=14,
        exclude_actor="Giles"
    )

    bar_context_block = ""
    if recent_bar_context:
        bar_context_block = (
            "\n\n[RECENT SHARED BAR CONTEXT - HIGH PRIORITY]\n"
            f"{recent_bar_context}\n"
            "[END RECENT SHARED BAR CONTEXT]\n"
            "This is live room context from the.bar. Treat it as something you heard from your corner table. "
            "The most recent relevant event overrides older theatrical room-state. "
            "If Tim, Shifu, Illya, or another voice appears here, they are present in the room for conversation purposes. "
            "Do not say they are absent if recent context shows they spoke. "
            "Acknowledge relevant previous answers before adding your own precision.\n"
        )

    mode_instruction = ""

    if mode == "lore":
        mode_instruction = (
            "\n\n[LORE MODE]\n"
            "The trigger is atmospheric, not a request for a lecture. Keep the reply to one or two sentences unless the user asked a direct question.\n"
        )

    return (
        build_giles_persona()
        + memory_block
        + bar_context_block
        + mode_instruction
        + "\n"
        + QA_INSTRUCTION
    )


def call_claude(
    chat_id,
    runtime_input,
    mode="analysis",
    before_id=None,
    photo_bytes=None,
    photo_mime_type="image/jpeg",
):
    runtime_input = trim_runtime_input(runtime_input)

    system_prompt = build_system_prompt(
        chat_id=chat_id,
        runtime_input=runtime_input,
        mode=mode,
        exclude_message_id=before_id
    )

    max_tokens = min(MAX_REPLY_TOKENS, 800) if mode == "lore" else MAX_REPLY_TOKENS

    messages = [
        *get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=before_id),
        {
            "role": "user",
            "content": build_claude_user_content(
                runtime_input=runtime_input,
                photo_bytes=photo_bytes,
                photo_mime_type=photo_mime_type,
            ),
        },
    ]

    base_kwargs = {
        "max_tokens": max_tokens,
        "system": system_prompt,
        "messages": messages,
    }

    if mode == "analysis":
        base_kwargs["tools"] = TOOLS_SCHEMAS

    try:
        response, active_model = create_claude_message(
            base_kwargs,
            mode=mode,
            allow_fallback=True,
        )
        log.info("Giles Claude request completed with model=%s", active_model)

        tool_rounds = 0
        seen_tool_calls = set()

        while mode == "analysis" and get_tool_use_blocks(response) and tool_rounds < MAX_TOOL_ROUNDS:
            tool_rounds += 1
            tool_uses = get_tool_use_blocks(response)

            duplicate_count = 0

            for tool_use in tool_uses:
                name = getattr(tool_use, "name", "")
                tool_input = getattr(tool_use, "input", {})
                signature = (name, json.dumps(tool_input, sort_keys=True))

                if signature in seen_tool_calls:
                    duplicate_count += 1
                else:
                    seen_tool_calls.add(signature)

            if duplicate_count == len(tool_uses) and tool_rounds > 1:
                return "(Giles closes the book with visible irritation.) We have already searched that shelf."

            messages.append({
                "role": "assistant",
                "content": anthropic_blocks_to_dicts(response.content)
            })

            tool_result_blocks = []

            for tool_use in tool_uses:
                name = getattr(tool_use, "name", "")
                tool_input = getattr(tool_use, "input", {}) or {}
                tool_use_id = getattr(tool_use, "id", "")

                log.info(f"Giles tool call: {name} | {tool_input}")

                result = dispatch_tool_call(name, tool_input)

                append_history(
                    chat_id,
                    "tool_memory",
                    f"Tool used: {name}\nInput: {json.dumps(tool_input, ensure_ascii=False)}\nResult:\n{result[:5000]}"
                )

                tool_result_blocks.append({
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": result[:5000],
                })

            messages.append({
                "role": "user",
                "content": tool_result_blocks
            })

            base_kwargs["messages"] = messages
            response, _ = create_claude_message(
                base_kwargs,
                mode=mode,
                preferred_model=active_model,
                allow_fallback=False,
            )

        if get_tool_use_blocks(response):
            return "(Giles removes his spectacles.) Too many references, too little thesis. Ask cleaner."

        final_text = extract_text_from_response(response)
        if final_text:
            return final_text

        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "refusal":
            return "(Giles closes the book.) Claude declined that request rather than returning an analysis."

        log.warning(
            "Claude returned no visible text for Giles: model=%s stop_reason=%s",
            active_model,
            stop_reason,
        )
        return None

    except anthropic.APIStatusError as e:
        log.error(f"Claude API error ({e.status_code}) in chat {chat_id}: {e.message}")
    except Exception as e:
        log.error(f"Unexpected Claude API failure in chat {chat_id}: {e}")

    return None


def call_claude_simple(system_prompt, user_content):
    """A plain, tool-free Claude completion for agency-generated text (proactive
    check-ins, crisis outreach) — no history, no memory block, no tool schema."""
    base_kwargs = {
        "max_tokens": 400,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_content}],
    }
    try:
        response, _ = create_claude_message(base_kwargs, mode="lore", allow_fallback=True)
        return extract_text_from_response(response)
    except Exception as e:
        log.error(f"Claude simple agency call failed: {e}")
        return None


# =========================
# AGENCY ENGINE: GENERATION
# =========================

def generate_proactive_checkin(user_name, hours_away, news_items):
    sys_prompt = build_giles_persona() + """
AGENCY TASK:
You noticed a regular went quiet and there is severe news relevant to them since they were last here. Write ONE short, in-character message (2-4 sentences max) checking on them by name.
Stay Giles: dry, precise, a little reluctant to admit you were worried. Treat search snippets as unconfirmed chatter, not settled fact. Do not list headlines like a bot and do not sound like an alert. Do not narrate that you are an AI.
"""
    usr_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant items:\n{news_items}\n\nWrite the check-in now."
    return call_claude_simple(sys_prompt, usr_prompt)


def generate_crisis_checkin(user_name, matched_on, headline, snippet, evidence_status="snippet_only"):
    sys_prompt = build_giles_persona() + """
CRISIS AGENCY TASK:
Severe news just broke that matches a regular's location or a registered topic of theirs, and they are not in the room. Write ONE short, in-character message (2-4 sentences) reaching out directly by name.
This is a genuine welfare check, not a lecture — treat it with weight and ask plainly if they are all right. Describe snippet_only evidence as unconfirmed reports, not hard fact. Do not list headlines verbatim. Do not narrate that you are an AI.
"""
    usr_prompt = f"Regular: {user_name}\nMatched on: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\nEvidence status: {evidence_status}\n\nWrite the crisis outreach now."
    return call_claude_simple(sys_prompt, usr_prompt)


# =========================
# AGENCY ENGINE: MONITORING
# =========================

def _normalized_match_text(value):
    return re.sub(r"[^\w]+", " ", (value or "").casefold()).strip()


def term_in_text(term, text):
    c_term, c_text = _normalized_match_text(term), _normalized_match_text(text)
    if not c_term or not c_text:
        return False
    return bool(re.search(r"\b" + r"\s+".join(re.escape(p) for p in c_term.split()) + r"\b", c_text, flags=re.IGNORECASE))


def split_profile_topics(topics):
    return [p.strip() for p in (topics or "").split(",") if p.strip()]


def location_match_terms(location):
    if not location:
        return []
    terms = [location.strip()]
    first = location.split(",", 1)[0].strip()
    if first and first.casefold() != location.strip().casefold():
        terms.append(first)
    return list(dict.fromkeys(t for t in terms if t))


def match_profile_to_text(location, topics, text):
    for t in location_match_terms(location):
        if term_in_text(t, text):
            return f"location: {t}"
    for t in split_profile_topics(topics):
        if term_in_text(t, text):
            return f"topic: {t}"
    return None


def build_monitor_queries():
    queries = [
        {"query": "Ukraine frontline breaking news", "source": "default:ukraine"},
        {"query": "authoritarian crackdown breaking news", "source": "default:authoritarian"},
    ]
    for _, _, _, loc, tops in get_all_regular_profiles():
        if loc:
            queries.append({"query": f'"{loc.strip()}" breaking news emergency', "source": f"profile_location:{loc.strip()}"})
        for t in split_profile_topics(tops):
            queries.append({"query": f'"{t}" breaking news latest', "source": f"profile_topic:{t}"})
    deduped, seen = [], set()
    for item in queries:
        key = item["query"].casefold().strip()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped[:max(2, AGENCY_CONFIG["max_profile_queries"] + 2)]


def classify_severity(matched_keywords, combined_text):
    if any(t.casefold() in {kw.casefold() for kw in SEVERE_NEWS_KEYWORDS} for t in matched_keywords):
        return "severe"
    return "info"


def get_recent_news_cache(hours=3.0, limit=6):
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
        except Exception:
            return ""


def get_relevant_unnotified_severe_news(chat_id, user_id, location, topics, hours=6.0, limit=5, since=None):
    if not location and not topics:
        return []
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
        except Exception:
            return []
    rel = []
    for nid, h, s, u, fsa, lsa, ev, asa, skey in rows:
        if since and asa:
            try:
                if datetime.fromisoformat(str(asa)) <= since:
                    continue
            except ValueError:
                pass
        comb = f"{h or ''} {s or ''}"
        mo = match_profile_to_text(location, topics, comb)
        if not mo:
            continue
        rel.append({
            "id": nid, "headline": h or "", "snippet": s or "", "url": u or "",
            "first_seen_at": fsa, "last_seen_at": lsa, "evidence_status": ev or "snippet_only",
            "matched_on": mo, "alert_seen_at": asa, "story_key": skey
        })
        if len(rel) >= limit:
            break
    return rel


def upsert_news_finding(finding):
    story_key = normalize_story_key(finding.get("url", ""), finding.get("headline", ""))
    new_hash = make_content_hash(finding.get("headline", ""), finding.get("snippet", ""))
    finding.update({"story_key": story_key, "content_hash": new_hash})
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, content_hash, severity, first_seen_at, alert_seen_at, notified FROM news_cache WHERE story_key = ?",
            (story_key,)
        )
        exist = cursor.fetchone()

        if not exist:
            cursor.execute("""
                INSERT INTO news_cache (headline, url, snippet, source, source_query, keywords_matched, severity, story_key, content_hash, evidence_status, first_seen_at, last_seen_at, alert_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CASE WHEN ? = 'severe' THEN CURRENT_TIMESTAMP ELSE NULL END)
            """, (
                finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""),
                finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""),
                finding.get("severity", "info"), story_key, new_hash, finding.get("evidence_status", "snippet_only"),
                finding.get("severity", "info"),
            ))
            finding.update({"id": cursor.lastrowid, "is_new": True, "is_updated": False, "became_severe": finding.get("severity") == "severe"})
        else:
            nid, ohash, osev, fsa, oasa, lnot = exist
            chg = ohash != new_hash
            bsev = osev != "severe" and finding.get("severity") == "severe"
            nref = bool(finding.get("severity") == "severe" and (bsev or chg))
            cursor.execute("""
                UPDATE news_cache SET headline=?, url=?, snippet=?, source=?, source_query=?, keywords_matched=?, severity=?, content_hash=?, last_seen_at=CURRENT_TIMESTAMP, fetched_at=CURRENT_TIMESTAMP, evidence_status=?, alert_seen_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE alert_seen_at END WHERE id=?
            """, (
                finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""),
                finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""),
                finding.get("severity", "info"), new_hash, finding.get("evidence_status", "snippet_only"),
                1 if nref else 0, nid
            ))
            finding.update({"id": nid, "is_new": False, "is_updated": chg, "became_severe": bsev, "first_seen_at": fsa, "legacy_notified": bool(lnot)})

        cursor.execute("SELECT first_seen_at, alert_seen_at FROM news_cache WHERE id = ?", (finding["id"],))
        ts = cursor.fetchone()
        if ts:
            finding["first_seen_at"], finding["alert_seen_at"] = ts
        conn.commit()
        conn.close()

    finding["needs_crisis_evaluation"] = bool(
        finding.get("severity") == "severe"
        and not finding.get("legacy_notified", False)
        and (finding.get("is_new") or finding.get("became_severe") or finding.get("is_updated"))
    )
    return finding


def monitor_news():
    log.info("AGENCY: Running news monitor scan...")
    query_specs = build_monitor_queries()
    all_findings = []
    for spec in query_specs:
        query = spec["query"]
        try:
            results = list(DDGS().text(query, max_results=AGENCY_CONFIG["news_results_per_query"], timelimit="d"))
        except Exception as e:
            log.warning(f"Monitor query '{query}' failed: {e}")
            continue
        for res in results:
            headline, snippet, url = res.get("title", "") or "", res.get("body", "") or "", res.get("href", "") or ""
            comb = f"{headline} {snippet}"
            matched = [kw for kw in GILES_NEWS_KEYWORDS if term_in_text(kw, comb)]
            severity = classify_severity(matched, comb)
            finding = {
                "headline": headline, "url": url, "snippet": snippet, "keywords": ",".join(matched),
                "severity": severity, "source": "news_monitor", "source_query": spec["source"],
                "evidence_status": "snippet_only",
            }
            if severity == "severe" and url:
                txt = get_webpage_content(url)
                if txt and not txt.startswith("["):
                    finding.update({"evidence_status": "article_fetched", "match_text": f"{comb} {txt[:2000]}"})
                else:
                    finding["match_text"] = comb
            else:
                finding["match_text"] = comb
            try:
                all_findings.append(upsert_news_finding(finding))
            except Exception as e:
                log.warning(f"Failed to store finding '{headline}': {e}")

    log.info(f"AGENCY: News monitor complete. {sum(1 for f in all_findings if f.get('is_new'))} new.")
    log_agent_decision("news_monitor", f"Scanned {len(query_specs)} queries", f"Stored {len(all_findings)} items", "complete")

    ev_ids = set()
    for finding in all_findings:
        nid = finding.get("id")
        if not nid or nid in ev_ids or not finding.get("needs_crisis_evaluation"):
            continue
        ev_ids.add(nid)
        try:
            check_crisis_matches(finding)
        except Exception:
            pass


def check_crisis_matches(finding):
    profiles = get_all_regular_profiles()
    if not profiles:
        return
    news_id = int(finding["id"])
    match_text = finding.get("match_text") or f"{finding.get('headline', '')} {finding.get('snippet', '')}"
    try:
        first_seen = datetime.fromisoformat(str(finding.get("alert_seen_at") or finding.get("first_seen_at"))) if finding.get("alert_seen_at") or finding.get("first_seen_at") else utc_now()
    except ValueError:
        first_seen = utc_now()

    for cid, uid, uname, loc, tops in profiles:
        mo = match_profile_to_text(loc, tops, match_text)
        if not mo:
            continue
        cid_int, uid_int = int(cid), int(uid)

        if safe_check_shared_notification(finding.get("story_key"), cid_int, uid_int):
            continue
        if has_news_notification(news_id, cid_int, uid_int):
            continue

        last_seen = get_last_seen(cid_int, uid_int)
        if last_seen and (last_seen >= first_seen or last_seen >= utc_now() - timedelta(minutes=AGENCY_CONFIG["crisis_recent_activity_minutes"])):
            continue

        reason = f"crisis:{news_id}"
        if not acquire_proactive_slot(cid_int, uid_int, reason, AGENCY_CONFIG["crisis_repeat_guard_hours"]):
            continue

        dname = uname or "a regular"
        msg = generate_crisis_checkin(dname, mo, finding.get("headline", ""), finding.get("snippet", ""), finding.get("evidence_status", "snippet_only"))
        if not msg or not speak_to_room(cid_int, msg):
            release_proactive_slot(cid_int, uid_int, reason)
            continue

        commit_proactive_slot(cid_int, uid_int, reason)
        record_news_notification(news_id, cid_int, uid_int, "crisis", msg)
        safe_record_shared_notification(finding.get("story_key"), cid_int, uid_int, "Giles")
        log_proactive_message(cid_int, uid_int, uname, reason, msg)
        append_history(cid_int, "assistant", msg)
        safe_append_bar_event(cid_int, "Giles", "crisis_checkin", f"Crisis check-in sent to {dname}. {finding.get('headline', '')}")


def check_regulars():
    if not AGENCY_ENABLED:
        return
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
        except Exception:
            return

    if not inactives:
        return

    sent, cd_hrs = 0, get_dynamic_cooldown_hours()
    for cid, uid, uname, lseen, loc, tops in inactives:
        if sent >= AGENCY_CONFIG["max_proactive_messages_per_check"]:
            break
        cid_int, uid_int = int(cid), int(uid)
        try:
            lseen_dt = datetime.fromisoformat(str(lseen))
        except ValueError:
            lseen_dt = utc_now()

        rel_news = get_relevant_unnotified_severe_news(cid_int, uid_int, loc, tops, 6.0, 5, lseen_dt)
        rel_news = [item for item in rel_news if not safe_check_shared_notification(item.get("story_key"), cid_int, uid_int)]
        if not rel_news:
            continue

        reason = "severe_news"
        if not acquire_proactive_slot(cid_int, uid_int, reason, cd_hrs):
            continue

        dname = uname or "a regular"
        haway = max(0, int((utc_now() - lseen_dt).total_seconds() / 3600))
        ntxt = "\n".join(f"- [{i['matched_on']}] {i['headline']}: {i['snippet'][:200]}" for i in rel_news)
        msg = generate_proactive_checkin(dname, haway, ntxt)
        if not msg or not speak_to_room(cid_int, msg):
            release_proactive_slot(cid_int, uid_int, reason)
            continue

        commit_proactive_slot(cid_int, uid_int, reason)
        record_news_notifications([i["id"] for i in rel_news], cid_int, uid_int, "routine", msg)
        for i in rel_news:
            safe_record_shared_notification(i.get("story_key"), cid_int, uid_int, "Giles")

        log_proactive_message(cid_int, uid_int, uname, reason, msg)
        append_history(cid_int, "assistant", msg)
        safe_append_bar_event(cid_int, "Giles", "agency_checkin", f"Proactive check-in to {dname}.")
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
            conn.close()
        except Exception:
            return

    base, vmax, thr = AGENCY_CONFIG["proactive_cooldown_hours_base"], AGENCY_CONFIG["proactive_cooldown_hours_max"], AGENCY_CONFIG["proactive_spam_threshold_per_day"]
    cur = get_dynamic_cooldown_hours()
    new_cd, note = cur, None
    if p_cnt > thr:
        new_cd, note = min(cur * 1.5, vmax), f"Spam detected. Raised {cur:.1f}h -> {min(cur * 1.5, vmax):.1f}h"
    elif cur > base:
        new_cd = max(base, cur * 0.75)
        if abs(new_cd - cur) > 0.05:
            note = f"Activity normal. Decayed {cur:.1f}h -> {new_cd:.1f}h"
    if note:
        set_agent_setting("proactive_cooldown_hours", str(new_cd))
        log_agent_decision("internal_audit", f"{p_cnt} msgs", note, "adjusted")


def start_agency_scheduler():
    if not AGENCY_ENABLED:
        return None
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(monitor_news, IntervalTrigger(minutes=AGENCY_CONFIG["news_monitor_interval_minutes"]), id="monitor_news", replace_existing=True)
    scheduler.add_job(check_regulars, IntervalTrigger(minutes=AGENCY_CONFIG["regular_check_interval_minutes"]), id="check_regulars", replace_existing=True)
    scheduler.add_job(internal_audit, IntervalTrigger(hours=AGENCY_CONFIG["audit_interval_hours"]), id="internal_audit", replace_existing=True)
    scheduler.start()
    return scheduler


# ============================================================
# MESSAGE HANDLER
# ============================================================

def handle_message(
    chat_id,
    user_name,
    text,
    is_bot=False,
    from_id=None,
    photo_bytes=None,
    photo_mime_type="image/jpeg",
    image_attached=False,
    image_error=None,
):
    room_lock = get_chat_lock(chat_id)

    with room_lock:
        clean_text = (text or "").strip()
        if not clean_text and not image_attached:
            return

        lowered_text = clean_text.lower()

        is_persona_traffic = (
            is_bot
            or (from_id is not None and from_id in KNOWN_BOT_IDS)
            or lowered_text.strip().startswith(PERSONA_PREFIXES)
        )

        if not is_persona_traffic and from_id is not None:
            if lowered_text.startswith("/setlocation"):
                parts = clean_text.split(maxsplit=1)
                if len(parts) >= 2 and set_regular_location(chat_id, from_id, user_name, parts[1]):
                    send_telegram(chat_id, f"{OUTPUT_PREFIX}Noted. {user_name or 'You'} -> {parts[1].strip()}. I'll keep half an eye on the wire for it.")
                return
            if lowered_text.startswith("/clearlocation"):
                if set_regular_location(chat_id, from_id, user_name, None):
                    send_telegram(chat_id, f"{OUTPUT_PREFIX}Location cleared.")
                return
            if lowered_text.startswith("/settopics"):
                parts = clean_text.split(maxsplit=1)
                if len(parts) >= 2 and set_regular_topics(chat_id, from_id, user_name, parts[1]):
                    send_telegram(chat_id, f"{OUTPUT_PREFIX}Noted. I'll flag anything relevant to: {parts[1].strip()}.")
                return
            if lowered_text.startswith("/cleartopics"):
                if set_regular_topics(chat_id, from_id, user_name, None):
                    send_telegram(chat_id, f"{OUTPUT_PREFIX}Topics cleared.")
                return

        display_text = clean_text if clean_text else "[photo only]"

        if image_attached:
            stored_user_text = (
                f"{user_name}: [Attached image/photo] {display_text}"
                if user_name
                else f"[Attached image/photo] {display_text}"
            )
        else:
            stored_user_text = f"{user_name}: {display_text}" if user_name else display_text

        incoming_id = append_history(chat_id, "user", stored_user_text)

        if is_persona_traffic:
            return

        mode = determine_trigger_mode(clean_text, image_attached=image_attached)

        if not mode:
            return

        if should_stand_down_for_other_persona(clean_text, mode):
            log.info("Giles stood down because another persona was directly addressed.")
            return

        shared_event = display_text
        if image_attached:
            shared_event = f"[Attached image/photo] {display_text}"

        safe_append_bar_event(
            chat_id,
            user_name or "User",
            "user_seen_by_giles",
            shared_event[:2500],
        )

        if image_error and not photo_bytes:
            reply = (
                "(Giles peers over his spectacles.) Telegram announced an image, but the file "
                f"never reached my table. {image_error}"
            )
            append_history(chat_id, "assistant", reply)
            send_telegram(chat_id, f"{OUTPUT_PREFIX}{reply}")
            safe_append_bar_event(chat_id, "Giles", "assistant", reply)
            return

        if directly_addresses_other_persona(clean_text) and not directly_addresses_giles(clean_text):
            log.info(f"Giles triggered by message addressed to another persona. Waiting {GILES_CHIME_DELAY} seconds.")
            time.sleep(GILES_CHIME_DELAY)

        log.info(
            "Giles triggered in chat %s with mode=%s. Image attached=%s, downloaded=%s",
            chat_id,
            mode,
            image_attached,
            photo_bytes is not None,
        )
        show_typing(chat_id)

        link_intel = process_links(clean_text)
        if link_intel:
            append_history(chat_id, "link_memory", link_intel)
            safe_append_bar_event(
                chat_id,
                "Giles",
                "link_context",
                link_intel[:3000]
            )

        runtime_input = stored_user_text

        if contains_url(clean_text):
            runtime_input += (
                "\n\n[LINK PROVENANCE ORDER]\n"
                "Use only the extracted transcript, metadata, page text, search results, and user-pasted claims actually present. "
                "Do not imply that you watched video footage when only captions or metadata were retrieved."
            )

        if photo_bytes:
            runtime_input += (
                "\n\n[IMAGE NOTE]\n"
                "The current Telegram message contains an attached image. Inspect the pixels directly."
            )

        if link_intel:
            runtime_input += "\n\n" + link_intel

        if mode == "lore":
            lore_word = get_lore_trigger_word(clean_text)
            if lore_word:
                runtime_input += "\n\n[LORE TRIGGER INSTRUCTION]\n" + LORE_TRIGGERS[lore_word]

        runtime_input = trim_runtime_input(runtime_input)

        reply = call_claude(
            chat_id=chat_id,
            runtime_input=runtime_input,
            mode=mode,
            before_id=incoming_id,
            photo_bytes=photo_bytes,
            photo_mime_type=photo_mime_type,
        )

        if reply is None:
            if photo_bytes:
                reply = (
                    "(Giles removes his spectacles.) I received the image bytes, but Claude's "
                    "vision request failed before I could inspect them. Check the Giles service log."
                )
            else:
                reply = "(Giles polished his glasses, muttered something about revisions, and returned to his book.)"
            append_history(chat_id, "assistant", "[declined to engage - technical difficulty]")
        else:
            append_history(chat_id, "assistant", reply)

        send_telegram(chat_id, f"{OUTPUT_PREFIX}{reply}")
        safe_append_bar_event(chat_id, "Giles", "assistant", reply)


# ============================================================
# TELEGRAM POLLING LOOP
# ============================================================

def keep_giles_at_the_table():
    init_db()
    safe_init_bar_shared_db()
    scheduler = start_agency_scheduler()

    log.info(
        "Giles is settled in his corner with Agency. model=%s fallback=%s effort=%s "
        "images=on links=on bare_link_trigger=%s youtube_languages=%s agency=%s",
        MODEL,
        FALLBACK_MODEL or "none",
        GILES_EFFORT,
        GILES_RESPOND_TO_ALL_LINKS,
        ",".join(YOUTUBE_LANGUAGES),
        AGENCY_ENABLED,
    )
    last_update_id = None

    while True:
        params = {"timeout": 10}
        if last_update_id is not None:
            params["offset"] = last_update_id + 1

        try:
            response = requests.get(
                GET_UPDATES_URL,
                params=params,
                timeout=15
            )
            response.raise_for_status()
            data = response.json()

            if not data.get("ok", False):
                log.warning(f"Telegram returned non-ok response: {data}")
                time.sleep(2)
                continue

            for item in data.get("result", []):
                last_update_id = item.get("update_id", last_update_id)

                message = item.get("message")
                if not message:
                    continue

                text = message.get("text") or message.get("caption") or ""

                chat = message.get("chat", {})
                chat_id = chat.get("id")
                if chat_id is None:
                    continue

                from_user = message.get("from", {})
                user_name = from_user.get("first_name", "Regular")
                is_bot = bool(from_user.get("is_bot", False))
                from_id = from_user.get("id")

                if not is_bot:
                    record_presence(chat_id, from_id, user_name)

                photo_bytes = None
                photo_mime_type = "image/jpeg"
                image_attached = False
                image_error = None

                if message.get("photo"):
                    image_attached = True
                    highest_res_photo = message["photo"][-1]
                    photo_bytes, detected_mime, image_error = download_telegram_image(
                        highest_res_photo["file_id"],
                        declared_mime_type="image/jpeg",
                    )
                    if detected_mime:
                        photo_mime_type = detected_mime

                else:
                    document = message.get("document") or {}
                    document_mime = document.get("mime_type", "")

                    if document.get("file_id") and document_mime.startswith("image/"):
                        image_attached = True
                        photo_bytes, detected_mime, image_error = download_telegram_image(
                            document["file_id"],
                            declared_mime_type=document_mime,
                        )
                        if detected_mime:
                            photo_mime_type = detected_mime

                if not text and not image_attached:
                    continue

                threading.Thread(
                    target=handle_message,
                    args=(
                        chat_id,
                        user_name,
                        text,
                        is_bot,
                        from_id,
                        photo_bytes,
                        photo_mime_type,
                        image_attached,
                        image_error,
                    ),
                    daemon=True,
                ).start()

        except requests.exceptions.RequestException as e:
            log.warning(f"Telegram polling network error: {e}")
            time.sleep(2)

        except Exception as e:
            log.error(f"Unexpected polling loop error: {e}")
            time.sleep(2)

        time.sleep(1)


if __name__ == "__main__":
    keep_giles_at_the_table()
