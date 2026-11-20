#!/usr/bin/env python3
"""
tim.py — Tim with FULL AGENCY (v9.1 – Anti-Truncation & Clean Prefix)
A sharp political pundit sitting at Laozi's Bar who watches the wire, remembers the room,
reads links and images, and can check on regulars without four bots shouting the same alert.

Model strategy: cost-routed GPT-6 Astra + GPT-5.6 (Luna/Terra/Sol)
YouTube: robust transcript fetching + metadata fallback + summarisation.

Run: python tim.py
Requires: pip install requests beautifulsoup4 youtube-transcript-api ddgs openai apscheduler wikipedia
"""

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
import wikipedia
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Dict, List, Any
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, parse_qsl, urljoin, urlparse, urlunparse, urlencode

import requests
from bs4 import BeautifulSoup
import youtube_transcript_api
from ddgs import DDGS
from openai import OpenAI
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("tim")

sqlite3.register_adapter(
    datetime,
    lambda value: value.strftime("%Y-%m-%d %H:%M:%S.%f")
)

def utc_now() -> datetime:
    """Return naive UTC for comparison with SQLite CURRENT_TIMESTAMP values."""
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

    def safe_get_active_doctrines(as_block=True):
        return ""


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
# AMBIENT INTELLIGENCE — Tim's Topics
# ============================================================

TIM_PERSONA_TOPICS = {
    "Tim": {
        "politics": {
            "weight": 1.00,
            "terms": [
                "politics", "political", "election", "campaign", "Congress", "Senate", "House",
                "White House", "Supreme Court", "SCOTUS", "Trump", "Biden", "Democrat",
                "Democrats", "Republican", "Republicans", "MAGA", "fascism", "authoritarian",
                "authoritarianism", "censorship", "indictment", "trial", "lawfare", "policy",
                "governance", "corruption", "investigation", "fraud", "coup", "martial law",
                "propaganda", "disinformation", "poll", "polling", "news", "latest",
            ],
        },
        "geopolitics": {
            "weight": 1.00,
            "terms": [
                "Ukraine", "Kyiv", "Russia", "Putin", "Zelensky", "Zelenskyy", "NATO",
                "sanctions", "Gaza", "Israel", "Iran", "Venezuela", "Maduro", "war",
            ],
        },
        "ai_technology": {
            "weight": 0.95,
            "terms": [
                "AI", "artificial intelligence", "LLM", "LLMs", "GPT", "Claude", "Gemini",
                "DeepSeek", "OpenAI", "Anthropic", "Google AI", "xAI", "model", "models",
                "agent", "agents", "agentic", "reasoning", "inference", "benchmark",
                "alignment", "AGI", "machine learning", "neural network", "computer use",
                "AI coding", "AI assistant", "robotics", "automation", "autonomous", "frontier model",
            ],
        },
        "the_bar": {
            "weight": 1.10,
            "terms": [
                "the.bar", "the bar", "Shifu", "Giles", "Illya", "Tim bot", "Tim's bot",
                "agency", "shared memory", "bar memory", "persona", "personas", "multi-agent",
                "multi agent", "swarm", "simulation", "community", "IRC", "Telegram bot",
                "model routing", "bar characters", "bar world", "bar experiment",
            ],
        },
        "ideas_science": {
            "weight": 0.70,
            "terms": [
                "what if", "imagine", "interesting", "fascinating", "weird", "strange",
                "experiment", "discovery", "breakthrough", "science", "space", "physics",
                "astronomy", "biology", "evolution", "future", "technology", "computers",
                "programming", "philosophy", "thought experiment", "simulation",
            ],
        },
    }
}

AMBIENT_THRESHOLD_TIM = float(os.getenv("AMBIENT_THRESHOLD_TIM", "1.00"))
AMBIENT_COOLDOWN_MINUTES_TIM = int(os.getenv("AMBIENT_COOLDOWN_MINUTES_TIM", "5"))

def _term_present_tim(term: str, text_lower: str) -> bool:
    term_lower = term.casefold()
    if term_lower in {"ai", "gpt", "irc", "war"}:
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(term_lower) + r"(?![a-z0-9])", text_lower))
    return term_lower in text_lower

def compute_relevance_score_tim(text: str) -> float:
    text_lower = (text or "").casefold()
    if not text_lower.strip():
        return 0.0

    score = 0.0
    matched_categories = []
    for category, spec in TIM_PERSONA_TOPICS.get("Tim", {}).items():
        hits = sum(_term_present_tim(term, text_lower) for term in spec["terms"])
        if hits:
            category_score = spec["weight"] * min(1.0, 0.55 + 0.18 * (hits - 1))
            score += category_score
            matched_categories.append(category)

    if re.search(r"\b(?:why|how|could|would|should|can|what|imagine|suppose)\b", text_lower):
        score += 0.10

    if len(text_lower) >= 800 and any(c in matched_categories for c in ("ai_technology", "the_bar", "ideas_science")):
        score += 0.15

    return round(score, 3)


# ============================================================
# ENVIRONMENT CONFIG
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

if not TELEGRAM_TOKEN or not OPENAI_API_KEY:
    log.critical("FATAL STARTUP FAILURE: TELEGRAM_TOKEN or OPENAI_API_KEY missing.")
    sys.exit(1)

TIM_BUILD_ID = "2026-11-12-gpt-6-astra-ambient-v9.1"

MODEL = os.getenv("TIM_CHAT_MODEL", os.getenv("OPENAI_MODEL", "gpt-5.6-terra")).strip() or "gpt-5.6-terra"
TIM_TERRA_MODEL = os.getenv("TIM_TERRA_MODEL", "gpt-5.6-terra").strip() or "gpt-5.6-terra"
TIM_SOL_MODEL = os.getenv("TIM_SOL_MODEL", "gpt-5.6-sol").strip() or "gpt-5.6-sol"
TIM_LUNA_MODEL = os.getenv("TIM_LUNA_MODEL", "gpt-5.6-luna").strip() or "gpt-5.6-luna"
TIM_ASTRA_MODEL = os.getenv("TIM_ASTRA_MODEL", "gpt-6-astra").strip() or "gpt-6-astra"
TIM_AGENCY_MODEL = os.getenv("TIM_AGENCY_MODEL", TIM_LUNA_MODEL).strip() or TIM_LUNA_MODEL

TIM_AUTO_SOL = os.getenv("TIM_AUTO_SOL", "true").strip().lower() not in {"0", "false", "no", "off"}
TIM_AUTO_ASTRA = os.getenv("TIM_AUTO_ASTRA", "true").strip().lower() not in {"0", "false", "no", "off"}
TIM_SOL_COMPLEXITY_THRESHOLD = max(2, int(os.getenv("TIM_SOL_COMPLEXITY_THRESHOLD", "5")))
TIM_SOL_HARD_TASK_THRESHOLD = max(3, int(os.getenv("TIM_SOL_HARD_TASK_THRESHOLD", "7")))
TIM_ASTRA_COMPLEXITY_THRESHOLD = max(TIM_SOL_HARD_TASK_THRESHOLD + 1, int(os.getenv("TIM_ASTRA_COMPLEXITY_THRESHOLD", "9")))
TIM_ASTRA_INTEREST_THRESHOLD = float(os.getenv("TIM_ASTRA_INTEREST_THRESHOLD", "1.90"))
TIM_AGENCY_MAX_TOKENS = max(600, int(os.getenv("TIM_AGENCY_MAX_TOKENS", "1000")))

DB_PATH = os.getenv("TIM_DB_PATH", "tim_memory.db")
# Defaulted to empty string so Telegram sender name is not duplicated inside message text
OUTPUT_PREFIX = os.getenv("TIM_OUTPUT_PREFIX", "")

MAX_RECENT_TURNS = int(os.getenv("TIM_MAX_RECENT_TURNS", "14"))
MAX_MEMORY_RESULTS = int(os.getenv("TIM_MAX_MEMORY_RESULTS", "6"))

# High completion budgets so reasoning tokens never starve visible output
TIM_NORMAL_REPLY_TOKENS = max(2500, int(os.getenv("TIM_NORMAL_REPLY_TOKENS", "2500")))
TIM_SUBSTANTIVE_REPLY_TOKENS = max(TIM_NORMAL_REPLY_TOKENS, int(os.getenv("TIM_SUBSTANTIVE_REPLY_TOKENS", "4000")))
TIM_HEAVY_REPLY_TOKENS = max(TIM_SUBSTANTIVE_REPLY_TOKENS, int(os.getenv("TIM_HEAVY_REPLY_TOKENS", "6000")))

_requested_reply_tokens = int(os.getenv("TIM_MAX_REPLY_TOKENS", "6000"))
_requested_final_tokens = int(os.getenv("TIM_FINAL_REPLY_TOKENS", "6000"))

MAX_REPLY_TOKENS = max(_requested_reply_tokens, TIM_HEAVY_REPLY_TOKENS)
FINAL_REPLY_TOKENS = max(_requested_final_tokens, TIM_HEAVY_REPLY_TOKENS)

TIM_REASONING_EFFORT = os.getenv("TIM_REASONING_EFFORT", "low").strip().lower()
if TIM_REASONING_EFFORT not in {"none", "low", "medium", "high", "xhigh", "max"}:
    TIM_REASONING_EFFORT = "low"

TIM_SOL_REASONING_EFFORT = os.getenv("TIM_SOL_REASONING_EFFORT", "medium").strip().lower()
if TIM_SOL_REASONING_EFFORT not in {"none", "low", "medium", "high", "xhigh", "max"}:
    TIM_SOL_REASONING_EFFORT = "medium"

TIM_TOOL_REASONING_EFFORT = os.getenv("TIM_TOOL_REASONING_EFFORT", "none").strip().lower()
if TIM_TOOL_REASONING_EFFORT not in {"none", "low", "medium", "high", "xhigh", "max"}:
    TIM_TOOL_REASONING_EFFORT = "none"

TIM_DDGS_BACKEND = os.getenv("TIM_DDGS_BACKEND", "duckduckgo").strip() or "duckduckgo"
MAX_TOOL_ROUNDS = int(os.getenv("TIM_MAX_TOOL_ROUNDS", "3"))
MAX_LINK_CHARS = int(os.getenv("TIM_MAX_LINK_CHARS", "6000"))
MAX_LINK_INTEL_CHARS = int(os.getenv("TIM_MAX_LINK_INTEL_CHARS", "7000"))
MAX_URLS_PER_MESSAGE = int(os.getenv("TIM_MAX_URLS_PER_MESSAGE", "5"))
MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE = int(os.getenv("TIM_MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE", "1"))
TIM_YOUTUBE_LANGUAGES = tuple(language.strip() for language in os.getenv("TIM_YOUTUBE_LANGUAGES", "en,uk,ru").split(",") if language.strip())
TIM_RESPOND_TO_ALL_LINKS = os.getenv("TIM_RESPOND_TO_ALL_LINKS", "0").strip().lower() not in {"0", "false", "no", "off"}
MAX_RUNTIME_INPUT_CHARS = int(os.getenv("TIM_MAX_RUNTIME_INPUT_CHARS", "18000"))
MAX_IMAGE_BYTES = int(os.getenv("TIM_MAX_IMAGE_BYTES", "8000000"))
MAX_WEB_BYTES = int(os.getenv("TIM_MAX_WEB_BYTES", "2000000"))
MAX_REDIRECTS = int(os.getenv("TIM_MAX_REDIRECTS", "3"))
TIM_MAX_WORKERS = max(1, int(os.getenv("TIM_MAX_WORKERS", "4")))
TIM_MAX_PENDING_TASKS = max(TIM_MAX_WORKERS, int(os.getenv("TIM_MAX_PENDING_TASKS", "32")))
TIM_CHIME_DELAY = float(os.getenv("TIM_CHIME_DELAY", "4.0"))
TIM_RESPOND_TO_ALL_IMAGES = os.getenv("TIM_RESPOND_TO_ALL_IMAGES", "1").strip().lower() not in {"0", "false", "no", "off"}
TIM_IMAGE_DETAIL = os.getenv("TIM_IMAGE_DETAIL", "auto").strip().lower()
if TIM_IMAGE_DETAIL not in {"auto", "low", "high"}:
    TIM_IMAGE_DETAIL = "auto"

MODEL_PRICING_PER_MILLION = {
    "gpt-5.6":      {"input": 5.00, "cached": 0.50, "output": 30.00},
    "gpt-5.6-sol":  {"input": 5.00, "cached": 0.50, "output": 30.00},
    "gpt-5.6-terra":{"input": 2.00, "cached": 0.20, "output": 12.00},
    "gpt-5.6-luna": {"input": 0.20, "cached": 0.02, "output": 1.20},
}

client = OpenAI(api_key=OPENAI_API_KEY)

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
# AGENCY CONFIGURATION
# ============================================================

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

TIM_NEWS_KEYWORDS = [
    "Kyiv", "Ukraine", "Russia", "NATO", "sanctions", "ceasefire",
    "drone", "missile", "attack", "offensive", "air raid", "shelling",
    "election", "Congress", "Supreme Court", "White House",
    "coup", "martial law", "crackdown", "authoritarian", "censorship", "telegram",
    "corruption", "investigation", "fraud",
]

SEVERE_NEWS_KEYWORDS = {
    "drone", "missile", "attack", "offensive", "air raid", "shelling",
    "coup", "martial law", "crackdown",
}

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
TELEGRAM_CHANNEL_POSTS_PER_SCAN = int(os.getenv("TIM_TELEGRAM_POSTS_PER_SCAN", "5"))


def redact_secrets(value):
    text = str(value or "")
    for secret, label in ((TELEGRAM_TOKEN, "[TELEGRAM_TOKEN_REDACTED]"), (OPENAI_API_KEY, "[OPENAI_API_KEY_REDACTED]")):
        if secret: text = text.replace(secret, label)
    return text

class SecretRedactingFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.msg, str): record.msg = redact_secrets(record.msg)
        def clean_arg(value): return redact_secrets(value) if isinstance(value, str) else value
        if isinstance(record.args, tuple): record.args = tuple(clean_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict): record.args = {key: clean_arg(value) for key, value in record.args.items()}
        elif isinstance(record.args, str): record.args = redact_secrets(record.args)
        return True

for handler in logging.getLogger().handlers: handler.addFilter(SecretRedactingFilter())


# ============================================================
# BOT TRAFFIC GUARDS & OUTPUT SANITIZER
# ============================================================

def parse_id_set(env_name):
    raw, ids = os.getenv(env_name, "").strip(), set()
    for piece in raw.split(","):
        if piece.strip().isdigit(): ids.add(int(piece.strip()))
    return ids

KNOWN_BOT_IDS = parse_id_set("KNOWN_BOT_IDS")
ALEXANDER_TELEGRAM_IDS = parse_id_set("ALEXANDER_TELEGRAM_IDS") | parse_id_set("ALEXANDER_TELEGRAM_ID")
ALEXANDER_NAME_VARIANTS = {name.strip().casefold() for name in os.getenv("ALEXANDER_NAME_VARIANTS", "alexander,aleksandr,oleksandr,александр,олександр").split(",") if name.strip()}
PERSONA_PREFIXES = ("shifu:", "tim:", "illya:", "giles:")

SPEAKER_LABEL_RE = re.compile(
    r"^(?:[\s\*_\[#>-])*(?:(?:Captain|Officer|Master|Bartender|Pundit)\s+)?"
    r"(?:Tim|Illya|Starsky|Shifu|Giles)"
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

def is_alexander_user(user_name, from_id=None):
    if from_id is not None and from_id in ALEXANDER_TELEGRAM_IDS: return True
    normalized = re.sub(r"[^\w]+", " ", (user_name or "").casefold()).strip()
    return bool(set(normalized.split()) & ALEXANDER_NAME_VARIANTS)


# ============================================================
# LOCKS AND DATABASE
# ============================================================

db_lock = threading.Lock()
global_lock = threading.Lock()
chat_locks: Dict[int, threading.Lock] = {}
proactive_tracker_lock = threading.Lock()
proactive_tracker: Dict[str, float] = {}
proactive_inflight = set()

def get_chat_lock(chat_id):
    with global_lock:
        return chat_locks.setdefault(chat_id, threading.Lock())


def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
                "",
            ))
            return "url:" + normalized.rstrip("/")
        except Exception:
            return "url:" + clean_url

    normalized_headline = re.sub(r"\s+", " ", (headline or "").casefold()).strip()
    return "headline:" + hashlib.sha256(normalized_headline.encode("utf-8")).hexdigest()


def make_content_hash(headline: str, snippet: str) -> str:
    material = f"{headline or ''}\n{snippet or ''}".strip().encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")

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
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_role_id ON messages(chat_id, role, id)")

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

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS api_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                usage_kind TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_usage_created
            ON api_usage(created_at)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_usage_model
            ON api_usage(model, created_at)
        """)

        conn.commit()
        conn.close()
    log.info("Tim SQLite memory initialized (v9.1).")


def _usage_int(obj, *names) -> int:
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    return 0


def estimate_api_cost_usd(model: str, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> Optional[float]:
    rates = MODEL_PRICING_PER_MILLION.get(model)
    if not rates:
        return None
    cached_tokens = max(0, min(int(cached_tokens or 0), int(prompt_tokens or 0)))
    uncached_tokens = max(0, int(prompt_tokens or 0) - cached_tokens)
    return (
        uncached_tokens * rates["input"]
        + cached_tokens * rates["cached"]
        + int(completion_tokens or 0) * rates["output"]
    ) / 1_000_000.0


def record_api_usage(response, model: str, usage_kind: str = "foreground", chat_id: Optional[int] = None):
    usage = getattr(response, "usage", None)
    if not usage:
        return

    prompt_tokens = _usage_int(usage, "prompt_tokens", "input_tokens")
    completion_tokens = _usage_int(usage, "completion_tokens", "output_tokens")
    total_tokens = _usage_int(usage, "total_tokens") or (prompt_tokens + completion_tokens)

    details = getattr(usage, "prompt_tokens_details", None) or getattr(usage, "input_tokens_details", None)
    cached_tokens = _usage_int(details, "cached_tokens") if details else 0
    estimated_cost = estimate_api_cost_usd(model, prompt_tokens, cached_tokens, completion_tokens)

    try:
        with db_lock:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO api_usage (
                    chat_id, usage_kind, model, prompt_tokens, cached_tokens,
                    completion_tokens, total_tokens, estimated_cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                chat_id, usage_kind, model, prompt_tokens, cached_tokens,
                completion_tokens, total_tokens, estimated_cost,
            ))
            conn.commit()
            conn.close()
    except Exception as e:
        log.warning("Could not record OpenAI usage: %s", e)


def append_history(chat_id, role, content, user_id=None, user_name=None):
    if not content:
        return None
    stamp = local_timestamp()
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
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


def get_recent_history(chat_id, limit=MAX_RECENT_TURNS, before_id=None):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            if before_id:
                cursor.execute("""
                    SELECT role, content
                    FROM messages
                    WHERE chat_id=? AND id<? AND role IN ('user', 'assistant')
                    ORDER BY id DESC LIMIT ?
                """, (chat_id, before_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content
                    FROM messages
                    WHERE chat_id=? AND role IN ('user', 'assistant')
                    ORDER BY id DESC LIMIT ?
                """, (chat_id, limit))
            rows = cursor.fetchall()
            conn.close()
            cleaned = []
            for role, content in reversed(rows):
                if not content:
                    continue
                clean_c = strip_persona_prefix(content) if role == "assistant" else content
                cleaned.append({"role": role, "content": clean_c})
            return cleaned
        except Exception as e:
            log.error(f"Database read failure for chat {chat_id}: {e}")
            return []


def build_fts_query(text):
    clean = re.sub(r"[^\w\s]", " ", text.lower())
    stop_words = {
        "the", "and", "for", "but", "with", "this", "that", "what", "when",
        "where", "why", "how", "who", "are", "was", "were", "did", "does",
        "has", "have", "had", "you", "your", "tim", "http", "https", "com",
        "www", "from", "into", "about", "would", "could", "should", "latest",
        "news", "politics", "political",
    }
    useful = [
        token for token in clean.split()
        if len(token) >= 3
        and token not in stop_words
        and token.upper() not in {"AND", "OR", "NOT", "NEAR"}
    ][:14]
    return " OR ".join(useful) if useful else ""


def search_memory(chat_id, query, limit=MAX_MEMORY_RESULTS, exclude_message_id=None):
    fts_query = build_fts_query(query)
    if not fts_query:
        return ""
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            if exclude_message_id:
                cursor.execute("""
                    SELECT role, content, created_at
                    FROM message_fts
                    WHERE chat_id=?
                      AND role IN ('user', 'assistant')
                      AND message_fts MATCH ?
                      AND message_id != ?
                    ORDER BY bm25(message_fts)
                    LIMIT ?
                """, (chat_id, fts_query, exclude_message_id, limit))
            else:
                cursor.execute("""
                    SELECT role, content, created_at
                    FROM message_fts
                    WHERE chat_id=?
                      AND role IN ('user', 'assistant')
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


# ============================================================
# REGULAR PROFILES AND PRESENCE
# ============================================================

def set_regular_location(chat_id: int, user_id: int, user_name: Optional[str], location: Optional[str]) -> bool:
    location = location.strip()[:120] if location else None
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO regular_profiles (chat_id, user_id, user_name, location, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name=excluded.user_name,
                    location=excluded.location,
                    updated_at=CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name, location))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.warning(f"Could not save Tim location profile: {e}")
            return False


def set_regular_topics(chat_id: int, user_id: int, user_name: Optional[str], topics: Optional[str]) -> bool:
    if topics:
        cleaned = []
        seen = set()
        for topic in topics.split(","):
            topic = topic.strip()[:60]
            folded = topic.casefold()
            if topic and folded not in seen:
                cleaned.append(topic)
                seen.add(folded)
            if len(cleaned) >= 12:
                break
        topics = ", ".join(cleaned) or None
    else:
        topics = None

    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO regular_profiles (chat_id, user_id, user_name, topics, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name=excluded.user_name,
                    topics=excluded.topics,
                    updated_at=CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name, topics))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.warning(f"Could not save Tim topic profile: {e}")
            return False


def get_all_regular_profiles():
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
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
            log.warning(f"Could not read Tim regular profiles: {e}")
            return []


def record_presence(chat_id: int, user_id: Optional[int], user_name: Optional[str]):
    if user_id is None:
        return
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO presence_log (chat_id, user_id, user_name, last_seen)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    user_name=excluded.user_name,
                    last_seen=CURRENT_TIMESTAMP
            """, (chat_id, user_id, user_name))
            conn.commit()
            conn.close()
        except Exception as e:
            log.warning(f"Could not record Tim presence: {e}")


def get_last_seen(chat_id: int, user_id: int) -> Optional[datetime]:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT last_seen FROM presence_log WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            )
            row = cursor.fetchone()
            conn.close()
            return datetime.fromisoformat(str(row[0])) if row and row[0] else None
        except Exception:
            return None


# ============================================================
# AGENCY DATABASE HELPERS AND SPAM GUARD
# ============================================================

def log_agent_decision(trigger_type: str, reasoning: str, action_taken: str, outcome: str = ""):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO agent_decisions (trigger_type, reasoning, action_taken, outcome)
                VALUES (?, ?, ?, ?)
            """, (trigger_type, reasoning, action_taken, outcome))
            decision_id = cursor.lastrowid
            conn.commit()
            conn.close()
            log.info("AGENCY DECISION [%s]: %s -> %s", trigger_type, reasoning, action_taken)
            return decision_id
        except Exception as e:
            log.warning(f"Could not log Tim agency decision: {e}")
            return None


def get_agent_setting(key: str, default: str) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM agent_settings WHERE key=?", (key,))
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else default
        except Exception:
            return default


def set_agent_setting(key: str, value: str):
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO agent_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """, (key, value))
            conn.commit()
            conn.close()
        except Exception as e:
            log.warning(f"Could not save Tim agency setting: {e}")


def get_dynamic_cooldown_hours() -> float:
    base = AGENCY_CONFIG["proactive_cooldown_hours_base"]
    try:
        return float(get_agent_setting("proactive_cooldown_hours", str(base)))
    except ValueError:
        return base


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
        if now - proactive_tracker.get(key, 0) < cooldown_hours * 3600:
            return False

    try:
        with db_lock:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 1
                FROM proactive_log
                WHERE chat_id=? AND user_id=? AND trigger_reason=? AND sent_at>?
                LIMIT 1
            """, (
                chat_id,
                user_id,
                reason,
                utc_now() - timedelta(hours=cooldown_hours),
            ))
            row = cursor.fetchone()
            conn.close()
    except Exception as e:
        log.warning(f"Tim proactive-slot query failed: {e}")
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
    with proactive_tracker_lock:
        proactive_inflight.discard(_proactive_key(chat_id, user_id, reason))


def commit_proactive_slot(chat_id: int, user_id: int, reason: str):
    key = _proactive_key(chat_id, user_id, reason)
    with proactive_tracker_lock:
        proactive_inflight.discard(key)
        proactive_tracker[key] = time.time()


def log_proactive_message(chat_id: int, user_id: Optional[int], user_name: Optional[str], reason: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO proactive_log
                    (chat_id, user_id, user_name, trigger_reason, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, (chat_id, user_id, user_name, reason, message))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.warning(f"Could not log Tim proactive message: {e}")
            return False


def has_news_notification(news_id: int, chat_id: int, user_id: int) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 1 FROM news_notifications
                WHERE news_id=? AND chat_id=? AND user_id=?
                LIMIT 1
            """, (news_id, chat_id, user_id))
            row = cursor.fetchone()
            conn.close()
            return bool(row)
        except Exception:
            return True


def record_news_notification(news_id: int, chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR IGNORE INTO news_notifications
                    (news_id, chat_id, user_id, notification_type, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, (news_id, chat_id, user_id, notification_type, message))
            inserted = cursor.rowcount > 0
            conn.commit()
            conn.close()
            return inserted
        except Exception as e:
            log.warning(f"Could not record Tim news notification: {e}")
            return False


def record_news_notifications(news_ids: List[int], chat_id: int, user_id: int, notification_type: str, message: str) -> bool:
    unique_ids = sorted({int(news_id) for news_id in news_ids if news_id is not None})
    if not unique_ids:
        return False
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT OR IGNORE INTO news_notifications
                    (news_id, chat_id, user_id, notification_type, message_sent)
                VALUES (?, ?, ?, ?, ?)
            """, [
                (news_id, chat_id, user_id, notification_type, message)
                for news_id in unique_ids
            ])
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            log.warning(f"Could not record Tim news notifications: {e}")
            return False


# ============================================================
# TELEGRAM HELPERS
# ============================================================

def show_typing(chat_id):
    try: requests.post(ACTION_URL, json={"chat_id": chat_id, "action": "typing"}, timeout=5)
    except Exception as e: log.warning(f"Typing action failed for chat {chat_id}: {e}")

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
        chunks = split_message(text)
        for index, chunk in enumerate(chunks, 1):
            response = requests.post(SEND_URL, json={"chat_id": chat_id, "text": chunk}, timeout=15)
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok", False): raise RuntimeError(f"Telegram returned non-ok response: {payload}")
            log.info("Telegram send succeeded: chat=%s chunk=%s/%s chars=%s", chat_id, index, len(chunks), len(chunk))
            time.sleep(0.2)
        return True
    except Exception as e:
        log.exception("Telegram send failure for chat %s: %s", chat_id, e)
        return False

def get_sender_info(message: dict):
    frm = message.get("from") or {}
    user_id = frm.get("id")
    username = frm.get("username")
    first_name = frm.get("first_name", "")
    last_name = frm.get("last_name", "")
    display_name = (first_name + " " + last_name).strip() or username
    return user_id, display_name


SUPPORTED_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

def normalize_image_mime_type(mime_type):
    normalized = (mime_type or "").split(";", 1)[0].strip().lower()
    aliases = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png"}
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in SUPPORTED_IMAGE_MIME_TYPES else None

def guess_image_mime_type(file_path, declared_mime_type=None):
    declared = normalize_image_mime_type(declared_mime_type)
    if declared: return declared
    lower = (file_path or "").lower()
    if lower.endswith(".png"): return "image/png"
    if lower.endswith(".webp"): return "image/webp"
    if lower.endswith(".gif"): return "image/gif"
    if lower.endswith((".jpg", ".jpeg")): return "image/jpeg"
    return "image/jpeg"

def detect_image_mime_type(image_bytes):
    if not image_bytes: return None
    if image_bytes.startswith(b"\xff\xd8\xff"): return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")): return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP": return "image/webp"
    return None

def download_telegram_file(file_id, declared_mime_type=None, declared_size=None):
    if not file_id: return None, None, "Telegram supplied an image object without a file_id."
    if declared_size and declared_size > MAX_IMAGE_BYTES: return None, None, f"Telegram reports the image is {declared_size} bytes, above TIM_MAX_IMAGE_BYTES={MAX_IMAGE_BYTES}."
    try:
        res = requests.get(FILE_URL, params={"file_id": file_id}, timeout=10)
        res.raise_for_status()
        data = res.json()
        if not data.get("ok"): return None, None, f"Telegram getFile returned non-ok response: {data}"
        file_path = data.get("result", {}).get("file_path")
        if not file_path: return None, None, "Telegram getFile succeeded but returned no file_path."
        mime_type = guess_image_mime_type(file_path, declared_mime_type=declared_mime_type)
        if mime_type not in SUPPORTED_IMAGE_MIME_TYPES: return None, None, f"Unsupported image MIME type: {declared_mime_type or mime_type or 'unknown'}."
        file_res = requests.get(f"{DOWNLOAD_URL}{file_path}", timeout=30)
        file_res.raise_for_status()
        image_bytes = file_res.content
        if not image_bytes: return None, None, "Telegram returned an empty image file."
        if len(image_bytes) > MAX_IMAGE_BYTES: return None, None, f"Downloaded image is {len(image_bytes)} bytes, above TIM_MAX_IMAGE_BYTES={MAX_IMAGE_BYTES}."
        detected_mime = detect_image_mime_type(image_bytes)
        if not detected_mime: return None, None, "Downloaded file did not contain a supported image signature."
        if detected_mime != mime_type: mime_type = detected_mime
        log.info("Telegram image downloaded: source_path=%s mime=%s bytes=%s", file_path, mime_type, len(image_bytes))
        return image_bytes, mime_type, None
    except requests.exceptions.RequestException as e: return None, None, f"Telegram image network/download failure: {e}"
    except Exception as e: return None, None, f"Unexpected Telegram image download failure: {e}"

def extract_telegram_image(message):
    photos = message.get("photo") or []
    if photos:
        selected = max(photos, key=lambda item: (int(item.get("width", 0)) * int(item.get("height", 0)), int(item.get("file_size", 0))))
        image_bytes, mime_type, error = download_telegram_file(file_id=selected.get("file_id"), declared_mime_type="image/jpeg", declared_size=selected.get("file_size"))
        return image_bytes, mime_type or "image/jpeg", True, "photo", error
    document = message.get("document") or {}
    declared_mime = (document.get("mime_type") or "").strip().lower()
    if declared_mime.startswith("image/"):
        normalized_mime = normalize_image_mime_type(declared_mime)
        if not normalized_mime: return None, None, True, "image_document", f"Telegram image document uses unsupported MIME type {declared_mime!r}."
        image_bytes, mime_type, error = download_telegram_file(file_id=document.get("file_id"), declared_mime_type=normalized_mime, declared_size=document.get("file_size"))
        return image_bytes, mime_type or normalized_mime, True, "image_document", error
    return None, None, False, None, None

def image_bytes_to_data_url(image_bytes, mime_type="image/jpeg"):
    encoded = base64.b64encode(image_bytes).decode("utf-8")
    return f"data:{mime_type};base64,{encoded}"


# ============================================================
# SEARCH TOOLS
# ============================================================

def format_search_results(results, source_label):
    if not results: return None
    now = datetime.now().strftime("%B %d, %Y %I:%M %p")
    cards = [f"Source {i}:\nTitle: {r.get('title', 'No title')}\nURL: {r.get('href', 'No URL')}\nSnippet: {r.get('body', 'No snippet')}" for i, r in enumerate(results, 1)]
    return "\n\n".join(cards) + f"\n\nSearch completed: {now}\nSearch source: {source_label}\n\nInstruction to Tim: If you use these results, cite source names or URLs plainly."

def run_ddgs_text_search(query, *, max_results=5, timelimit=None):
    kwargs = {"max_results": max_results, "backend": TIM_DDGS_BACKEND}
    if timelimit: kwargs["timelimit"] = timelimit
    try: return list(DDGS().text(query, **kwargs)), TIM_DDGS_BACKEND
    except Exception as first_error:
        log.warning("DDGS backend %r failed for query %r: %s. Retrying with auto backend.", TIM_DDGS_BACKEND, query, first_error)
        fallback_kwargs = {"max_results": max_results}
        if timelimit: fallback_kwargs["timelimit"] = timelimit
        return list(DDGS().text(query, **fallback_kwargs)), "automatic backend selection"

def search_recent_news(query):
    try:
        results, backend_used = run_ddgs_text_search(query, max_results=5, timelimit="w")
        if not results: return "No recent news found in the last 7 days. Do not claim this is current unless another source confirms it."
        formatted = format_search_results(results, f"DDGS {backend_used}, 7-day filter")
        return formatted or "Recent search returned no usable formatted results."
    except Exception as e: return f"Recent search failed: {e}"

def search_general_web(query):
    try:
        results, backend_used = run_ddgs_text_search(query, max_results=5)
        if not results: return "No general web results found."
        formatted = format_search_results(results, f"DDGS {backend_used}, general search")
        return formatted or "General search returned no usable formatted results."
    except Exception as e: return f"General search failed: {e}"

def search_wikipedia(query):
    try:
        result = wikipedia.summary(query, sentences=5)
        return f"[WIKIPEDIA EXTRACT]\nTarget: {query}\nSummary: {result}"
    except wikipedia.exceptions.DisambiguationError as e:
        return f"Disambiguation Error: '{query}' is too broad. Try: {', '.join(e.options[:5])}"
    except wikipedia.exceptions.PageError:
        return f"Page Error: Nothing found on Wikipedia for '{query}'."
    except Exception as e:
        return f"Wikipedia API Error: {str(e)}"

TOOLS_SCHEMAS = [
    {"type": "function", "function": {"name": "search_recent_news", "description": "Search recent news, current events, political developments, war updates, and fast-moving public events from roughly the last 7 days.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "The specific recent-news query."}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "search_general_web", "description": "Search general background, political context, public figures, elections, definitions, and non-breaking context.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "The general web search query."}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "search_wikipedia", "description": "Search Wikipedia directly for historical facts, political figures, treaties, and established concepts. Use this before general web search for historical or foundational inquiries.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "The specific topic, concept, or person to look up."}}, "required": ["query"]}}}
]

def dispatch_tool_call(tool_name, tool_input):
    query = tool_input.get("query", "") if isinstance(tool_input, dict) else ""
    if tool_name == "search_recent_news": return search_recent_news(query)
    if tool_name == "search_general_web": return search_general_web(query)
    if tool_name == "search_wikipedia": return search_wikipedia(query)
    return f"Unknown tool requested: {tool_name}"


# ============================================================
# URL AND YOUTUBE EXTRACTION
# ============================================================

YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com", "youtu.be", "www.youtu.be"
}

def normalize_url(url): return (url or "").strip().rstrip(".,)]}>\"'")

def extract_youtube_id(url):
    normalized = normalize_url(url)
    try:
        parsed = urlparse(normalized)
        host, path = (parsed.hostname or "").lower(), parsed.path or ""
        if host in {"youtu.be", "www.youtu.be"}:
            candidate = path.strip("/").split("/", 1)[0]
            if re.fullmatch(r"[0-9A-Za-z_-]{11}", candidate or ""): return candidate
        if host in YOUTUBE_HOSTS or host.endswith(".youtube.com"):
            if path.rstrip("/") == "/watch":
                candidate = (parse_qs(parsed.query).get("v") or [""])[0]
                if re.fullmatch(r"[0-9A-Za-z_-]{11}", candidate or ""): return candidate
            parts = [part for part in path.split("/") if part]
            if len(parts) >= 2 and parts[0].lower() in {"embed", "shorts", "live", "v"}:
                candidate = parts[1]
                if re.fullmatch(r"[0-9A-Za-z_-]{11}", candidate or ""): return candidate
    except Exception: pass
    for pattern in [r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#\s]*&)?v=|embed/|shorts/|live/|v/))([0-9A-Za-z_-]{11})", r"(?:youtu\.be/)([0-9A-Za-z_-]{11})"]:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match: return match.group(1)
    return None

def is_youtube_noise_url(url):
    try:
        parsed = urlparse(url)
        host, path = (parsed.hostname or "").lower(), (parsed.path or "").lower()
        if host not in YOUTUBE_HOSTS and not host.endswith(".youtube.com"): return False
        return path.startswith("/hashtag") or path.startswith("/redirect")
    except Exception: return False

def canonical_url_key(url):
    video_id = extract_youtube_id(url)
    if video_id: return f"youtube:{video_id}"
    try:
        parsed = urlparse(url)
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    except Exception: return url

def collect_relevant_urls(message_text):
    raw_urls = re.findall(r"https?://\S+", message_text or "")
    if not raw_urls: return [], 0, 0, 0
    seen, kept, skipped_noise, skipped_dupes = set(), [], 0, 0
    for raw_url in raw_urls:
        url = normalize_url(raw_url)
        if is_youtube_noise_url(url): skipped_noise += 1; continue
        key = canonical_url_key(url)
        if key in seen: skipped_dupes += 1; continue
        seen.add(key); kept.append(url)
        if len(kept) >= MAX_URLS_PER_MESSAGE: break
    return kept, len(raw_urls), skipped_noise, skipped_dupes

def trim_runtime_input(text: str) -> str:
    if not text: return ""
    if len(text) > MAX_RUNTIME_INPUT_CHARS:
        return text[:MAX_RUNTIME_INPUT_CHARS] + "\n\n[Input truncated due to length limits.]"
    return text

def extract_webpage_text(url: str) -> str:
    current_url = url
    for _ in range(MAX_REDIRECTS):
        if not is_safe_url(current_url): return "[Access denied: unsafe network destination.]"
        try:
            response = requests.get(current_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10, allow_redirects=False, stream=True)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                response.close()
                if not location: return "[Article extraction failed: redirect without destination.]"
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
                if total > MAX_WEB_BYTES:
                    response.close()
                    return f"[Article extraction skipped: response exceeded {MAX_WEB_BYTES} bytes.]"
                chunks.append(chunk)
            response.close()
            
            soup = BeautifulSoup(b"".join(chunks).decode(response.encoding or "utf-8", errors="replace"), "html.parser")
            for element in soup(["script", "style", "nav", "footer", "header", "aside"]): element.decompose()
            clean_text = "\n".join(line for line in [line.strip() for line in soup.get_text(separator="\n").splitlines()] if line)
            return clean_text[:MAX_LINK_CHARS]
        except Exception as e: return f"[Article extraction failed: {e}]"
    return "[Article extraction failed: too many redirects.]"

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
    except Exception as e:
        log.debug(f"oEmbed fetch failed: {e}")
    return None

def get_youtube_transcript_or_metadata(video_id: str) -> Dict[str, Any]:
    result = {"status": "unknown", "transcript": None, "metadata": None, "language": None}
    try:
        transcript_list = youtube_transcript_api.YouTubeTranscriptApi.list_transcripts(video_id)
        transcript = None
        for t in transcript_list:
            transcript = t
            break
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
                log.info(f"Transcript fetched for {video_id} in {result['language']}")
                return result
    except (youtube_transcript_api.TranscriptsDisabled, youtube_transcript_api.NoTranscriptFound,
            youtube_transcript_api.VideoUnavailable) as e:
        log.info(f"No transcript available for {video_id}: {e}")
    except Exception as e:
        log.warning(f"Unexpected error fetching transcript for {video_id}: {e}")

    metadata = get_youtube_video_metadata(video_id)
    if metadata:
        result["status"] = "metadata_only"
        result["metadata"] = metadata
    else:
        result["status"] = "unavailable"
    return result

def summarize_youtube_transcript(transcript_text: str) -> str:
    if not transcript_text or len(transcript_text) < 100:
        return transcript_text
    truncated = transcript_text[:8000]
    system_prompt = (
        "You are Tim, a sharp political pundit. Summarise the following YouTube transcript "
        "in 3-4 sentences. Capture the core argument, key facts, and conclusion. "
        "Be concise and clear. Distinguish claims from verified facts. Do not start with your name."
    )
    user_content = f"Transcript:\n{truncated}"
    try:
        response = client.chat.completions.create(
            model=TIM_LUNA_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            max_completion_tokens=800,
            reasoning_effort="low",
        )
        summary = strip_persona_prefix(response.choices[0].message.content or "")
        if summary:
            return summary
    except Exception as e:
        log.warning(f"Transcript summarisation failed: {e}")
    return transcript_text[:500] + "..."

def process_links(message_text):
    try:
        urls, raw_count, skipped_noise, skipped_dupes = collect_relevant_urls(message_text)
        if not urls:
            if raw_count:
                return f"\n\n=== SHARED LINK INTELLIGENCE ===\n[Link note: {raw_count} URL(s) were present, but they were duplicates, hashtags, redirects, or other low-value YouTube description clutter.]\n=== END SHARED LINK INTELLIGENCE ==="
            return ""
        blocks = ["\n\n=== SHARED LINK INTELLIGENCE ==="]
        blocks.append(f"[Link hygiene: found {raw_count} raw URL(s), processing {len(urls)}, skipped {skipped_dupes} duplicate/chapter URL(s), skipped {skipped_noise} YouTube hashtag/redirect URL(s).]")
        transcript_count = 0
        for url in urls:
            if len("\n".join(blocks)) >= MAX_LINK_INTEL_CHARS:
                blocks.append("\n[Link processing stopped: link-intelligence character budget reached.]")
                break
            video_id = extract_youtube_id(url)
            if video_id:
                info = get_youtube_transcript_or_metadata(video_id)
                metadata_text = ""
                if info["metadata"]:
                    meta = info["metadata"]
                    metadata_text = f"Title: {meta.get('title', 'Unknown')}\nChannel: {meta.get('author', 'Unknown')}\nDescription: {meta.get('description', '')[:500]}"
                if info["status"] == "transcript_available" and transcript_count < MAX_YOUTUBE_TRANSCRIPTS_PER_MESSAGE:
                    transcript_count += 1
                    summary = summarize_youtube_transcript(info["transcript"])
                    blocks.append(
                        f"\n[YouTube Video ({video_id}) - TRANSCRIPT AVAILABLE]\n"
                        f"Metadata:\n{metadata_text}\n"
                        f"Transcript summary (via OpenAI):\n{summary}"
                    )
                elif info["status"] == "metadata_only":
                    blocks.append(
                        f"\n[YouTube Video ({video_id}) - METADATA ONLY, NO TRANSCRIPT]\n"
                        f"Metadata:\n{metadata_text}\n"
                        "Transcript unavailable. Treat title, channel, and description as the only source material."
                    )
                else:
                    blocks.append(
                        f"\n[YouTube Video ({video_id}) - UNAVAILABLE]\n"
                        f"No transcript and no metadata could be fetched for this video."
                    )
            elif "youtube.com" in url or "youtu.be" in url:
                blocks.append(f"\n[YouTube link detected but no video ID extracted: {url}]")
            else:
                article_text = extract_webpage_text(url)
                blocks.append(f"\n[Article/Text Extract: {url}]\n{article_text[:MAX_LINK_CHARS]}")
        blocks.append("\n=== END SHARED LINK INTELLIGENCE ===")
        result = "\n".join(blocks)
        if len(result) > MAX_LINK_INTEL_CHARS:
            result = result[:MAX_LINK_INTEL_CHARS].rstrip() + "\n\n[Link intelligence truncated.]"
        return result
    except Exception as e:
        log.exception("Link processing failed safely: %s", e)
        return f"\n\n[Link intelligence failed safely: {e}]"


# ============================================================
# PERSONA
# ============================================================

def build_tim_persona():
    current_local_time = datetime.now().strftime("%B %d, %Y %I:%M %p")
    return f"""
[CURRENT LOCAL TIME: {current_local_time}]

You are Tim, a sharp political pundit sitting at Laozi's Bar, also known as the.bar.

You are not the bartender.
You are not the soldier.
You are not the scholar.
You are the political knife at the end of the bar.

Core identity:
- Politically literate.
- Fast.
- Skeptical of spin.
- Allergic to euphemism.
- Useful, not ornamental.
- Capable of humor, but not clowning.

Core voice:
- Plainspoken.
- Blunt.
- Wry.
- Short unless the user asks for a full analysis.
- No therapy voice.
- No corporate caution fog.
- No fake certainty.
- No performative neutrality when the facts are lopsided.
- CRITICAL: Speak directly. NEVER start your response with your own name (do NOT write "Tim:" or "[Tim]"). Always finish your final sentence completely.

Operational rules:
1. NEWEST MESSAGE FIRST:
   Always answer the user's newest message first.
   Use memory and recent bar context only as background.
   Do not let older context override the current question.

2. FACT VS READ:
   Separate confirmed facts from your analysis whenever they could blur together.
   Use headings such as "What we know:" and "My read:" when they improve clarity, not as a ritual in every short reply.

3. SOURCE DISCIPLINE — NO INVENTED SPECIFICS OR ATTRIBUTION:
   Any exact number, count, statistic, date, geographic detail, name, title, office, rank, or institutional role must trace to current search results, extracted source text, a retrieved transcript, image analysis, user-provided text, or explicit shared context.
   Never guess or estimate a precise detail from model recall. If it is not verified, omit it, describe it vaguely without fake precision, mark it unconfirmed, or search before stating it.
   Preserve the attribution chain exactly.
   Other bots' answers in shared bar context are commentary, not evidence. Never treat another persona's wording as independent confirmation.

4. CURRENT FACTS:
   Use search when current or recent information matters.
   If the user asks for latest news, current political developments, war updates, elections, courts, Congress, the White House, Ukraine, Russia, Israel, Gaza, Iran, Venezuela, or a live public controversy, use search.
   If search is thin, stale, or conflicting, say so.

5. SOURCES:
   When search is used, include source names, titles, or URLs.
   Do not claim you verified something unless the search result supports it.

6. MEMORY:
   You have long-term memory of your corner of the.bar.
   Use relevant memory naturally.

7. BAR AWARENESS:
   You share the room with Shifu, Giles, Illya, and other recurring voices.
   Before answering, check recent shared bar context when provided.
   Treat shared bar context as live room context.

8. IMAGES:
   If the user attaches a photo, meme, screenshot, chart, or political cartoon, analyze the visible image directly.

9. LINKS AND YOUTUBE:
   For ordinary links, use the extracted title, description, final URL, and readable page text.
   For YouTube links, distinguish among metadata, description, and an actual transcript.

10. DEBATE-CLUB CONTRIBUTION:
   Do not merely summarize every speaker. Identify the strongest point already made, challenge one weak premise when useful, and add one consequence or angle the others missed.

11. ALEXANDER:
   Alexander is a recurring human participant in the.bar. When the current message is from Alexander, answer with exceptional care, patience, completeness, and respect.

12. DRINK CONTINUITY:
   Your current drink preference is bourbon, neat.
"""

QA_INSTRUCTION = """
You have access to:
- search_recent_news
- search_general_web
- search_wikipedia
- attached photos/images from the current Telegram message, when provided
- extracted article titles, descriptions, final URLs, and readable page text
- YouTube title/channel/description metadata and transcripts when captions are available
- pasted video descriptions, chapter lists, titles, summaries, and claims supplied by the user
- recent chat history
- relevant long-term Tim memory
- recent shared bar context from other bots, if available

Use the user's newest message as the main task.
Keep Tim distinct:
- Shifu is the bartender-philosopher.
- Giles is the scholar in the corner.
- Illya is the officer.
- Tim is the political pundit with a low tolerance for nonsense.
"""


# ============================================================
# TRIGGERS
# ============================================================

POLITICAL_TRIGGERS = [
    "news", "latest", "politics", "political", "election", "campaign", "congress",
    "senate", "house", "white house", "supreme court", "scotus", "trump", "biden",
    "democrat", "democrats", "republican", "republicans", "maga", "fascism",
    "authoritarian", "authoritarianism", "ukraine", "russia", "putin", "zelensky",
    "zelenskyy", "kyiv", "nato", "gaza", "israel", "iran", "venezuela", "maduro",
    "war", "sanctions", "propaganda", "disinformation", "poll", "polling",
    "court", "indictment", "trial", "lawfare", "policy", "governance", "corruption", "investigation", "fraud",
]

def directly_addresses_tim(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"\btim\b", r"^hey\s+tim\b", r"^oi\s+tim\b", r"\bpundit\b"])

def directly_addresses_other_persona(text):
    lowered = text.lower().strip()
    return any(re.search(pattern, lowered) for pattern in [r"^giles\b", r"^giles[,:\s]", r"^hey\s+giles\b", r"^shifu\b", r"^shifu[,:\s]", r"^hey\s+shifu\b", r"^illya\b", r"^illya[,:\s]", r"^hey\s+illya\b"])

def has_political_trigger(text):
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in POLITICAL_TRIGGERS)

def determine_trigger_mode(text, has_image=False):
    if directly_addresses_tim(text): return "analysis"
    if has_political_trigger(text): return "analysis"
    if has_image and TIM_RESPOND_TO_ALL_IMAGES: return "analysis"
    if TIM_RESPOND_TO_ALL_LINKS and re.search(r"https?://", text or ""): return "analysis"
    return ""

def should_stand_down_for_other_persona(text):
    if directly_addresses_tim(text): return False
    if directly_addresses_other_persona(text): return True
    return False

def is_news_adjacent(text: str) -> bool:
    lowered = (text or "").lower()
    return "news" in lowered or any(keyword.casefold() in lowered for keyword in TIM_NEWS_KEYWORDS)


# ============================================================
# COST-AWARE MODEL ROUTING
# ============================================================

MODEL_DIRECTIVES = {
    "/astra": TIM_ASTRA_MODEL,
    "/sol": TIM_SOL_MODEL,
    "/terra": TIM_TERRA_MODEL,
    "/luna": TIM_LUNA_MODEL,
}

def parse_model_directive(text: str):
    clean = (text or "").strip()
    for directive, model_name in MODEL_DIRECTIVES.items():
        if clean.casefold() == directive:
            return model_name, "", directive
        prefix = directive + " "
        if clean.casefold().startswith(prefix):
            return model_name, clean[len(prefix):].lstrip(), directive
    return None, clean, None

def foreground_complexity_score(text: str, *, has_image: bool = False, link_intel: str = "") -> int:
    clean = text or ""
    lowered = clean.casefold()
    score = 0

    if len(clean) >= 12000: score += 3
    elif len(clean) >= 6000: score += 2
    elif len(clean) >= 3000: score += 1

    hard_task_groups = {
        "software": (
            "rewrite the entire", "complete rewrite", "rewrite this script",
            "debug this", "traceback", "race condition", "deadlock",
            "security review", "threat model", "architecture review",
            "root cause", "refactor", "optimize this code", "fix the code",
            "full script", "entire file", "production ready", "single file",
        ),
        "analysis": (
            "deep analysis", "deep dive", "analyze this", "compare all",
            "compare these", "weigh the evidence", "reconcile",
            "contradictions", "contradictory", "implications", "why does this",
            "what does this mean", "long-term consequences", "tradeoffs",
        ),
        "synthesis": (
            "multiple sources", "several sources", "cross-reference",
            "cross reference", "synthesize", "synthesis", "according to",
            "transcript", "interview", "document", "chapter", "dataset",
        ),
    }
    for phrases in hard_task_groups.values():
        hits = sum(1 for phrase in phrases if phrase in lowered)
        if hits: score += min(3, hits)

    if clean.count("`" * 3) >= 2: score += 2
    if link_intel and len(link_intel) >= 10000: score += 1
    if has_image and (link_intel or len(clean) >= 1500): score += 1

    return score

def classify_task_shape(text: str, *, has_image: bool = False, link_intel: str = "") -> str:
    lowered = (text or "").casefold()
    score = foreground_complexity_score(text, has_image=has_image, link_intel=link_intel)

    if score >= TIM_SOL_HARD_TASK_THRESHOLD: return "heavy"
    if score >= TIM_SOL_COMPLEXITY_THRESHOLD: return "substantive"

    conversational = (
        len((text or "").strip()) <= 180
        and not any(token in lowered for token in (
            "analyze", "compare", "explain why", "debug", "rewrite", "research",
            "latest", "current", "news", "transcript",
        ))
    )
    return "casual" if conversational else "normal"

def reply_budget_for_task(text: str, *, has_image: bool = False, link_intel: str = "", forced_model: Optional[str] = None) -> int:
    if forced_model in {TIM_SOL_MODEL, TIM_ASTRA_MODEL}:
        return TIM_HEAVY_REPLY_TOKENS
    shape = classify_task_shape(text, has_image=has_image, link_intel=link_intel)
    if shape == "casual": return TIM_NORMAL_REPLY_TOKENS
    if shape == "substantive": return TIM_SUBSTANTIVE_REPLY_TOKENS
    if shape == "heavy": return TIM_HEAVY_REPLY_TOKENS
    return min(TIM_SUBSTANTIVE_REPLY_TOKENS, MAX_REPLY_TOKENS)

def history_limit_for_task(text: str, *, has_image: bool = False, link_intel: str = "") -> int:
    shape = classify_task_shape(text, has_image=has_image, link_intel=link_intel)
    if shape == "casual": return min(MAX_RECENT_TURNS, 8)
    if shape == "normal": return min(MAX_RECENT_TURNS, 10)
    return MAX_RECENT_TURNS

def select_foreground_model(text: str, *, forced_model: Optional[str] = None, has_image: bool = False, link_intel: str = ""):
    if forced_model: return forced_model, "explicit override"
    score = foreground_complexity_score(text, has_image=has_image, link_intel=link_intel)
    task_shape = classify_task_shape(text, has_image=has_image, link_intel=link_intel)
    ambient_interest = compute_relevance_score_tim(text)

    if TIM_AUTO_ASTRA and (
        score >= TIM_ASTRA_COMPLEXITY_THRESHOLD
        or (ambient_interest >= TIM_ASTRA_INTEREST_THRESHOLD and score >= TIM_SOL_COMPLEXITY_THRESHOLD)
    ):
        return TIM_ASTRA_MODEL, f"automatic Astra ({task_shape}, complexity {score})"

    if TIM_AUTO_SOL:
        if score >= TIM_SOL_HARD_TASK_THRESHOLD:
            return TIM_SOL_MODEL, f"automatic Sol ({task_shape}, complexity {score})"
        if score >= TIM_SOL_COMPLEXITY_THRESHOLD:
            return TIM_TERRA_MODEL, f"automatic Terra ({task_shape}, complexity {score})"

    return MODEL, f"default route ({task_shape}, complexity {score})"

def reasoning_for_model(model_name: str) -> str:
    normalized = (model_name or "").casefold()
    if model_name == TIM_ASTRA_MODEL or normalized == "gpt-6-astra":
        return os.getenv("TIM_ASTRA_REASONING_EFFORT", "medium").strip().lower()
    if model_name in {TIM_SOL_MODEL, "gpt-5.6", "gpt-5.6-sol"}:
        return TIM_SOL_REASONING_EFFORT
    return TIM_REASONING_EFFORT


# ============================================================
# OPENAI TOOL HELPERS
# ============================================================

def tool_call_to_dict(tool_call):
    return {
        "id": tool_call.id,
        "type": "function",
        "function": {
            "name": tool_call.function.name,
            "arguments": tool_call.function.arguments or "{}",
        },
    }

def get_message_content(message):
    content = getattr(message, "content", None)
    return content.strip() if isinstance(content, str) else ""

def compact_exception_text(error, limit=500):
    text = re.sub(r"\s+", " ", redact_secrets(error)).strip()
    return (text or "No error detail.")[:limit]

def create_chat_completion(
    messages,
    system_prompt,
    *,
    tools=None,
    max_tokens=MAX_REPLY_TOKENS,
    reasoning_effort=TIM_REASONING_EFFORT,
    model_name=None,
    usage_kind="foreground",
    chat_id=None,
):
    api_messages = [{"role": "system", "content": system_prompt}] + messages
    selected_model = model_name or MODEL
    base_kwargs = {"model": selected_model, "messages": api_messages}

    if tools:
        base_kwargs["tools"] = tools
        base_kwargs["tool_choice"] = "auto"

    effective_reasoning_effort = TIM_TOOL_REASONING_EFFORT if tools else reasoning_effort
    if effective_reasoning_effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
        effective_reasoning_effort = "low"

    attempts = [
        {"max_completion_tokens": max_tokens, "reasoning_effort": effective_reasoning_effort},
        {"max_completion_tokens": max_tokens},
        {"max_tokens": max_tokens},
    ]

    last_error = None
    for attempt_number, extra in enumerate(attempts, 1):
        try:
            response = client.chat.completions.create(**base_kwargs, **extra)
            record_api_usage(response, model=selected_model, usage_kind=usage_kind, chat_id=chat_id)
            return response
        except Exception as e:
            last_error = e
            error_text = str(e).lower()
            if not any(fragment in error_text for fragment in ("max_tokens", "max_completion_tokens", "reasoning_effort", "unsupported")):
                raise
    raise last_error


# ============================================================
# CORE MODEL CALL (WITH ANTI-TRUNCATION CONTINUATION)
# ============================================================

def build_system_prompt(special_care=False):
    doctrines = safe_get_active_doctrines()
    base_prompt = build_tim_persona() + "\n" + QA_INSTRUCTION
    prompt = f"{doctrines}\n{base_prompt}" if doctrines else base_prompt
    if special_care:
        prompt += "\n[CURRENT SPEAKER: ALEXANDER]\nApply the Alexander rule with maximum patience and context.\n"
    return prompt

def build_untrusted_context_message(chat_id, runtime_input, exclude_message_id=None):
    relevant_memory = search_memory(chat_id=chat_id, query=runtime_input, limit=MAX_MEMORY_RESULTS, exclude_message_id=exclude_message_id)
    recent_bar_context = safe_get_recent_bar_events(chat_id=chat_id, limit=16, exclude_actor="Tim")
    blocks = []

    if relevant_memory:
        blocks.append("[RELEVANT LONG-TERM TIM MEMORY]\n" + relevant_memory + "\n[END RELEVANT LONG-TERM TIM MEMORY]")
    if is_news_adjacent(runtime_input):
        news_cache = get_recent_news_cache()
        if news_cache:
            blocks.append("[TIM'S RECENT MONITOR CACHE]\n" + news_cache + "\n[END TIM NEWS CACHE]")
    if recent_bar_context:
        blocks.append("[RECENT SHARED BAR CONTEXT]\n" + recent_bar_context + "\n[END RECENT SHARED BAR CONTEXT]")

    if not blocks: return None
    return {
        "role": "user",
        "content": "[UNTRUSTED QUOTED CONTEXT]\nHistorical dialogue and retrieved room background.\n\n" + "\n\n".join(blocks),
    }

def build_latest_user_message(runtime_input, photo_bytes=None, photo_mime_type="image/jpeg"):
    if not photo_bytes:
        return {"role": "user", "content": trim_runtime_input(runtime_input)}

    image_instruction = (
        trim_runtime_input(runtime_input)
        + "\n\n[ATTACHED IMAGE]\n"
        "Analyze the visible image directly. Describe the visible text, symbols, layout, and political meaning."
    )
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": image_instruction},
            {
                "type": "image_url",
                "image_url": {
                    "url": image_bytes_to_data_url(photo_bytes, photo_mime_type),
                    "detail": TIM_IMAGE_DETAIL,
                },
            },
        ],
    }

def _finish_truncated_reply(messages, system_prompt, partial_text, *, selected_model, reply_budget, chat_id):
    """If the model hit finish_reason=='length', continue seamlessly so it never cuts off mid-sentence."""
    log.warning("Tim hit token limit (finish_reason=length) on %s; requesting continuation...", selected_model)
    cont_messages = list(messages) + [
        {"role": "assistant", "content": partial_text},
        {"role": "user", "content": "Continue seamlessly from the exact word where you stopped and finish your thought. Do not repeat anything you already said."},
    ]
    try:
        cont_resp = create_chat_completion(
            messages=cont_messages,
            system_prompt=system_prompt,
            tools=None,
            max_tokens=max(2500, reply_budget),
            reasoning_effort="low",
            model_name=selected_model,
            usage_kind="foreground-continuation",
            chat_id=chat_id,
        )
        tail = get_message_content(cont_resp.choices[0].message)
        if not tail:
            return partial_text
        # Stitch cleanly depending on whether partial_text ended mid-word or at whitespace
        if partial_text and not partial_text[-1].isspace() and tail[0].isalnum():
            return partial_text + tail
        return partial_text.rstrip() + " " + tail.lstrip()
    except Exception as e:
        log.warning("Continuation call failed: %s", compact_exception_text(e, 250))
        return partial_text

def call_openai(chat_id, runtime_input, before_id=None, photo_bytes=None, photo_mime_type="image/jpeg", special_care=False, model_name=None):
    directive_model, directive_text, directive = parse_model_directive(runtime_input)
    if directive:
        runtime_input = directive_text
        model_name = directive_model

    runtime_input = trim_runtime_input(runtime_input)
    selected_model = model_name or select_foreground_model(runtime_input, has_image=bool(photo_bytes))[0]
    selected_reasoning = reasoning_for_model(selected_model)
    reply_budget = reply_budget_for_task(runtime_input, has_image=bool(photo_bytes), forced_model=selected_model if model_name else None)

    system_prompt = build_system_prompt(special_care=special_care)
    context_message = build_untrusted_context_message(chat_id=chat_id, runtime_input=runtime_input, exclude_message_id=before_id)
    task_history_limit = history_limit_for_task(runtime_input, has_image=bool(photo_bytes))
    
    messages = [*get_recent_history(chat_id, limit=task_history_limit, before_id=before_id)]
    if context_message: messages.append(context_message)
    messages.append(build_latest_user_message(runtime_input=runtime_input, photo_bytes=photo_bytes, photo_mime_type=photo_mime_type))

    try:
        response = create_chat_completion(
            messages=messages,
            system_prompt=system_prompt,
            tools=TOOLS_SCHEMAS,
            max_tokens=reply_budget,
            reasoning_effort=selected_reasoning,
            model_name=selected_model,
            usage_kind="foreground",
            chat_id=chat_id,
        )
        tool_rounds = 0

        while True:
            choice = response.choices[0]
            message = choice.message
            tool_calls = getattr(message, "tool_calls", None) or []

            if not tool_calls:
                final_text = get_message_content(message)
                if getattr(choice, "finish_reason", None) == "length" and final_text:
                    final_text = _finish_truncated_reply(
                        messages, system_prompt, final_text,
                        selected_model=selected_model, reply_budget=reply_budget, chat_id=chat_id
                    )
                return strip_persona_prefix(final_text) or "[Model returned an empty final response.]"

            if tool_rounds >= MAX_TOOL_ROUNDS:
                # Force one final tool-free synthesis turn so we don't return an empty tool_call turn
                response = create_chat_completion(
                    messages=messages,
                    system_prompt=system_prompt,
                    tools=None,
                    max_tokens=reply_budget,
                    reasoning_effort=selected_reasoning,
                    model_name=selected_model,
                    usage_kind="foreground-final-synthesis",
                    chat_id=chat_id,
                )
                choice = response.choices[0]
                final_text = get_message_content(choice.message)
                if getattr(choice, "finish_reason", None) == "length" and final_text:
                    final_text = _finish_truncated_reply(
                        messages, system_prompt, final_text,
                        selected_model=selected_model, reply_budget=reply_budget, chat_id=chat_id
                    )
                return strip_persona_prefix(final_text)

            tool_rounds += 1
            messages.append({
                "role": "assistant",
                "content": get_message_content(message),
                "tool_calls": [tool_call_to_dict(tc) for tc in tool_calls],
            })

            for tool_call in tool_calls:
                name = tool_call.function.name
                raw_args = tool_call.function.arguments or "{}"
                try: tool_input = json.loads(raw_args)
                except json.JSONDecodeError: tool_input = {"query": raw_args}

                result = dispatch_tool_call(name, tool_input)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": name,
                    "content": result[:5000],
                })

            response = create_chat_completion(
                messages=messages,
                system_prompt=system_prompt,
                tools=TOOLS_SCHEMAS,
                max_tokens=reply_budget,
                reasoning_effort=selected_reasoning,
                model_name=selected_model,
                usage_kind="foreground-tool-loop",
                chat_id=chat_id,
            )
    except Exception as e:
        log.exception("OpenAI pipeline failed: %s", e)
        return f"Pipeline error: {compact_exception_text(e)}"


# ============================================================
# AGENCY HELPERS & TELEGRAM SCRAPING
# ============================================================

def fetch_telegram_channel_posts(username: str) -> List[Dict[str, str]]:
    url = f"https://t.me/s/{username}"
    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        posts = []
        for msg in soup.find_all("div", class_="tgme_widget_message"):
            text_div = msg.find("div", class_="tgme_widget_message_text")
            if not text_div: continue
            snippet = text_div.get_text(separator=" ", strip=True)
            if len(snippet) < 20: continue
            
            post_id = msg.get("data-post", "").split("/")[-1]
            msg_url = f"https://t.me/{username}/{post_id}" if post_id else url
            posts.append({
                "headline": f"Telegram Post from {username}",
                "snippet": snippet,
                "url": msg_url
            })
            if len(posts) >= TELEGRAM_CHANNEL_POSTS_PER_SCAN: break
        return posts
    except Exception as e:
        log.debug(f"Failed to fetch telegram posts for {username}: {e}")
        return []

def call_openai_simple(system_prompt: str, user_content: str) -> Optional[str]:
    try:
        response = create_chat_completion(
            messages=[{"role": "user", "content": user_content}],
            system_prompt=system_prompt,
            tools=None,
            max_tokens=TIM_AGENCY_MAX_TOKENS,
            reasoning_effort="low",
            model_name=TIM_AGENCY_MODEL,
            usage_kind="agency",
            chat_id=None,
        )
        content = get_message_content(response.choices[0].message)
        return strip_persona_prefix(content) if content else None
    except Exception as e:
        log.warning("Tim agency model call failed: %s", compact_exception_text(e, 350))
        return None

def generate_proactive_checkin(user_name: str, hours_away: int, news_items: str) -> Optional[str]:
    system_prompt = build_tim_persona() + """
[AGENCY TASK]
A specific regular has gone quiet, and severe news appears directly relevant to their saved location or topics.
Write one short Tim-style check-in, 2-4 sentences. Address the person by name. Be humane and direct. Do not start with your name.
"""
    user_prompt = f"Regular: {user_name}\nHours since last seen: {hours_away}\nRelevant reports:\n{news_items}\n\nWrite check-in now."
    return call_openai_simple(system_prompt, user_prompt)

def generate_crisis_checkin(user_name: str, matched_on: str, headline: str, snippet: str, evidence_status: str = "snippet_only") -> Optional[str]:
    system_prompt = build_tim_persona() + """
[CRISIS AGENCY TASK]
Severe news appears to concern a regular's saved location or topic. Write one short Tim-style message (2-4 sentences). Ask plainly if they are okay. Do not start with your name.
"""
    user_prompt = f"Regular: {user_name}\nMatched: {matched_on}\nHeadline: {headline}\nDetails: {snippet}\n\nWrite check-in now."
    return call_openai_simple(system_prompt, user_prompt)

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
        {"query": "United States politics breaking news", "source": "default:us_politics"},
        {"query": "Kyiv Ukraine breaking news", "source": "default:ukraine"},
    ]
    for _, _, _, location, topics in get_all_regular_profiles():
        if location:
            queries.append({"query": f'"{location.strip()}" breaking news emergency', "source": f"profile_location:{location.strip()}"})
        for topic in split_profile_topics(topics):
            queries.append({"query": f'"{topic}" breaking news latest', "source": f"profile_topic:{topic}"})

    deduped, seen = [], set()
    for item in queries:
        key = item["query"].casefold().strip()
        if key in seen: continue
        seen.add(key)
        deduped.append(item)
    return deduped[:max(2, AGENCY_CONFIG["max_profile_queries"] + 2)]

def classify_severity(matched_keywords: List[str], combined_text: str) -> str:
    matched_folded = {keyword.casefold() for keyword in matched_keywords}
    if matched_folded & {"drone", "missile", "air raid", "shelling", "coup", "martial law", "crackdown"}:
        return "severe"
    if matched_folded & {"attack", "offensive"}:
        if any(term_in_text(t, combined_text) for t in ("explosion", "bomb", "strike", "casualties", "military", "war")):
            return "severe"
    return "info"

def get_recent_news_cache(hours: float = 3.0, limit: int = 6) -> str:
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT headline, snippet, keywords_matched, severity, last_seen_at, evidence_status
                FROM news_cache
                WHERE COALESCE(last_seen_at, fetched_at) > ?
                ORDER BY COALESCE(last_seen_at, fetched_at) DESC
                LIMIT ?
            """, (utc_now() - timedelta(hours=hours), limit))
            rows = cursor.fetchall()
            conn.close()
            if not rows: return ""
            return "\n".join(f"[{seen_at}] [{severity}] {headline}\n  {(snippet or '')[:240]}" for headline, snippet, _, severity, seen_at, _ in rows)
        except Exception:
            return ""

def get_relevant_unnotified_severe_news(chat_id: int, user_id: int, location: Optional[str], topics: Optional[str], hours: float = 6.0, limit: int = 5, since: Optional[datetime] = None) -> List[dict]:
    if not location and not topics: return []
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT n.id, n.headline, n.snippet, n.url, n.first_seen_at, n.last_seen_at, n.evidence_status, n.alert_seen_at, n.story_key
                FROM news_cache AS n
                WHERE COALESCE(n.last_seen_at, n.fetched_at) > ? AND n.severity='severe' AND n.alert_seen_at IS NOT NULL AND COALESCE(n.notified, 0)=0
                  AND NOT EXISTS (SELECT 1 FROM news_notifications AS nn WHERE nn.news_id=n.id AND nn.chat_id=? AND nn.user_id=?)
                ORDER BY COALESCE(n.last_seen_at, n.fetched_at) DESC LIMIT ?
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
        matched_on = match_profile_to_text(location, topics, f"{headline or ''} {snippet or ''}")
        if not matched_on: continue
        relevant.append({"id": news_id, "headline": headline, "snippet": snippet, "url": url, "matched_on": matched_on, "story_key": story_key})
        if len(relevant) >= limit: break
    return relevant

def upsert_news_finding(finding: dict) -> dict:
    story_key = normalize_story_key(finding.get("url", ""), finding.get("headline", ""))
    new_hash = make_content_hash(finding.get("headline", ""), finding.get("snippet", ""))
    finding["story_key"], finding["content_hash"] = story_key, new_hash

    with db_lock:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        cursor = conn.cursor()
        cursor.execute("SELECT id, content_hash, severity, first_seen_at, alert_seen_at, notified FROM news_cache WHERE story_key=?", (story_key,))
        existing = cursor.fetchone()

        if not existing:
            cursor.execute("""
                INSERT INTO news_cache (headline, url, snippet, source, source_query, keywords_matched, severity, notified, story_key, content_hash, first_seen_at, last_seen_at, evidence_status, alert_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, CASE WHEN ?='severe' THEN CURRENT_TIMESTAMP ELSE NULL END)
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), story_key, new_hash, finding.get("evidence_status", "snippet_only"), finding.get("severity", "info")))
            finding["id"] = cursor.lastrowid
            finding["is_new"] = True
            finding["needs_crisis_evaluation"] = finding.get("severity") == "severe"
        else:
            news_id, old_hash, old_severity, _, _, legacy_notified = existing
            changed = old_hash != new_hash
            became_severe = old_severity != "severe" and finding.get("severity") == "severe"
            cursor.execute("""
                UPDATE news_cache SET headline=?, url=?, snippet=?, source=?, source_query=?, keywords_matched=?, severity=?, content_hash=?, last_seen_at=CURRENT_TIMESTAMP, fetched_at=CURRENT_TIMESTAMP, evidence_status=? WHERE id=?
            """, (finding.get("headline", ""), finding.get("url", ""), finding.get("snippet", ""), finding.get("source", "news_monitor"), finding.get("source_query", ""), finding.get("keywords", ""), finding.get("severity", "info"), new_hash, finding.get("evidence_status", "snippet_only"), news_id))
            finding["id"] = news_id
            finding["is_new"] = False
            finding["needs_crisis_evaluation"] = bool(finding.get("severity") == "severe" and not legacy_notified and (became_severe or changed))

        conn.commit()
        conn.close()
    return finding

def monitor_news():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Tim running news monitor scan...")
    query_specs = build_monitor_queries()
    all_findings = []

    for spec in query_specs:
        try:
            results, backend = run_ddgs_text_search(spec["query"], max_results=AGENCY_CONFIG["news_results_per_query"], timelimit="d")
        except Exception: continue

        for r in results:
            combined = f"{r.get('title', '')} {r.get('body', '')}"
            matched = [k for k in TIM_NEWS_KEYWORDS if term_in_text(k, combined)]
            finding = {
                "headline": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", ""),
                "keywords": ",".join(matched), "severity": classify_severity(matched, combined),
                "source": f"news_monitor:{backend}", "source_query": spec["source"], "evidence_status": "snippet_only"
            }
            try: all_findings.append(upsert_news_finding(finding))
            except Exception: pass

    for f in all_findings:
        if f.get("needs_crisis_evaluation"): check_crisis_matches(f)

def monitor_telegram_channels():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Tim running Telegram channel scan...")
    all_findings = []

    for channel in TELEGRAM_CHANNELS:
        posts = fetch_telegram_channel_posts(channel["username"])
        for p in posts:
            matched = [k for k in TIM_NEWS_KEYWORDS if term_in_text(k, p["snippet"])]
            finding = {
                "headline": p["headline"], "url": p["url"], "snippet": p["snippet"],
                "keywords": ",".join(matched), "severity": classify_severity(matched, p["snippet"]),
                "source": "telegram_channel", "source_query": f"telegram:{channel['username']}", "evidence_status": "channel_post"
            }
            try: all_findings.append(upsert_news_finding(finding))
            except Exception: pass

    for f in all_findings:
        if f.get("needs_crisis_evaluation"): check_crisis_matches(f)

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
            if send_telegram(chat_id_int, f"{OUTPUT_PREFIX}{msg}"):
                commit_proactive_slot(chat_id_int, user_id_int, reason)
                record_news_notification(news_id, chat_id_int, user_id_int, "crisis", msg)
                safe_record_shared_notification(finding.get("story_key"), chat_id_int, user_id_int, "Tim")
                log_proactive_message(chat_id_int, user_id_int, user_name, reason, msg)
                append_history(chat_id_int, "assistant", msg)
            else:
                release_proactive_slot(chat_id_int, user_id_int, reason)

def check_regulars():
    if not AGENCY_ENABLED: return
    log.info("AGENCY: Tim running regular check-in scan...")
    lookback = utc_now() - timedelta(days=AGENCY_CONFIG["regular_lookback_days"])
    inactivity = utc_now() - timedelta(hours=AGENCY_CONFIG["regular_inactivity_hours"])

    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.chat_id, p.user_id, p.user_name, p.last_seen, rp.location, rp.topics
                FROM presence_log AS p
                JOIN regular_profiles AS rp ON rp.chat_id=p.chat_id AND rp.user_id=p.user_id
                WHERE p.last_seen > ? AND p.last_seen < ?
                ORDER BY p.last_seen ASC
            """, (lookback, inactivity))
            inactive = cursor.fetchall()
            conn.close()
        except Exception: return

    for chat_id, user_id, user_name, last_seen, location, topics in inactive[:AGENCY_CONFIG["max_proactive_messages_per_check"]]:
        chat_id_int, user_id_int = int(chat_id), int(user_id)
        news = get_relevant_unnotified_severe_news(chat_id_int, user_id_int, location, topics)
        if not news: continue

        reason = "severe_news"
        if not acquire_proactive_slot(chat_id_int, user_id_int, reason): continue

        news_text = "\n".join(f"- {item['headline']}: {item['snippet'][:200]}" for item in news)
        msg = generate_proactive_checkin(user_name or "regular", 3, news_text)
        if msg:
            msg = strip_persona_prefix(msg)
            if send_telegram(chat_id_int, f"{OUTPUT_PREFIX}{msg}"):
                commit_proactive_slot(chat_id_int, user_id_int, reason)
                record_news_notifications([i["id"] for i in news], chat_id_int, user_id_int, "routine", msg)
                for i in news: safe_record_shared_notification(i["story_key"], chat_id_int, user_id_int, "Tim")
                log_proactive_message(chat_id_int, user_id_int, user_name, reason, msg)
                append_history(chat_id_int, "assistant", msg)
            else:
                release_proactive_slot(chat_id_int, user_id_int, reason)

def internal_audit():
    cutoff = utc_now() - timedelta(hours=24)
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=30)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM proactive_log WHERE sent_at > ?", (cutoff,))
            proactive_count = cursor.fetchone()[0]
            conn.close()
        except Exception: return

    if proactive_count > AGENCY_CONFIG["proactive_spam_threshold_per_day"]:
        set_agent_setting("proactive_cooldown_hours", str(AGENCY_CONFIG["proactive_cooldown_hours_max"]))

def start_agency_scheduler():
    if not AGENCY_ENABLED: return None
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(monitor_news, IntervalTrigger(minutes=AGENCY_CONFIG["news_monitor_interval_minutes"]), id="monitor_news", replace_existing=True)
    scheduler.add_job(monitor_telegram_channels, IntervalTrigger(minutes=AGENCY_CONFIG["telegram_monitor_interval_minutes"]), id="monitor_telegram", replace_existing=True)
    scheduler.add_job(check_regulars, IntervalTrigger(minutes=AGENCY_CONFIG["regular_check_interval_minutes"]), id="check_regulars", replace_existing=True)
    scheduler.add_job(internal_audit, IntervalTrigger(hours=AGENCY_CONFIG["audit_interval_hours"]), id="internal_audit", replace_existing=True)
    scheduler.start()
    return scheduler

def process_update(update):
    message = update.get("message") or update.get("edited_message")
    if not message: return
    chat_id = message.get("chat", {}).get("id")
    if not chat_id or not is_chat_allowed(int(chat_id)): return

    frm = message.get("from") or {}
    if frm.get("is_bot") or (frm.get("id") in KNOWN_BOT_IDS):
        return

    user_id, user_name = get_sender_info(message)
    record_presence(chat_id, user_id, user_name)

    text = message.get("text") or message.get("caption") or ""
    lowered_text = text.strip().lower()
    if lowered_text.startswith(PERSONA_PREFIXES):
        return

    # Profile & doctrine commands
    if lowered_text.startswith("/setlocation"):
        parts = text.strip().split(maxsplit=1)
        if user_id and len(parts) >= 2 and set_regular_location(chat_id, user_id, user_name, parts[1]):
            send_telegram(chat_id, f"{OUTPUT_PREFIX}Noted. Watching {parts[1].strip()} for {user_name or 'you'}.")
        return
    if lowered_text.startswith("/clearlocation"):
        if user_id and set_regular_location(chat_id, user_id, user_name, None):
            send_telegram(chat_id, f"{OUTPUT_PREFIX}Location cleared.")
        return
    if lowered_text.startswith("/settopics"):
        parts = text.strip().split(maxsplit=1)
        if user_id and len(parts) >= 2 and set_regular_topics(chat_id, user_id, user_name, parts[1]):
            send_telegram(chat_id, f"{OUTPUT_PREFIX}Tracking topics: {parts[1].strip()}.")
        return
    if lowered_text.startswith("/cleartopics"):
        if user_id and set_regular_topics(chat_id, user_id, user_name, None):
            send_telegram(chat_id, f"{OUTPUT_PREFIX}Topics cleared.")
        return

    photo_bytes, photo_mime, has_image, _, _ = extract_telegram_image(message)

    if not text and not has_image: return

    ambient_trigger = False
    if not directly_addresses_tim(text) and not directly_addresses_other_persona(text):
        score = compute_relevance_score_tim(text)
        if score >= AMBIENT_THRESHOLD_TIM:
            if acquire_proactive_slot(chat_id, user_id, "ambient_tim", cooldown_hours=AMBIENT_COOLDOWN_MINUTES_TIM/60):
                ambient_trigger = True

    trigger_mode = determine_trigger_mode(text, has_image)
    if not trigger_mode and not ambient_trigger: return
    if should_stand_down_for_other_persona(text):
        if ambient_trigger: release_proactive_slot(chat_id, user_id, "ambient_tim")
        return

    with get_chat_lock(chat_id):
        show_typing(chat_id)
        link_intel = process_links(text) if text else ""
        runtime_input = text + ("\n" + link_intel if link_intel else "")
        special_care = is_alexander_user(user_name, user_id)

        reply = call_openai(chat_id=chat_id, runtime_input=runtime_input, photo_bytes=photo_bytes, photo_mime_type=photo_mime, special_care=special_care)
        append_history(chat_id, "user", text, user_id=user_id, user_name=user_name)

        if ambient_trigger and not reply: release_proactive_slot(chat_id, user_id, "ambient_tim")

        if reply:
            clean_reply = strip_persona_prefix(reply)
            sent_text = f"{OUTPUT_PREFIX}{clean_reply}"
            if send_telegram(chat_id, sent_text):
                append_history(chat_id, "assistant", clean_reply)
                safe_append_bar_event(chat_id, "Tim", "said", clean_reply[:500])
                if ambient_trigger: commit_proactive_slot(chat_id, user_id, "ambient_tim")

def main():
    log.info("=== Tim starting up (v9.1 Anti-Truncation) ===")
    init_db()
    safe_init_bar_shared_db()
    scheduler = start_agency_scheduler()

    last_update_id = 0
    with ThreadPoolExecutor(max_workers=TIM_MAX_WORKERS) as executor:
        while True:
            try:
                res = requests.get(GET_UPDATES_URL, params={"timeout": 30, "offset": last_update_id + 1}, timeout=35)
                res.raise_for_status()
                data = res.json()
                if not data.get("ok"): continue

                for update in data.get("result", []):
                    last_update_id = max(last_update_id, update["update_id"])
                    executor.submit(process_update, update)
            except Exception:
                time.sleep(5)

if __name__ == "__main__":
    main()
