import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

# Shared SQLite file for all bots in the.bar.
# Default location: same folder as this bar_shared.py file.
DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "bar_shared_memory.db")
BAR_SHARED_DB = os.getenv("BAR_SHARED_DB", DEFAULT_DB_PATH)
MAX_SHARED_EVENTS = int(os.getenv("BAR_MAX_SHARED_EVENTS", "2500"))

bar_db_lock = threading.Lock()
_db_initialized = False

SPEAKER_LABEL_RE = re.compile(
    r"^(?:[\s\*_\[#>-])*(?:(?:Captain|Officer|Master|Bartender|Professor|Mr\.?|Pundit|Watcher)\s+)?"
    r"(?:Illya|Starsky|Shifu|Tim|Giles|Rupert)"
    r"(?:[\s\*_\]#])*[:\-—–]+\s*",
    flags=re.IGNORECASE
)


def strip_persona_prefix(text: str) -> str:
    """Strip any accidental self-naming or markdown speaker label from outbound text."""
    if not text:
        return ""
    cleaned = text.strip()
    while True:
        next_cleaned = SPEAKER_LABEL_RE.sub("", cleaned).strip()
        if next_cleaned == cleaned:
            break
        cleaned = next_cleaned
    return cleaned


def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def utc_now():
    """Return naive UTC datetime for SQLite compatibility."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def connect_db():
    conn = sqlite3.connect(BAR_SHARED_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_bar_shared_db():
    global _db_initialized
    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()

        # Conversational event log
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bar_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                actor TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bar_events_chat_id ON bar_events(chat_id, id)")

        # Centralized notification ledger for agency deconfliction
        cur.execute("""
            CREATE TABLE IF NOT EXISTS shared_news_notifications (
                story_key TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                actor TEXT NOT NULL,
                delivered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (story_key, chat_id, user_id)
            )
        """)

        # Doctrine table for philosophical/operational axioms (Arden memory)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bar_doctrine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doctrine_name TEXT NOT NULL UNIQUE,
                core_axiom TEXT NOT NULL,
                active_until TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_doctrine_active ON bar_doctrine(active_until)")

        # Doctrine proposals queue
        cur.execute("""
            CREATE TABLE IF NOT EXISTS doctrine_proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                proposed_by TEXT,
                source_ref TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_proposals_status ON doctrine_proposals(status)")

        # Prune old events beyond MAX_SHARED_EVENTS to keep reads fast
        if MAX_SHARED_EVENTS > 0:
            cur.execute("""
                DELETE FROM bar_events
                WHERE id NOT IN (
                    SELECT id FROM bar_events ORDER BY id DESC LIMIT ?
                )
            """, (MAX_SHARED_EVENTS,))

        conn.commit()
        conn.close()
        _db_initialized = True


def _ensure_db_initialized():
    if not _db_initialized:
        init_bar_shared_db()


def append_bar_event(chat_id, actor, role, content):
    if not content:
        return None

    _ensure_db_initialized()
    stamp = local_timestamp()
    clean_content = strip_persona_prefix(content)

    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()

        cur.execute("""
            INSERT INTO bar_events (chat_id, actor, role, content, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            chat_id,
            actor or "Unknown",
            role or "message",
            clean_content,
            stamp
        ))

        event_id = cur.lastrowid
        conn.commit()
        conn.close()

    return event_id


def get_recent_bar_events(chat_id, limit=12, exclude_actor=None):
    _ensure_db_initialized()

    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()

        if exclude_actor:
            cur.execute("""
                SELECT actor, role, content, created_at
                FROM bar_events
                WHERE chat_id = ?
                AND actor != ?
                ORDER BY id DESC
                LIMIT ?
            """, (chat_id, exclude_actor, limit))
        else:
            cur.execute("""
                SELECT actor, role, content, created_at
                FROM bar_events
                WHERE chat_id = ?
                ORDER BY id DESC
                LIMIT ?
            """, (chat_id, limit))

        rows = list(reversed(cur.fetchall()))
        conn.close()

    if not rows:
        return ""

    lines = []
    for actor, role, content, created_at in rows:
        trimmed = strip_persona_prefix(content).replace("\n", " ")[:1200]
        # Avoid "Actor:" colon format so LLMs don't echo speaker prefixes in their own output
        lines.append(f"[{created_at}] {actor} [{role}] -> {trimmed}")

    return "\n".join(lines)


def get_last_bar_event(chat_id, exclude_actor=None):
    _ensure_db_initialized()

    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()

        if exclude_actor:
            cur.execute("""
                SELECT actor, role, content, created_at
                FROM bar_events
                WHERE chat_id = ?
                AND actor != ?
                ORDER BY id DESC
                LIMIT 1
            """, (chat_id, exclude_actor))
        else:
            cur.execute("""
                SELECT actor, role, content, created_at
                FROM bar_events
                WHERE chat_id = ?
                ORDER BY id DESC
                LIMIT 1
            """, (chat_id,))

        row = cur.fetchone()
        conn.close()

    if not row:
        return ""

    actor, role, content, created_at = row
    trimmed = strip_persona_prefix(content).replace("\n", " ")[:1200]
    return f"[{created_at}] {actor} [{role}] -> {trimmed}"


# ============================================================
# CENTRAL DECONFLICTION METHODS
# ============================================================

def check_shared_notification(story_key, chat_id, user_id):
    """Returns True if ANY persona has already alerted this user about this story."""
    if not story_key:
        return False

    _ensure_db_initialized()
    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()
        cur.execute("""
            SELECT 1 FROM shared_news_notifications
            WHERE story_key = ? AND chat_id = ? AND user_id = ?
            LIMIT 1
        """, (story_key, chat_id, user_id))
        row = cur.fetchone()
        conn.close()

    return bool(row)


def record_shared_notification(story_key, chat_id, user_id, actor):
    """Marks a story as delivered so other personas stand down."""
    if not story_key:
        return False

    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT OR IGNORE INTO shared_news_notifications 
                (story_key, chat_id, user_id, actor, delivered_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (story_key, chat_id, user_id, actor))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"Failed to record shared notification: {e}")
            return False


# ============================================================
# BAR DOCTRINE TABLE (Reintroducing Arden's Findings)
# ============================================================

def set_doctrine(doctrine_name: str, axiom: str, duration_hours: int = 24) -> bool:
    """
    Insert or update a doctrine with an expiry in hours (default 24).
    Returns True on success.
    """
    if not doctrine_name or not axiom:
        return False

    expiry = utc_now() + timedelta(hours=duration_hours)
    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO bar_doctrine (doctrine_name, core_axiom, active_until, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(doctrine_name) DO UPDATE SET
                    core_axiom = excluded.core_axiom,
                    active_until = excluded.active_until,
                    updated_at = CURRENT_TIMESTAMP
            """, (doctrine_name, axiom, expiry))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"Failed to set doctrine {doctrine_name}: {e}")
            return False


def get_active_doctrines(as_block: bool = True) -> str:
    """
    Fetch all non-expired doctrines, formatted for injection into system prompts.
    If as_block is True, returns a human-readable block with headings.
    If False, returns plain key: value lines.
    """
    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("""
                SELECT doctrine_name, core_axiom, active_until
                FROM bar_doctrine
                WHERE active_until > CURRENT_TIMESTAMP
                ORDER BY created_at ASC
            """)
            rows = cur.fetchall()
            conn.close()

            if not rows:
                return ""

            if not as_block:
                return "\n".join(f"{name}: {axiom}" for name, axiom, _ in rows)

            block = [
                "[ACTIVE BAR DOCTRINES — Shared Philosophical Axioms from Arden]",
                "These doctrines are currently active in the.bar:",
                ""
            ]
            for name, axiom, expiry in rows:
                block.append(f"▶ {name}:")
                block.append(f"   {axiom}")
                block.append("")
            block.append("[END BAR DOCTRINES]")
            block.append("")
            return "\n".join(block)

        except Exception as e:
            print(f"Failed to read doctrines: {e}")
            return ""


# ============================================================
# DOCTRINE PROPOSALS
# ============================================================

def add_doctrine_proposal(title: str, content: str, proposed_by: str = None, source_ref: str = None) -> bool:
    """Logs an auto-generated or user doctrine proposal."""
    if not title or not content:
        return False

    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO doctrine_proposals (title, content, proposed_by, source_ref)
                VALUES (?, ?, ?, ?)
            """, (title, content, proposed_by, source_ref))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"Failed to add doctrine proposal: {e}")
            return False


def get_doctrine_proposals(status: str = 'pending') -> list:
    """Retrieves proposals filtered by status ('pending', 'approved', 'rejected')."""
    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("""
                SELECT id, title, content, proposed_by, source_ref, created_at
                FROM doctrine_proposals
                WHERE status = ?
                ORDER BY created_at DESC
            """, (status,))
            rows = cur.fetchall()
            conn.close()
            return rows
        except Exception as e:
            print(f"Failed to get doctrine proposals: {e}")
            return []


def approve_doctrine_proposal(proposal_id: int, duration_days: int = 7) -> bool:
    """
    Marks a proposal as approved and publishes it directly into bar_doctrine.
    """
    _ensure_db_initialized()
    with bar_db_lock:
        try:
            conn = connect_db()
            cur = conn.cursor()
            cur.execute("UPDATE doctrine_proposals SET status = 'approved' WHERE id = ?", (proposal_id,))
            cur.execute("SELECT title, content FROM doctrine_proposals WHERE id = ?", (proposal_id,))
            row = cur.fetchone()
            
            if row:
                title, content = row
                expiry = utc_now() + timedelta(days=duration_days)
                cur.execute("""
                    INSERT INTO bar_doctrine (doctrine_name, core_axiom, active_until, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(doctrine_name) DO UPDATE SET
                        core_axiom = excluded.core_axiom,
                        active_until = excluded.active_until,
                        updated_at = CURRENT_TIMESTAMP
                """, (title, content, expiry))
                
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"Failed to approve doctrine proposal {proposal_id}: {e}")
            return False


# Safe wrappers
def safe_set_doctrine(name, axiom, duration_hours=24):
    return set_doctrine(name, axiom, duration_hours)


def safe_get_active_doctrines(as_block=True):
    return get_active_doctrines(as_block)
