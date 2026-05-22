"""SQLite database — single file, tiny dependency, FastAPI-friendly.

Tables:
  devices — one row per device UUID; tracks free-tier analysis count.
  events  — append-only audit log for analytics.

Schema is applied idempotently on app startup. For production with
multiple processes you'd swap this for a real migration tool; for v1
testing this is enough.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .settings import get_settings

_lock = threading.Lock()


# -- Connection management -------------------------------------------------


def _connect() -> sqlite3.Connection:
    db_path = Path(get_settings().db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """Lock-guarded connection. SQLite handles concurrent reads fine but
    writes need serialisation; the lock is cheap at our scale."""
    with _lock:
        conn = _connect()
        try:
            yield conn
        finally:
            conn.close()


# -- Schema ----------------------------------------------------------------


# Table DDL — safe on both fresh and pre-existing DBs (CREATE IF NOT EXISTS).
# We deliberately do NOT include indexes here; indexes go in INDEX_SQL after
# the ALTERs below so they can reference newly-added columns.
TABLES_SQL = [
    """
    CREATE TABLE IF NOT EXISTS devices (
        uuid TEXT PRIMARY KEY,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        analyses_used INTEGER NOT NULL DEFAULT 0,
        user_id INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        google_sub TEXT NOT NULL UNIQUE,
        email TEXT NOT NULL,
        name TEXT,
        picture_url TEXT,
        tier TEXT NOT NULL DEFAULT 'free',
        monthly_count INTEGER NOT NULL DEFAULT 0,
        period_start TEXT NOT NULL,
        dodo_customer_id TEXT,
        dodo_subscription_id TEXT,
        subscription_status TEXT,
        subscription_current_period_end TEXT,
        subscription_cancel_at TEXT,
        plan TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_sessions (
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        last_used_at TEXT NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_uuid TEXT NOT NULL,
        user_id INTEGER,
        kind TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        metadata TEXT
    )
    """,
]

# Idempotent additive ALTERs for DBs that pre-date the user_id column.
# SQLite has no IF NOT EXISTS for ADD COLUMN, so we catch the duplicate
# error explicitly.
ALTER_SQL_ADDITIVE = [
    "ALTER TABLE devices ADD COLUMN user_id INTEGER",
    "ALTER TABLE events ADD COLUMN user_id INTEGER",
    "ALTER TABLE users ADD COLUMN dodo_customer_id TEXT",
    "ALTER TABLE users ADD COLUMN dodo_subscription_id TEXT",
    "ALTER TABLE users ADD COLUMN subscription_status TEXT",
    "ALTER TABLE users ADD COLUMN subscription_current_period_end TEXT",
    "ALTER TABLE users ADD COLUMN subscription_cancel_at TEXT",
    "ALTER TABLE users ADD COLUMN plan TEXT",
]

# Indexes — built last so they can reference user_id (which the ALTERs
# guarantee is present).
INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_device_kind ON events(device_uuid, kind)",
    "CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_occurred_at ON events(occurred_at)",
]


def init_db() -> None:
    with get_conn() as conn:
        for stmt in TABLES_SQL:
            conn.execute(stmt)
        for stmt in ALTER_SQL_ADDITIVE:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
        for stmt in INDEX_SQL:
            conn.execute(stmt)


# -- Event helper ----------------------------------------------------------


def log_event(
    device_uuid: str,
    kind: str,
    metadata: dict[str, Any] | None = None,
    *,
    occurred_at: str,
    user_id: int | None = None,
) -> None:
    payload = json.dumps(metadata, ensure_ascii=False) if metadata else None
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO events (device_uuid, user_id, kind, occurred_at, metadata) "
            "VALUES (?, ?, ?, ?, ?)",
            (device_uuid, user_id, kind, occurred_at, payload),
        )
