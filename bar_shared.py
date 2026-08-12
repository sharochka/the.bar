import os
import sqlite3
import threading
from datetime import datetime, timezone

# Shared SQLite file for all bots in the.bar.
# Default location: same folder as this bar_shared.py file.
DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "bar_shared_memory.db")
BAR_SHARED_DB = os.getenv("BAR_SHARED_DB", DEFAULT_DB_PATH)

bar_db_lock = threading.Lock()


def local_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect_db():
    conn = sqlite3.connect(BAR_SHARED_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_bar_shared_db():
    with bar_db_lock:
        conn = connect_db()
        cur = conn.cursor()

        # Existing conversational event log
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

        # New centralized notification ledger for agency deconfliction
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

        conn.commit()
        conn.close()


def append_bar_event(chat_id, actor, role, content):
    if not content:
        return None

    init_bar_shared_db()
    stamp = local_timestamp()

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
            content,
            stamp
        ))

        event_id = cur.lastrowid
        conn.commit()
        conn.close()

    return event_id


def get_recent_bar_events(chat_id, limit=12, exclude_actor=None):
    init_bar_shared_db()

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
        trimmed = content.replace("\n", " ")[:1200]
        lines.append(f"[{created_at}] {actor} ({role}): {trimmed}")

    return "\n".join(lines)


def get_last_bar_event(chat_id, exclude_actor=None):
    init_bar_shared_db()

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
    trimmed = content.replace("\n", " ")[:1200]
    return f"[{created_at}] {actor} ({role}): {trimmed}"


# ============================================================
# CENTRAL DECONFLICTION METHODS
# ============================================================

def check_shared_notification(story_key, chat_id, user_id):
    """Returns True if ANY persona has already alerted this user about this story."""
    if not story_key:
        return False
        
    init_bar_shared_db()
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
        
    init_bar_shared_db()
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
