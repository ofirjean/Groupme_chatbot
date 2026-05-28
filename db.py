"""
db.py
-----
SQLite layer. Single connection shared across threads (the scheduler runs
jobs on background threads while Tkinter runs on the main thread). We use
a re-entrant lock around writes and `check_same_thread=False`.

Schema:
    campaigns(id, group_id, group_name, name, date, location, description,
              rsvp_link, sender_name, model, daily_limit, status, created_at)
    outreach(id, campaign_id, user_id, nickname, status, opener_message,
             last_message_id, last_contact, opener_sent_at, created_at)
    messages(id, outreach_id, role, content, timestamp)
    activity_log(id, ts, kind, text)
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from config import DB_PATH


_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(DB_PATH),
        detect_types=sqlite3.PARSE_DECLTYPES,
        check_same_thread=False,
        isolation_level=None,  # autocommit; we use transactions explicitly
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = _connect()
        _ensure_schema(_conn)
    return _conn


@contextmanager
def transaction():
    """Serialised write transaction across threads."""
    conn = get_conn()
    with _lock:
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _ensure_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS campaigns (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id        TEXT NOT NULL,
            group_name      TEXT,
            name            TEXT NOT NULL,
            date            TEXT,
            location        TEXT,
            description     TEXT,
            rsvp_link       TEXT,
            sender_name     TEXT,
            model           TEXT,
            daily_limit     INTEGER NOT NULL DEFAULT 8,
            status          TEXT NOT NULL DEFAULT 'active', -- active|paused|finished
            created_at      TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS outreach (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id     INTEGER NOT NULL,
            user_id         TEXT NOT NULL,
            nickname        TEXT,
            status          TEXT NOT NULL DEFAULT 'pending',
                            -- pending|sent|replied|interested|done|error
            opener_message  TEXT,
            last_message_id TEXT,
            last_contact    TEXT,
            opener_sent_at  TEXT,
            created_at      TEXT NOT NULL,
            FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
            UNIQUE(campaign_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS messages (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            outreach_id     INTEGER NOT NULL,
            role            TEXT NOT NULL,         -- 'sent' | 'received'
            content         TEXT NOT NULL,
            timestamp       TEXT NOT NULL,
            external_id     TEXT,
            FOREIGN KEY(outreach_id) REFERENCES outreach(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS activity_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              TEXT NOT NULL,
            kind            TEXT NOT NULL,
            text            TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_outreach_campaign
            ON outreach(campaign_id, status);
        CREATE INDEX IF NOT EXISTS idx_messages_outreach
            ON messages(outreach_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_activity_ts
            ON activity_log(ts DESC);
        """
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Campaign helpers
# ---------------------------------------------------------------------------
def create_campaign(
    group_id: str,
    group_name: str,
    name: str,
    date: str,
    location: str,
    description: str,
    rsvp_link: str,
    sender_name: str,
    model: str,
    daily_limit: int,
) -> int:
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO campaigns (group_id, group_name, name, date, location,
                                   description, rsvp_link, sender_name, model,
                                   daily_limit, status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?, 'active', ?)
            """,
            (
                group_id, group_name, name, date, location, description,
                rsvp_link, sender_name, model, daily_limit, now_iso(),
            ),
        )
        return int(cur.lastrowid)


def get_campaign(campaign_id: int) -> Optional[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM campaigns WHERE id = ?", (campaign_id,)
    )
    return cur.fetchone()


def list_campaigns(active_only: bool = False) -> list[sqlite3.Row]:
    if active_only:
        cur = get_conn().execute(
            "SELECT * FROM campaigns WHERE status IN ('active','paused') "
            "ORDER BY created_at DESC"
        )
    else:
        cur = get_conn().execute(
            "SELECT * FROM campaigns ORDER BY created_at DESC"
        )
    return cur.fetchall()


def set_campaign_status(campaign_id: int, status: str) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE campaigns SET status = ? WHERE id = ?",
            (status, campaign_id),
        )


# ---------------------------------------------------------------------------
# Outreach helpers
# ---------------------------------------------------------------------------
def add_outreach_targets(
    campaign_id: int, members: Iterable[dict[str, Any]]
) -> int:
    """Insert pending outreach rows for each member. Returns count inserted."""
    inserted = 0
    with transaction() as conn:
        for m in members:
            try:
                conn.execute(
                    """
                    INSERT INTO outreach (campaign_id, user_id, nickname,
                                          status, created_at)
                    VALUES (?, ?, ?, 'pending', ?)
                    """,
                    (campaign_id, str(m["user_id"]),
                     m.get("nickname") or m.get("name") or "",
                     now_iso()),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                # Duplicate (campaign_id, user_id)
                continue
    return inserted


def get_outreach(outreach_id: int) -> Optional[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM outreach WHERE id = ?", (outreach_id,)
    )
    return cur.fetchone()


def get_outreach_by_user(campaign_id: int, user_id: str) -> Optional[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM outreach WHERE campaign_id = ? AND user_id = ?",
        (campaign_id, user_id),
    )
    return cur.fetchone()


def list_outreach(
    campaign_id: int, statuses: Optional[Iterable[str]] = None
) -> list[sqlite3.Row]:
    if statuses:
        placeholders = ",".join("?" * len(list(statuses)))
        statuses = list(statuses)
        cur = get_conn().execute(
            f"SELECT * FROM outreach WHERE campaign_id = ? "
            f"AND status IN ({placeholders}) ORDER BY id",
            (campaign_id, *statuses),
        )
    else:
        cur = get_conn().execute(
            "SELECT * FROM outreach WHERE campaign_id = ? ORDER BY id",
            (campaign_id,),
        )
    return cur.fetchall()


def pick_pending(campaign_id: int, limit: int) -> list[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM outreach WHERE campaign_id = ? AND status = 'pending' "
        "ORDER BY id LIMIT ?",
        (campaign_id, limit),
    )
    return cur.fetchall()


def update_outreach(outreach_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields.keys())
    vals = list(fields.values()) + [outreach_id]
    with transaction() as conn:
        conn.execute(f"UPDATE outreach SET {cols} WHERE id = ?", vals)


def count_sent_today(campaign_id: int) -> int:
    """Count openers sent today (UTC date) for a campaign."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cur = get_conn().execute(
        "SELECT COUNT(*) AS c FROM outreach "
        "WHERE campaign_id = ? AND opener_sent_at LIKE ?",
        (campaign_id, f"{today}%"),
    )
    return int(cur.fetchone()["c"])


def status_counts(campaign_id: int) -> dict[str, int]:
    cur = get_conn().execute(
        "SELECT status, COUNT(*) AS c FROM outreach "
        "WHERE campaign_id = ? GROUP BY status",
        (campaign_id,),
    )
    counts = {"pending": 0, "sent": 0, "replied": 0,
              "interested": 0, "done": 0, "error": 0}
    for row in cur.fetchall():
        counts[row["status"]] = row["c"]
    return counts


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def add_message(
    outreach_id: int, role: str, content: str,
    external_id: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> int:
    ts = timestamp or now_iso()
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (outreach_id, role, content, timestamp,
                                  external_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (outreach_id, role, content, ts, external_id),
        )
        return int(cur.lastrowid)


def get_messages(outreach_id: int) -> list[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM messages WHERE outreach_id = ? ORDER BY id",
        (outreach_id,),
    )
    return cur.fetchall()


# ---------------------------------------------------------------------------
# Activity log (UI feed)
# ---------------------------------------------------------------------------
def log_activity(kind: str, text: str) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT INTO activity_log (ts, kind, text) VALUES (?, ?, ?)",
            (now_iso(), kind, text),
        )


def recent_activity(limit: int = 200) -> list[sqlite3.Row]:
    cur = get_conn().execute(
        "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return cur.fetchall()


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
