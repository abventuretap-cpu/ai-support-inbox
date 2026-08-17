"""
SQLite storage for conversations and messages.

A plain file-based database is enough for a single-instance support bot —
no need for a separate database server. Conversation state (open/claimed/
closed) and full message history survive bot restarts, unlike an in-memory
dict.
"""

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# DB_PATH env var lets deployment platforms point this at a persistent
# volume (e.g. Railway Volumes mount at /data) — without it, the SQLite
# file lives next to the code and gets wiped on every redeploy, since most
# platforms use an ephemeral filesystem otherwise.
DB_PATH = Path(os.getenv("DB_PATH", str(Path(__file__).parent / "support_bot.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    customer_chat_id INTEGER PRIMARY KEY,
    customer_name TEXT,
    status TEXT NOT NULL DEFAULT 'open',       -- open | claimed | closed
    claimed_by_operator_id INTEGER,
    claimed_by_operator_name TEXT,
    last_message_at TEXT NOT NULL,
    last_customer_message_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_chat_id INTEGER NOT NULL,
    sender TEXT NOT NULL,                       -- customer | ai_draft | operator | system
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_chat_id) REFERENCES conversations (customer_chat_id)
);

CREATE TABLE IF NOT EXISTS response_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_chat_id INTEGER NOT NULL,
    operator_name TEXT NOT NULL,
    action TEXT NOT NULL,                       -- sent_as_is | edited | manual
    processing_time_seconds REAL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_chat_id) REFERENCES conversations (customer_chat_id)
);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_datetime TEXT NOT NULL UNIQUE,          -- ISO 8601; UNIQUE is the double-booking guard
    customer_chat_id INTEGER NOT NULL,
    customer_name TEXT,
    created_at TEXT NOT NULL
);
"""


@dataclass
class Conversation:
    customer_chat_id: int
    customer_name: str
    status: str
    claimed_by_operator_id: int | None
    claimed_by_operator_name: str | None
    last_message_at: str
    last_customer_message_at: str | None = None


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        conn.executescript(SCHEMA)
    _migrate_schema()


def _migrate_schema() -> None:
    """
    Adds columns that don't exist yet in an already-created database file.
    CREATE TABLE IF NOT EXISTS only creates missing tables, not missing
    columns on existing ones — this covers the gap so upgrading the code
    doesn't require deleting the database file.
    """
    migrations = [
        ("conversations", "last_customer_message_at", "TEXT"),
    ]
    with get_conn() as conn:
        for table, column, col_type in migrations:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def upsert_conversation(customer_chat_id: int, customer_name: str, is_customer_message: bool = False) -> None:
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO conversations (customer_chat_id, customer_name, status, last_message_at, last_customer_message_at)
            VALUES (?, ?, 'open', ?, ?)
            ON CONFLICT(customer_chat_id) DO UPDATE SET
                customer_name = excluded.customer_name,
                last_message_at = excluded.last_message_at,
                last_customer_message_at = CASE WHEN ? THEN excluded.last_customer_message_at
                                                 ELSE conversations.last_customer_message_at END
            """,
            (customer_chat_id, customer_name, now, now if is_customer_message else None, is_customer_message),
        )


def add_message(customer_chat_id: int, sender: str, text: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO messages (customer_chat_id, sender, text, created_at) VALUES (?, ?, ?, ?)",
            (customer_chat_id, sender, text, _now()),
        )


def get_history(customer_chat_id: int, limit: int = 20) -> list[dict]:
    """Returns the last `limit` messages for a conversation, oldest first."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT sender, text, created_at FROM messages
            WHERE customer_chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (customer_chat_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def record_response(customer_chat_id: int, operator_name: str, action: str) -> float | None:
    """
    Logs a response event and returns the processing time in seconds
    (time between the customer's message and the operator's action),
    or None if there was no customer message timestamp to compare against.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_customer_message_at FROM conversations WHERE customer_chat_id = ?",
            (customer_chat_id,),
        ).fetchone()

        processing_time = None
        if row and row["last_customer_message_at"]:
            sent_at = datetime.fromisoformat(row["last_customer_message_at"])
            processing_time = (datetime.now(timezone.utc) - sent_at).total_seconds()

        conn.execute(
            "INSERT INTO response_log (customer_chat_id, operator_name, action, processing_time_seconds, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (customer_chat_id, operator_name, action, processing_time, _now()),
        )
    return processing_time


def get_stats() -> dict:
    """Basic aggregate stats — useful for a future dashboard or a quick /stats command."""
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM conversations").fetchone()["c"]
        closed = conn.execute("SELECT COUNT(*) AS c FROM conversations WHERE status = 'closed'").fetchone()["c"]
        avg_row = conn.execute(
            "SELECT AVG(processing_time_seconds) AS avg_t FROM response_log WHERE processing_time_seconds IS NOT NULL"
        ).fetchone()
        as_is_count = conn.execute(
            "SELECT COUNT(*) AS c FROM response_log WHERE action = 'sent_as_is'"
        ).fetchone()["c"]
        total_responses = conn.execute("SELECT COUNT(*) AS c FROM response_log").fetchone()["c"]

    return {
        "total_conversations": total,
        "closed_conversations": closed,
        "avg_processing_time_seconds": avg_row["avg_t"],
        "ai_draft_acceptance_rate": (as_is_count / total_responses) if total_responses else None,
    }


def create_booking(slot_datetime_iso: str, customer_chat_id: int, customer_name: str) -> bool:
    """
    Attempts to book a slot. Returns True if this call won the slot, False
    if it was already booked by someone else — the UNIQUE constraint on
    slot_datetime makes this check atomic, so two operators clicking
    "Book slot" for the same time at the same moment can't both succeed.
    """
    with get_conn() as conn:
        try:
            conn.execute(
                "INSERT INTO bookings (slot_datetime, customer_chat_id, customer_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (slot_datetime_iso, customer_chat_id, customer_name, _now()),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def claim_conversation(customer_chat_id: int, operator_id: int, operator_name: str) -> bool:
    """
    Atomically claims a conversation for an operator. Returns True if this
    call won the claim, False if someone already claimed it first — this is
    the guard against two operators answering the same customer at once.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE conversations
            SET status = 'claimed', claimed_by_operator_id = ?, claimed_by_operator_name = ?
            WHERE customer_chat_id = ? AND status != 'claimed'
            """,
            (operator_id, operator_name, customer_chat_id),
        )
        return cur.rowcount > 0


def release_conversation(customer_chat_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET status = 'open', claimed_by_operator_id = NULL, "
            "claimed_by_operator_name = NULL WHERE customer_chat_id = ?",
            (customer_chat_id,),
        )


def close_conversation(customer_chat_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET status = 'closed' WHERE customer_chat_id = ?",
            (customer_chat_id,),
        )


def get_conversation(customer_chat_id: int) -> Conversation | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE customer_chat_id = ?", (customer_chat_id,)
        ).fetchone()
    return Conversation(**dict(row)) if row else None


def search_conversations(query: str, limit: int = 10) -> list[dict]:
    """Simple substring search across customer names and message text."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT c.customer_chat_id, c.customer_name, c.status, c.last_message_at
            FROM conversations c
            LEFT JOIN messages m ON m.customer_chat_id = c.customer_chat_id
            WHERE c.customer_name LIKE ? OR m.text LIKE ?
            ORDER BY c.last_message_at DESC
            LIMIT ?
            """,
            (f"%{query}%", f"%{query}%", limit),
        ).fetchall()
    return [dict(r) for r in rows]
