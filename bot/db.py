"""Tiny SQLite persistence layer.

Everything is stored locally in `data/bot.db`. Each thread keeps one long-lived
connection (SQLite connections are not safe to share), while a process-wide lock
serializes writes. That keeps the async handlers simple without opening a new
connection for every query.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import struct
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

_ENC_PREFIX = "enc:v1:"
_SECRET_MARKERS = ("token", "secret", "password", "cookie", "api_key")

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    user_id TEXT PRIMARY KEY,
    username TEXT,
    joined_at TEXT,
    left_at TEXT,
    joins INTEGER NOT NULL DEFAULT 0,
    leaves INTEGER NOT NULL DEFAULT 0,
    welcomed_at TEXT
);

CREATE TABLE IF NOT EXISTS member_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    channel_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_member_events ON member_events (kind, created_at);
CREATE INDEX IF NOT EXISTS idx_member_events_created ON member_events (created_at);

CREATE TABLE IF NOT EXISTS access_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    admin_note TEXT,
    admin_channel TEXT,
    admin_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_access_status ON access_requests (status, created_at);
CREATE INDEX IF NOT EXISTS idx_access_user ON access_requests (user_id, status);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    target TEXT NOT NULL,
    text TEXT NOT NULL,
    next_run REAL NOT NULL,
    recurrence TEXT,
    kind TEXT NOT NULL DEFAULT 'reminder',
    created_at TEXT NOT NULL,
    last_run REAL,
    done INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (done, next_run);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation TEXT NOT NULL,
    role TEXT NOT NULL,
    user_id TEXT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation, id);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages (created_at);

CREATE TABLE IF NOT EXISTS memory_vectors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL,
    conversation TEXT NOT NULL,
    role TEXT NOT NULL,
    user_id TEXT,
    text TEXT NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    vector BLOB NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (message_id, model)
);
CREATE INDEX IF NOT EXISTS idx_memory_model ON memory_vectors (model, id);
CREATE INDEX IF NOT EXISTS idx_memory_conv ON memory_vectors (conversation, id);
CREATE INDEX IF NOT EXISTS idx_memory_created ON memory_vectors (created_at);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_user ON notes (user_id, id);
CREATE INDEX IF NOT EXISTS idx_notes_created ON notes (created_at);

CREATE TABLE IF NOT EXISTS polls (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT,
    question TEXT NOT NULL,
    options TEXT NOT NULL,
    creator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0,
    anonymous INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_polls_closed ON polls (closed, created_at);

CREATE TABLE IF NOT EXISTS poll_votes (
    poll_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    option_index INTEGER NOT NULL,
    voted_at TEXT NOT NULL,
    PRIMARY KEY (poll_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_signups (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    capacity INTEGER,
    waitlist INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0,
    closes_at REAL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_signup_members (
    signup_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (signup_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_signup_waitlist (
    signup_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (signup_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_checkins (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_checkin_users (
    checkin_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (checkin_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_shift_boards (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    slots_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_shift_claims (
    board_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    slot_index INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (board_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_refresh_queue (
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, item_id)
);

CREATE TABLE IF NOT EXISTS spawn_claim_buttons (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    claimed_by TEXT,
    claimed_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_forms (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    destination_channel_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    message_text TEXT NOT NULL DEFAULT '',
    button_label TEXT NOT NULL DEFAULT 'open form',
    fields_json TEXT NOT NULL DEFAULT '[]',
    anonymous INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_form_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    answers_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    delivered INTEGER NOT NULL DEFAULT 1,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    next_delivery_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_counters (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0,
    goal INTEGER,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_raffles (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    winner TEXT,
    drawn_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_raffle_entries (
    raffle_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (raffle_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_reminder_buttons (
    id TEXT PRIMARY KEY,
    when_text TEXT NOT NULL,
    reminder_text TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spawn_info_buttons (
    id TEXT PRIMARY KEY,
    body TEXT NOT NULL DEFAULT '',
    snippet_name TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_threads (
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    created_at TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT 'bot',
    PRIMARY KEY (channel_id, thread_ts)
);
CREATE INDEX IF NOT EXISTS idx_bot_threads_created ON bot_threads (created_at);

CREATE TABLE IF NOT EXISTS dm_chats (
    user_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, thread_ts)
);
CREATE INDEX IF NOT EXISTS idx_dm_chats_user ON dm_chats (user_id, archived, last_used_at);

CREATE TABLE IF NOT EXISTS dm_secret_threads (
    user_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (user_id, thread_ts)
);
CREATE INDEX IF NOT EXISTS idx_dm_secret_user ON dm_secret_threads (user_id, expires_at);

CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    model TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_day ON ai_usage (day, kind);
CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage (created_at);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks (user_id, done);

CREATE TABLE IF NOT EXISTS user_optouts (
    user_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS muted_places (
    place TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'channel',
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    thread_ts TEXT,
    message_ts TEXT,
    tool_name TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    result TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_actions_status
    ON pending_actions (status, expires_at);

CREATE TABLE IF NOT EXISTS faq_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    section_id TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS bans (
    user_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    thread_ts TEXT,
    prompt TEXT NOT NULL,
    recurrence TEXT,
    next_run REAL NOT NULL,
    created_at TEXT NOT NULL,
    last_run REAL,
    last_result TEXT,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due
    ON scheduled_tasks (enabled, next_run);

CREATE TABLE IF NOT EXISTS games (
    user_id TEXT PRIMARY KEY,
    game TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recap_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'public',
    channel_id TEXT NOT NULL DEFAULT '',
    message_ts TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (channel_id, message_ts)
);
CREATE INDEX IF NOT EXISTS idx_recap_entries_day ON recap_entries (user_id, day);
CREATE INDEX IF NOT EXISTS idx_recap_created ON recap_entries (created_at);

CREATE TABLE IF NOT EXISTS message_counts (
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (user_id, day)
);
CREATE INDEX IF NOT EXISTS idx_message_counts_day ON message_counts (day);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    tools_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS anchors (
    channel_id TEXT PRIMARY KEY,
    text TEXT NOT NULL DEFAULT '',
    message_ts TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT,
    posted_at REAL
);

CREATE TABLE IF NOT EXISTS anchor_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    text TEXT NOT NULL,
    proposed_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    decided_at TEXT,
    decided_by TEXT,
    message_channel TEXT,
    message_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_anchor_proposals_status
    ON anchor_proposals (channel_id, status);

CREATE TABLE IF NOT EXISTS anchor_approvals (
    proposal_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (proposal_id, user_id)
);

CREATE TABLE IF NOT EXISTS snippets (
    name TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT,
    uses INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS help_channels (
    channel_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'ask',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ping_rules (
    channel_id TEXT NOT NULL,
    target TEXT NOT NULL,
    message TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, target)
);

CREATE TABLE IF NOT EXISTS ping_threads (
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    groups TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, thread_ts)
);

CREATE TABLE IF NOT EXISTS ping_warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    user_id TEXT NOT NULL,
    target TEXT NOT NULL,
    warned_at TEXT NOT NULL,
    ignored_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ping_warnings_place ON ping_warnings (channel_id, thread_ts, user_id);
CREATE INDEX IF NOT EXISTS idx_ping_warnings_target ON ping_warnings (channel_id, target, warned_at);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_ts TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    thread_ts TEXT,
    user_id TEXT NOT NULL DEFAULT '',
    author_id TEXT NOT NULL DEFAULT '',
    rating INTEGER,
    kind TEXT NOT NULL DEFAULT 'rating',
    body TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    tools TEXT NOT NULL DEFAULT '[]',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (message_ts, user_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback (created_at);
CREATE INDEX IF NOT EXISTS idx_feedback_kind ON feedback (kind, created_at);
CREATE INDEX IF NOT EXISTS idx_feedback_ts ON feedback (message_ts);

CREATE TABLE IF NOT EXISTS emoji_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    message_ts TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    animated INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'added',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_emoji_uploads_created ON emoji_uploads (created_at);
CREATE INDEX IF NOT EXISTS idx_emoji_uploads_name ON emoji_uploads (name);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="seconds")


def iso_us(dt: datetime | None = None) -> str:
    """Like iso(), with microseconds, where same-second order matters."""
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="microseconds")


def _rank_with_numpy(
    rows: list[dict[str, Any]],
    vector: list[float],
    query_norm: float,
    limit: int,
) -> list[dict[str, Any]] | None:
    """Vectorised cosine ranking. Returns None when numpy is unavailable."""
    try:
        import numpy as np
    except ImportError:
        return None

    dimensions_expected = len(vector)
    matrix: list[Any] = []
    kept: list[dict[str, Any]] = []
    for row in rows:
        if int(row.get("dimensions") or 0) != dimensions_expected:
            continue
        raw = row.get("vector")
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != dimensions_expected * 4:
            continue
        matrix.append(np.frombuffer(raw, dtype=np.float32))
        kept.append(row)
    if not matrix:
        return []

    array = np.vstack(matrix)
    query = np.asarray(vector, dtype=np.float32)
    norms = np.linalg.norm(array, axis=1)
    denominator = norms * query_norm
    with np.errstate(divide="ignore", invalid="ignore"):
        scores = np.where(denominator > 0, (array @ query) / denominator, 0.0)
    order = np.argsort(-scores)[: max(1, limit)]
    return [
        {
            "message_id": kept[index].get("message_id"),
            "conversation": kept[index].get("conversation"),
            "role": kept[index].get("role"),
            "user_id": kept[index].get("user_id"),
            "text": kept[index].get("text"),
            "created_at": kept[index].get("created_at"),
            "score": float(scores[index]),
        }
        for index in order
    ]


def _is_secret_key(key: str) -> bool:
    """kv keys whose values are credentials and must not sit in the db in plaintext."""
    if key == "cache:google_access_token":
        return True
    if not key.startswith("config:"):
        return False
    # `config:api_token:vercel` -> check every segment, `google_oauth_state` is not a secret.
    return any(marker in key.lower() for marker in _SECRET_MARKERS)


def _like_escape(value: str) -> str:
    """Escape LIKE wildcards so user text matches literally (use with ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._write_lock = threading.Lock()
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        self._fernet: Fernet | None = None
        # Single-process bot, single writer: kv values are only changed through
        # kv_set/kv_del, so an in-memory cache is coherent and saves a SQLite
        # round-trip (plus a Fernet decrypt for secret keys) on hot per-message
        # config reads. None means "known absent".
        self._kv_cache: dict[str, str | None] = {}
        self._kv_cache_lock = threading.Lock()

    # ------------------------------------------------------------ encryption
    def _cipher(self) -> Fernet:
        """Key from KV_ENCRYPTION_KEY, else a generated key file next to the db.

        The file protects the database on its own (backups, copies, leaked
        dumps). Set KV_ENCRYPTION_KEY to keep the key off the data disk too.
        """
        if self._fernet is not None:
            return self._fernet
        env_key = os.environ.get("KV_ENCRYPTION_KEY", "").strip()
        if env_key:
            key = env_key.encode()
        else:
            key_path = self.path.parent / ".kv.key"
            if key_path.exists():
                key = key_path.read_bytes().strip()
            else:
                key = Fernet.generate_key()
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(key)
        self._fernet = Fernet(key)
        return self._fernet

    def _seal(self, key: str, value: str) -> str:
        if not _is_secret_key(key) or not value or value.startswith(_ENC_PREFIX):
            return value
        return _ENC_PREFIX + self._cipher().encrypt(value.encode("utf-8")).decode("ascii")

    def _unseal(self, key: str, value: str | None) -> str | None:
        if value is None or not value.startswith(_ENC_PREFIX):
            return value
        try:
            return self._cipher().decrypt(value[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")
        except InvalidToken:
            logger.error(
                "could not decrypt stored value for %s: the encryption key changed or was lost; "
                "re-enter it with /nugget setup",
                key,
            )
            return None

    def _encrypt_existing_secrets(self, conn: sqlite3.Connection) -> None:
        for row in conn.execute("SELECT key, value FROM kv").fetchall():
            if _is_secret_key(row["key"]) and row["value"] and not row["value"].startswith(_ENC_PREFIX):
                conn.execute(
                    "UPDATE kv SET value = ? WHERE key = ?",
                    (self._seal(row["key"], row["value"]), row["key"]),
                )

    # ------------------------------------------------------------------ core
    def _connect(self) -> sqlite3.Connection:
        """Return this thread's long-lived connection.

        Opening a fresh SQLite connection (and re-applying PRAGMAs) for every
        query was measurable overhead: an agent turn performs dozens of small
        reads and a handful of writes. One connection per thread keeps the hot
        path cheap while staying safe for the synchronous call sites.
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL is crash-safe for the database and much faster than the
        # default FULL sync, which fsynced on every single insert.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        self._local.conn = conn
        with self._connections_lock:
            self._connections.append(conn)
        try:
            Path(self.path).chmod(0o600)
        except OSError:
            pass
        return conn

    def close(self) -> None:
        with self._connections_lock:
            connections, self._connections = self._connections, []
        for conn in connections:
            try:
                # let sqlite record planner statistics (ANALYZE as needed) so
                # the next start picks good plans for the new indexes
                conn.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local.conn = None

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            conn = self._connect()
            conn.executescript(SCHEMA)
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(access_requests)").fetchall()
            }
            if "admin_note" not in columns:
                conn.execute("ALTER TABLE access_requests ADD COLUMN admin_note TEXT")

            usage_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(ai_usage)").fetchall()
            }
            if "user_id" not in usage_columns:
                # Older databases predate per-user spend tracking. Keep the
                # column here so the index below can be created after.
                conn.execute(
                    "ALTER TABLE ai_usage ADD COLUMN user_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_usage_user ON ai_usage (day, user_id)"
            )

            thread_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(bot_threads)").fetchall()
            }
            if "owner" not in thread_columns:
                conn.execute(
                    "ALTER TABLE bot_threads ADD COLUMN owner TEXT NOT NULL DEFAULT 'bot'"
                )
            signup_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(spawn_signups)").fetchall()
            }
            if "closed" not in signup_columns:
                conn.execute(
                    "ALTER TABLE spawn_signups ADD COLUMN closed INTEGER NOT NULL DEFAULT 0"
                )
            if "waitlist" not in signup_columns:
                conn.execute(
                    "ALTER TABLE spawn_signups ADD COLUMN waitlist INTEGER NOT NULL DEFAULT 0"
                )
            if "closes_at" not in signup_columns:
                conn.execute("ALTER TABLE spawn_signups ADD COLUMN closes_at REAL")
            poll_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(polls)").fetchall()
            }
            if "anonymous" not in poll_columns:
                conn.execute(
                    "ALTER TABLE polls ADD COLUMN anonymous INTEGER NOT NULL DEFAULT 1"
                )
            form_submission_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(spawn_form_submissions)"
                ).fetchall()
            }
            if "delivered" not in form_submission_columns:
                # Existing rows were already handled when they were created;
                # backfill them as delivered so retries don't re-post history.
                conn.execute(
                    "ALTER TABLE spawn_form_submissions ADD COLUMN delivered INTEGER NOT NULL DEFAULT 1"
                )
                conn.execute(
                    "UPDATE spawn_form_submissions SET delivered = 1"
                )
            if "delivery_attempts" not in form_submission_columns:
                conn.execute(
                    "ALTER TABLE spawn_form_submissions ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "next_delivery_at" not in form_submission_columns:
                conn.execute(
                    "ALTER TABLE spawn_form_submissions ADD COLUMN next_delivery_at TEXT"
                )
            refresh_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(spawn_refresh_queue)"
                ).fetchall()
            }
            if refresh_columns and "attempts" not in refresh_columns:
                conn.execute(
                    "ALTER TABLE spawn_refresh_queue ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
                )
            self._encrypt_existing_secrets(conn)
            conn.commit()

    def _write(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._write_lock:
            conn = self._connect()
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            return int(cur.lastrowid or 0)

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write and return the number of affected rows."""
        with self._write_lock:
            conn = self._connect()
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            return max(0, int(cur.rowcount))

    def _execute_many(
        self, statements: Iterable[tuple[str, Iterable[Any]]]
    ) -> list[int]:
        """Run several writes under one lock/transaction.

        Forgetting a turn must remove its message and embedding together. The
        process-wide write lock also stops a background embedding task from
        re-inserting a vector between the two deletes.
        """
        counts: list[int] = []
        with self._write_lock:
            conn = self._connect()
            try:
                for sql, params in statements:
                    cur = conn.execute(sql, tuple(params))
                    counts.append(max(0, int(cur.rowcount)))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return counts

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        conn = self._connect()
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]

    def _one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        conn = self._connect()
        row = conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------- kv
    def kv_get(self, key: str) -> str | None:
        with self._kv_cache_lock:
            if key in self._kv_cache:
                return self._kv_cache[key]
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        value = self._unseal(key, row["value"]) if row else None
        with self._kv_cache_lock:
            self._kv_cache[key] = value
        return value

    def integrity_check(self) -> str:
        row = self._one("PRAGMA integrity_check")
        return str((row or {}).get("integrity_check") or "unknown")

    def kv_set(self, key: str, value: str) -> None:
        capped_key = key[:200]
        capped_value = str(value)[:100000]
        self._write(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (capped_key, self._seal(key, capped_value)),
        )
        with self._kv_cache_lock:
            self._kv_cache[capped_key] = capped_value

    def kv_del(self, key: str) -> None:
        self._write("DELETE FROM kv WHERE key = ?", (key,))
        with self._kv_cache_lock:
            self._kv_cache[key] = None

    def kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        rows = self._all(
            "SELECT key, value FROM kv WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
            (f"{_like_escape(prefix)}%",),
        )
        return [(r["key"], self._unseal(r["key"], r["value"]) or "") for r in rows]

    # ------------------------------------------------------------- opt-outs
    def opt_out(self, user_id: str, source: str = "") -> None:
        """Remember that someone asked to be left alone.

        This is the durable half of the code of conduct's "leave them alone"
        rule: a single "shut up" only skips one turn, but "leave me alone"
        persists until the person explicitly comes back.
        """
        if not user_id:
            return
        self._write(
            "INSERT INTO user_optouts (user_id, created_at, source) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO NOTHING",
            (user_id, iso(), source),
        )

    def opt_in(self, user_id: str) -> bool:
        """Clear an opt-out. Returns True when one existed."""
        if not user_id:
            return False
        return self._execute("DELETE FROM user_optouts WHERE user_id = ?", (user_id,)) > 0

    def is_opted_out(self, user_id: str | None) -> bool:
        if not user_id:
            return False
        row = self._one("SELECT 1 AS present FROM user_optouts WHERE user_id = ?", (user_id,))
        return row is not None

    def optouts(self) -> list[str]:
        return [row["user_id"] for row in self._all("SELECT user_id FROM user_optouts ORDER BY user_id")]

    # ---------------------------------------------------------- muted places
    def mute_place(
        self, place: str, *, kind: str = "channel", created_by: str = ""
    ) -> bool:
        """Quiet a channel or thread until someone mentions the bot."""
        if not place:
            return False
        self._write(
            "INSERT INTO muted_places (place, kind, created_at, created_by) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(place) DO UPDATE SET "
            "kind = excluded.kind, created_by = excluded.created_by",
            (place, kind, iso(), created_by),
        )
        return True

    def unmute_place(self, place: str) -> bool:
        if not place:
            return False
        return self._execute("DELETE FROM muted_places WHERE place = ?", (place,)) > 0

    def is_place_muted(self, place: str | None) -> bool:
        if not place:
            return False
        return self._one(
            "SELECT 1 AS present FROM muted_places WHERE place = ?", (place,)
        ) is not None

    def muted_places(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT place, kind, created_at, created_by FROM muted_places "
            "ORDER BY created_at"
        )

    # -------------------------------------------------------------- members
    def record_join(
        self, user_id: str, username: str | None = None, channel_id: str | None = None
    ) -> None:
        now = iso()
        self._write(
            """
            INSERT INTO members (user_id, username, joined_at, joins)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, members.username),
                joined_at = excluded.joined_at,
                left_at = NULL,
                joins = members.joins + 1
            """,
            (user_id, (username or "")[:200], now),
        )
        self._write(
            "INSERT INTO member_events (user_id, kind, channel_id, created_at) VALUES (?, 'join', ?, ?)",
            (user_id, channel_id, now),
        )

    def record_leave(self, user_id: str, channel_id: str | None = None) -> None:
        now = iso()
        self._write(
            """
            INSERT INTO members (user_id, left_at, leaves)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                left_at = excluded.left_at,
                leaves = members.leaves + 1
            """,
            (user_id, now),
        )
        self._write(
            "INSERT INTO member_events (user_id, kind, channel_id, created_at) VALUES (?, 'leave', ?, ?)",
            (user_id, channel_id, now),
        )

    def was_welcomed(self, user_id: str) -> bool:
        row = self._one("SELECT welcomed_at FROM members WHERE user_id = ?", (user_id,))
        return bool(row and row.get("welcomed_at"))

    def mark_welcomed(self, user_id: str) -> None:
        self._write(
            "UPDATE members SET welcomed_at = ? WHERE user_id = ?",
            (iso(), user_id),
        )

    def member(self, user_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM members WHERE user_id = ?", (user_id,))

    # ------------------------------------------------------- access requests
    def create_access_request(self, user_id: str, reason: str) -> int:
        return self._write(
            "INSERT INTO access_requests (user_id, reason, created_at) VALUES (?, ?, ?)",
            (user_id, reason[:2000], iso()),
        )

    def access_request(self, request_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM access_requests WHERE id = ?", (request_id,))

    def pending_access_for_user(self, user_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM access_requests WHERE user_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        )

    def last_access_for_user(self, user_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM access_requests WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )

    def pending_access(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM access_requests WHERE status = 'pending' ORDER BY created_at"
        )

    def decide_access(
        self, request_id: int, status: str, decided_by: str, note: str | None = None
    ) -> None:
        self._write(
            "UPDATE access_requests SET status = ?, decided_at = ?, decided_by = ?, "
            "admin_note = ? WHERE id = ?",
            (status, iso(), decided_by, note, request_id),
        )

    def set_access_admin_message(self, request_id: int, channel: str, ts: str) -> None:
        self._write(
            "UPDATE access_requests SET admin_channel = ?, admin_ts = ? WHERE id = ?",
            (channel, ts, request_id),
        )

    def access_counts(self) -> dict[str, int]:
        rows = self._all("SELECT status, COUNT(*) AS n FROM access_requests GROUP BY status")
        return {row["status"]: row["n"] for row in rows}

    # -------------------------------------------------------------- reminders
    def active_reminder_count(self, user_id: str | None = None) -> int:
        if user_id is None:
            row = self._one("SELECT COUNT(*) AS n FROM reminders WHERE done = 0")
        else:
            row = self._one(
                "SELECT COUNT(*) AS n FROM reminders WHERE done = 0 AND user_id = ?",
                (user_id,),
            )
        return int(row["n"]) if row else 0

    def add_reminder(
        self,
        user_id: str,
        target: str,
        text: str,
        next_run: datetime,
        recurrence: str | None,
        kind: str = "reminder",
    ) -> int:
        return self._write(
            "INSERT INTO reminders (user_id, target, text, next_run, recurrence, kind, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, target, text[:2000], next_run.timestamp(), (recurrence[:200] if recurrence else recurrence), (kind or "")[:50], iso()),
        )

    def due_reminders(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or utcnow()
        return self._all(
            "SELECT * FROM reminders WHERE done = 0 AND next_run <= ? ORDER BY next_run",
            (now.timestamp(),),
        )

    def advance_reminder(self, reminder_id: int, next_run: datetime | None) -> None:
        if next_run is None:
            self._write(
                "UPDATE reminders SET done = 1, last_run = ? WHERE id = ?",
                (utcnow().timestamp(), reminder_id),
            )
        else:
            self._write(
                "UPDATE reminders SET next_run = ?, last_run = ? WHERE id = ?",
                (next_run.timestamp(), utcnow().timestamp(), reminder_id),
            )

    def finish_reminder(self, reminder_id: int, error: str | None = None) -> None:
        self._write(
            "UPDATE reminders SET done = 1, last_run = ?, error = ? WHERE id = ?",
            (utcnow().timestamp(), error, reminder_id),
        )

    def reminder(self, reminder_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM reminders WHERE id = ?", (reminder_id,))

    def list_reminders(self, user_id: str | None = None) -> list[dict[str, Any]]:
        if user_id:
            return self._all(
                "SELECT * FROM reminders WHERE done = 0 AND user_id = ? ORDER BY next_run",
                (user_id,),
            )
        return self._all("SELECT * FROM reminders WHERE done = 0 ORDER BY next_run")

    def cancel_reminder(self, reminder_id: int) -> bool:
        with self._write_lock:
            conn = self._connect()
            cur = conn.execute(
                "UPDATE reminders SET done = 1 WHERE id = ? AND done = 0",
                (reminder_id,),
            )
            conn.commit()
            return cur.rowcount > 0

    def cancel_reminders_by_kind(self, kind: str, user_id: str | None = None) -> int:
        with self._write_lock:
            conn = self._connect()
            query = "UPDATE reminders SET done = 1 WHERE done = 0 AND kind = ?"
            params: list[Any] = [kind]
            if user_id:
                query += " AND user_id = ?"
                params.append(user_id)
            cur = conn.execute(query, params)
            conn.commit()
            return cur.rowcount

    def find_recurring(self, kind: str, user_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM reminders WHERE done = 0 AND kind = ? AND user_id = ? LIMIT 1",
            (kind, user_id),
        )

    # --------------------------------------------------------------- messages
    def add_message(self, conversation: str, role: str, user_id: str | None, text: str) -> int:
        # history is re-read through fit_history with a char budget anyway, so
        # storing more than this per message (e.g. a huge voice transcript)
        # is pure bloat
        return self._write(
            "INSERT INTO messages (conversation, role, user_id, text, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (conversation[:200], role[:20], user_id, (text or "")[:20000], iso()),
        )

    def history(self, conversation: str, limit: int) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT role, user_id, text FROM messages WHERE conversation = ? "
            "ORDER BY id DESC LIMIT ?",
            (conversation, max(1, limit)),
        )
        rows.reverse()
        return rows

    def search_messages(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        like = f"%{_like_escape(query)}%"
        return self._all(
            "SELECT conversation, role, user_id, text, created_at FROM messages "
            "WHERE text LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?",
            (like, max(1, limit)),
        )

    def clear_history(self, conversation: str) -> int:
        messages, _vectors = self._execute_many(
            [
                (
                    "DELETE FROM messages WHERE conversation = ?",
                    (conversation,),
                ),
                (
                    "DELETE FROM memory_vectors WHERE conversation = ?",
                    (conversation,),
                ),
            ]
        )
        return messages

    def clear_history_prefix(self, prefix: str) -> int:
        pattern = _like_escape(prefix) + "%"
        messages, _vectors = self._execute_many(
            [
                (
                    "DELETE FROM messages WHERE conversation LIKE ? ESCAPE '\\'",
                    (pattern,),
                ),
                (
                    "DELETE FROM memory_vectors WHERE conversation LIKE ? ESCAPE '\\'",
                    (pattern,),
                ),
            ]
        )
        return messages

    def clear_dm_history(self, user_id: str) -> int:
        """Delete one person's DM turns without prefix-matching another id."""
        exact = f"dm:{user_id}"
        pattern = _like_escape(f"{exact}:") + "%"
        self._execute(
            "DELETE FROM memory_vectors "
            "WHERE conversation = ? OR conversation LIKE ? ESCAPE '\\'",
            (exact, pattern),
        )
        return self._execute(
            "DELETE FROM messages "
            "WHERE conversation = ? OR conversation LIKE ? ESCAPE '\\'",
            (exact, pattern),
        )

    def compact_history(self, conversation: str, summary: str, keep: int = 6) -> int:
        """Replace a conversation with a summary plus its last few turns."""
        rows = self.history(conversation, max(1, keep))
        removed = self.clear_history(conversation)
        self.add_message(
            conversation,
            "assistant",
            "",
            "[compacted earlier context]\n" + summary.strip(),
        )
        for row in rows:
            self.add_message(
                conversation,
                str(row.get("role") or "user"),
                row.get("user_id"),
                str(row.get("text") or ""),
            )
        return removed

    def delete_recent_messages(
        self,
        conversation: str,
        count: int,
        *,
        exclude_newest_user: bool = False,
    ) -> int:
        """Delete the newest stored turns in one conversation.

        ``exclude_newest_user`` skips the turn that asked for the delete: tool
        calls run after the user's message is already saved, so counting it
        would remove one fewer message than the person asked for.
        """
        limit = max(1, min(200, int(count)))
        rows = self._all(
            "SELECT id, role FROM messages WHERE conversation = ? "
            "ORDER BY id DESC LIMIT ?",
            (conversation, limit + (1 if exclude_newest_user else 0)),
        )
        if exclude_newest_user and rows and str(rows[0].get("role")) == "user":
            rows = rows[1:]
        ids = [int(row["id"]) for row in rows[:limit]]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        messages, _vectors = self._execute_many(
            [
                (
                    f"DELETE FROM messages WHERE id IN ({placeholders})",
                    tuple(ids),
                ),
                (
                    f"DELETE FROM memory_vectors WHERE message_id IN ({placeholders})",
                    tuple(ids),
                ),
            ]
        )
        return messages

    def delete_messages_matching(
        self, query: str, conversation: str | None = None
    ) -> int:
        """Delete stored turns whose text contains ``query``.

        ``conversation`` limits the delete to one chat. Without it every saved
        conversation is searched, which is only exposed to the owner.
        """
        if not query.strip():
            return 0
        like = f"%{_like_escape(query)}%"
        if conversation:
            where = "conversation = ? AND text LIKE ? ESCAPE '\\'"
            params: tuple[Any, ...] = (conversation, like)
        else:
            where = "text LIKE ? ESCAPE '\\'"
            params = (like,)
        _vectors, messages = self._execute_many(
            [
                (
                    "DELETE FROM memory_vectors WHERE message_id IN "
                    f"(SELECT id FROM messages WHERE {where})",
                    params,
                ),
                (f"DELETE FROM messages WHERE {where}", params),
            ]
        )
        return messages

    def clear_all_history(self) -> int:
        messages, _vectors = self._execute_many(
            [
                ("DELETE FROM messages", ()),
                ("DELETE FROM memory_vectors", ()),
            ]
        )
        return messages

    def prune_history(self, days: int) -> dict[str, int]:
        if days <= 0:
            return {"messages": 0, "vectors": 0, "usage": 0, "recap_entries": 0, "feedback": 0}
        cutoff = iso(utcnow() - timedelta(days=days))
        messages = self._execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
        vectors = self._execute(
            "DELETE FROM memory_vectors WHERE created_at < ? "
            "OR message_id NOT IN (SELECT id FROM messages)",
            (cutoff,),
        )
        usage = self._execute("DELETE FROM ai_usage WHERE created_at < ?", (cutoff,))
        # the journal is stored memory too; text is capped at insert, and old
        # entries go with the same retention window as chat history
        recaps = self._execute("DELETE FROM recap_entries WHERE created_at < ?", (cutoff,))
        feedback = self._execute("DELETE FROM feedback WHERE created_at < ?", (cutoff,))
        return {
            "messages": messages,
            "vectors": vectors,
            "usage": usage,
            "recap_entries": recaps,
            "feedback": feedback,
        }

    def prune_aux_tables(self, days: int) -> dict[str, int]:
        """Drop old rows from the small usage tables that grow forever.

        `member_events` feeds the 24h/7d join-leave stats and
        `message_counts` feeds the 14-day average, so their cutoff is clamped
        to at least 30 days to keep those windows meaningful. `bot_threads`
        only answers "is this our thread" lookups, so the retention cutoff is
        fine there: ancient threads simply stop auto-continuing.
        """
        if days <= 0:
            return {
                "member_events": 0,
                "message_counts": 0,
                "bot_threads": 0,
                "closed_polls": 0,
                "emoji_uploads": 0,
                "notes": 0,
                "spawn_widgets": 0,
            }
        stats_days = max(days, 30)
        events_cutoff = iso(utcnow() - timedelta(days=stats_days))
        counts_cutoff = (utcnow() - timedelta(days=stats_days)).date().isoformat()
        threads_cutoff = iso(utcnow() - timedelta(days=days))
        member_events = self._execute(
            "DELETE FROM member_events WHERE created_at < ?", (events_cutoff,)
        )
        message_counts = self._execute(
            "DELETE FROM message_counts WHERE day < ?", (counts_cutoff,)
        )
        bot_threads = self._execute(
            "DELETE FROM bot_threads WHERE created_at < ?", (threads_cutoff,)
        )
        # closed polls keep their votes until the poll row goes
        self._execute(
            "DELETE FROM poll_votes WHERE poll_id IN "
            "(SELECT id FROM polls WHERE closed = 1 AND created_at < ?)",
            (threads_cutoff,),
        )
        closed_polls = self._execute(
            "DELETE FROM polls WHERE closed = 1 AND created_at < ?", (threads_cutoff,)
        )
        emoji_uploads = self._execute(
            "DELETE FROM emoji_uploads WHERE created_at < ?", (threads_cutoff,)
        )
        notes = self._execute(
            "DELETE FROM notes WHERE created_at < ?", (threads_cutoff,)
        )
        spawn_widgets = 0
        spawn_widgets += self._execute(
            "DELETE FROM spawn_signups WHERE created_at < ? "
            "AND (closed = 1 OR closes_at IS NULL) "
            "AND id NOT IN (SELECT item_id FROM spawn_refresh_queue WHERE kind = 'signup')",
            (threads_cutoff,),
        )
        for parent, child, column in (
            ("spawn_signups", "spawn_signup_members", "signup_id"),
            ("spawn_checkins", "spawn_checkin_users", "checkin_id"),
            ("spawn_shift_boards", "spawn_shift_claims", "board_id"),
            ("spawn_raffles", "spawn_raffle_entries", "raffle_id"),
        ):
            if parent != "spawn_signups":
                spawn_widgets += self._execute(
                    f"DELETE FROM {parent} WHERE created_at < ?", (threads_cutoff,)
                )
            self._execute(
                f"DELETE FROM {child} WHERE {column} NOT IN "
                f"(SELECT id FROM {parent})"
            )
        self._execute(
            "DELETE FROM spawn_signup_waitlist WHERE signup_id NOT IN "
            "(SELECT id FROM spawn_signups)"
        )
        for table in (
            "spawn_info_buttons",
            "spawn_reminder_buttons",
            "spawn_claim_buttons",
            "spawn_counters",
        ):
            spawn_widgets += self._execute(
                f"DELETE FROM {table} WHERE created_at < ?", (threads_cutoff,)
            )
        spawn_widgets += self._execute(
            "DELETE FROM spawn_forms WHERE created_at < ? AND id NOT IN "
            "(SELECT form_id FROM spawn_form_submissions WHERE delivered = 0)",
            (threads_cutoff,),
        )
        self._execute(
            "DELETE FROM spawn_form_submissions WHERE created_at < ? AND delivered = 1",
            (threads_cutoff,),
        )
        self._execute(
            "DELETE FROM spawn_form_submissions WHERE form_id NOT IN "
            "(SELECT id FROM spawn_forms) AND delivered = 1"
        )
        self._execute(
            "DELETE FROM spawn_refresh_queue WHERE created_at < ?",
            (threads_cutoff,),
        )
        return {
            "member_events": member_events,
            "message_counts": message_counts,
            "bot_threads": bot_threads,
            "closed_polls": closed_polls,
            "emoji_uploads": emoji_uploads,
            "notes": notes,
            "spawn_widgets": spawn_widgets,
        }

    def prune_ephemeral_kv(self, days: int) -> int:
        """Drop dated one-shot kv keys so they cannot accumulate forever.

        Covers the per-day counters (`proactive:YYYY-MM-DD`,
        `quota:hcai:YYYY-MM-DD`, whose date suffix sorts lexically) and the
        per-user report cooldowns (`report:last:<user>`, which store a unix
        timestamp as the value). Config, cache and warned keys are fixed-name
        and overwritten in place, so they are bounded already.
        """
        if days <= 0:
            return 0
        cutoff_day = (utcnow() - timedelta(days=days)).date().isoformat()
        cutoff_ts = (utcnow() - timedelta(days=days)).timestamp()
        rows = self._all(
            "SELECT key, value FROM kv WHERE key LIKE 'proactive:%' "
            "OR key LIKE 'quota:hcai:%' OR key LIKE 'report:last:%'"
        )
        removed = 0
        for row in rows:
            key = str(row["key"])
            value = str(row["value"] or "")
            if key.startswith(("proactive:", "quota:hcai:")):
                keep = key.rsplit(":", 1)[-1] >= cutoff_day
            else:
                try:
                    keep = float(value) >= cutoff_ts
                except (TypeError, ValueError):
                    keep = True  # unreadable value: one row, keep it
            if not keep:
                self.kv_del(key)
                removed += 1
        return removed

    def prune_workflows(self, days: int) -> dict[str, int]:
        """Drop terminal workflow rows that no longer need to be kept.

        Reminders, scheduled tasks, approval cards and anchor proposals are all
        append-only in normal use. Their completed rows can carry tool args and
        a result, so keeping them forever grows the database even when history
        retention is working.
        """
        keys = (
            "reminders",
            "scheduled_tasks",
            "pending_actions",
            "anchor_approvals",
            "anchor_proposals",
            "access_requests",
            "bans",
        )
        if days <= 0:
            return {key: 0 for key in keys}
        now = utcnow() - timedelta(days=days)
        cutoff_iso = iso(now)
        cutoff_ts = now.timestamp()
        counts = self._execute_many(
            [
                (
                    "DELETE FROM reminders WHERE done = 1 "
                    "AND last_run IS NOT NULL AND last_run < ?",
                    (cutoff_ts,),
                ),
                (
                    "DELETE FROM scheduled_tasks WHERE enabled = 0 "
                    "AND last_run IS NOT NULL AND last_run < ?",
                    (cutoff_ts,),
                ),
                (
                    "DELETE FROM pending_actions WHERE status != 'pending' "
                    "AND COALESCE(decided_at, created_at) < ?",
                    (cutoff_iso,),
                ),
                (
                    "DELETE FROM anchor_approvals WHERE proposal_id IN ("
                    "SELECT id FROM anchor_proposals WHERE status != 'pending' "
                    "AND COALESCE(decided_at, created_at) < ?)",
                    (cutoff_iso,),
                ),
                (
                    "DELETE FROM anchor_proposals WHERE status != 'pending' "
                    "AND COALESCE(decided_at, created_at) < ?",
                    (cutoff_iso,),
                ),
                (
                    "DELETE FROM access_requests WHERE status != 'pending' "
                    "AND COALESCE(decided_at, created_at) < ?",
                    (cutoff_iso,),
                ),
                (
                    # expired bans are inert (ban_for/bans filter them), but the
                    # rows would otherwise accumulate forever
                    "DELETE FROM bans WHERE expires_at IS NOT NULL AND expires_at < ?",
                    (cutoff_iso,),
                ),
            ]
        )
        return dict(zip(keys, counts, strict=True))

    def vacuum(self) -> None:
        with self._write_lock:
            conn = self._connect()
            conn.execute("VACUUM")
            conn.commit()

    def add_memory_vector(
        self,
        message_id: int,
        conversation: str,
        role: str,
        user_id: str | None,
        text: str,
        model: str,
        vector: list[float],
    ) -> int:
        if not vector:
            return 0
        blob = struct.pack(f"{len(vector)}f", *[float(value) for value in vector])
        return self._execute(
            "INSERT OR IGNORE INTO memory_vectors "
            "(message_id, conversation, role, user_id, text, model, dimensions, vector, created_at) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM messages WHERE id = ?)",
            (
                message_id,
                conversation,
                role,
                user_id,
                (text or "")[:20000],
                model[:200],
                len(vector),
                sqlite3.Binary(blob),
                iso(),
                message_id,
            ),
        )

    def search_memory_vectors(
        self, model: str, vector: list[float], limit: int = 8
    ) -> list[dict[str, Any]]:
        if not vector:
            return []
        rows = self._all(
            "SELECT message_id, conversation, role, user_id, text, dimensions, vector, created_at "
            "FROM memory_vectors WHERE model = ? "
            "AND message_id IN (SELECT id FROM messages) "
            "ORDER BY id DESC LIMIT 5000",
            (model,),
        )
        query_norm = sum(value * value for value in vector) ** 0.5
        if query_norm <= 0:
            return []

        if rows:
            result = _rank_with_numpy(rows, vector, query_norm, limit)
            if result is not None:
                return result

        scored: list[dict[str, Any]] = []
        for row in rows:
            dimensions = int(row.get("dimensions") or 0)
            if dimensions != len(vector):
                continue
            raw = row.get("vector")
            if not isinstance(raw, (bytes, bytearray)):
                continue
            try:
                stored = struct.unpack(f"{dimensions}f", raw)
            except struct.error:
                continue
            norm = sum(value * value for value in stored) ** 0.5
            if norm <= 0:
                continue
            dot = sum(a * b for a, b in zip(vector, stored))
            scored.append(
                {
                    "message_id": row.get("message_id"),
                    "conversation": row.get("conversation"),
                    "role": row.get("role"),
                    "user_id": row.get("user_id"),
                    "text": row.get("text"),
                    "created_at": row.get("created_at"),
                    "score": dot / (query_norm * norm),
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[: max(1, limit)]

    def messages_without_vectors(
        self, model: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        return self._all(
            "SELECT m.id, m.conversation, m.role, m.user_id, m.text, m.created_at "
            "FROM messages m LEFT JOIN memory_vectors v "
            "ON v.message_id = m.id AND v.model = ? "
            "WHERE v.id IS NULL ORDER BY m.id DESC LIMIT ?",
            (model, max(1, limit)),
        )

    def count_memory_vectors(self, model: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM memory_vectors WHERE model = ? "
            "AND message_id IN (SELECT id FROM messages)",
            (model,),
        )
        return int((row or {}).get("n") or 0)

    # ------------------------------------------------------------------ notes
    def add_note(self, user_id: str, text: str) -> int:
        note_id = self._write(
            "INSERT INTO notes (user_id, text, created_at) VALUES (?, ?, ?)",
            (user_id, text[:4000], iso()),
        )
        # cap stored notes per user: drop the oldest beyond the limit
        self._execute(
            "DELETE FROM notes WHERE user_id = ? AND id NOT IN "
            "(SELECT id FROM notes WHERE user_id = ? ORDER BY id DESC LIMIT 200)",
            (user_id, user_id),
        )
        return note_id

    def get_note(self, note_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT id, user_id, text, created_at FROM notes WHERE id = ?",
            (note_id,),
        )

    def user_notes(self, user_id: str, limit: int = 30) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, text, created_at FROM notes WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, max(1, limit)),
        )

    def delete_note(self, note_id: int, user_id: str | None = None) -> bool:
        if user_id:
            count = self._execute("DELETE FROM notes WHERE id = ? AND user_id = ?", (note_id, user_id))
        else:
            count = self._execute("DELETE FROM notes WHERE id = ?", (note_id,))
        return count > 0

    def delete_notes_matching(self, query: str, user_id: str | None = None) -> int:
        like = f"%{_like_escape(query)}%"
        if user_id:
            return self._execute(
                "DELETE FROM notes WHERE user_id = ? AND text LIKE ? ESCAPE '\\'",
                (user_id, like),
            )
        return self._execute("DELETE FROM notes WHERE text LIKE ? ESCAPE '\\'", (like,))

    def delete_notes_for_topic(self, topic: str) -> int:
        """Delete notes whose stored topic prefix is exactly ``topic``.

        General notes are stored without a prefix, so they need their own
        branch. A LIKE on ``%[topic]%`` would also delete a general note that
        merely mentions another topic in its body.
        """
        if topic == "general":
            return self._execute(
                "DELETE FROM notes WHERE text NOT GLOB '[[]*' "
                "OR text LIKE '[general] %' ESCAPE '\\'"
            )
        pattern = f"[{_like_escape(topic)}] %"
        return self._execute(
            "DELETE FROM notes WHERE text LIKE ? ESCAPE '\\'", (pattern,)
        )

    def search_notes(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        like = f"%{_like_escape(query)}%"
        return self._all(
            "SELECT id, text, created_at FROM notes WHERE text LIKE ? ESCAPE '\\' "
            "ORDER BY id DESC LIMIT ?",
            (like, max(1, limit)),
        )

    def recent_notes(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, text, created_at FROM notes ORDER BY id DESC LIMIT ?",
            (max(1, limit),),
        )

    # ------------------------------------------------------------------ tasks
    def add_task(self, user_id: str, title: str) -> int:
        # 0 means the per-user pending cap was hit; callers report it.
        if self.active_task_count(user_id) >= 200:
            return 0
        return self._write(
            "INSERT INTO tasks (user_id, title, done, created_at) VALUES (?, ?, 0, ?)",
            (user_id, title.strip()[:500], iso()),
        )

    def active_task_count(self, user_id: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM tasks WHERE user_id = ? AND done = 0",
            (user_id,),
        )
        return int((row or {}).get("n") or 0)

    def list_tasks(self, user_id: str, show_all: bool = False, limit: int = 30) -> list[dict[str, Any]]:
        if show_all:
            return self._all(
                "SELECT * FROM tasks WHERE user_id = ? ORDER BY done ASC, id DESC LIMIT ?",
                (user_id, max(1, limit)),
            )
        return self._all(
            "SELECT * FROM tasks WHERE user_id = ? AND done = 0 ORDER BY id ASC LIMIT ?",
            (user_id, max(1, limit)),
        )

    def complete_task(self, task_id: int, user_id: str | None = None) -> bool:
        if user_id:
            count = self._execute(
                "UPDATE tasks SET done = 1, completed_at = ? WHERE id = ? AND user_id = ?",
                (iso(), task_id, user_id),
            )
        else:
            count = self._execute(
                "UPDATE tasks SET done = 1, completed_at = ? WHERE id = ?",
                (iso(), task_id),
            )
        return count > 0

    def uncomplete_task(self, task_id: int, user_id: str | None = None) -> bool:
        if user_id:
            count = self._execute(
                "UPDATE tasks SET done = 0, completed_at = NULL WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            )
        else:
            count = self._execute(
                "UPDATE tasks SET done = 0, completed_at = NULL WHERE id = ?",
                (task_id,),
            )
        return count > 0

    def delete_task(self, task_id: int, user_id: str | None = None) -> bool:
        if user_id:
            count = self._execute(
                "DELETE FROM tasks WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            )
        else:
            count = self._execute(
                "DELETE FROM tasks WHERE id = ?",
                (task_id,),
            )
        return count > 0

    def clear_completed_tasks(self, user_id: str) -> int:
        return self._execute(
            "DELETE FROM tasks WHERE user_id = ? AND done = 1",
            (user_id,),
        )

    # ------------------------------------------------------------------ polls
    def create_poll(
        self,
        poll_id: str,
        channel_id: str,
        question: str,
        options: list[str],
        creator: str,
        anonymous: bool = True,
    ) -> None:
        self._write(
            "INSERT INTO polls (id, channel_id, question, options, creator, created_at, anonymous) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                poll_id,
                channel_id,
                question[:200],
                # cap items, not the encoded string, so the JSON stays valid
                json.dumps([str(option)[:200] for option in list(options)[:10]]),
                creator[:100],
                iso(),
                1 if anonymous else 0,
            ),
        )

    def set_poll_message(self, poll_id: str, ts: str) -> None:
        self._write("UPDATE polls SET message_ts = ? WHERE id = ?", (ts, poll_id))

    def bind_poll_message(self, poll_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE polls SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, poll_id),
        )

    def poll(self, poll_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM polls WHERE id = ?", (poll_id,))
        if row:
            row["options"] = json.loads(row["options"])
        return row

    def close_poll(self, poll_id: str) -> None:
        self._write("UPDATE polls SET closed = 1 WHERE id = ?", (poll_id,))

    def vote_poll(self, poll_id: str, user_id: str, option_index: int) -> None:
        self._write(
            "INSERT INTO poll_votes (poll_id, user_id, option_index, voted_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(poll_id, user_id) DO UPDATE SET "
            "option_index = excluded.option_index, voted_at = excluded.voted_at",
            (poll_id, user_id, option_index, iso()),
        )

    def unvote_poll(self, poll_id: str, user_id: str) -> None:
        self._write("DELETE FROM poll_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id))

    def poll_counts(self, poll_id: str) -> tuple[list[int], int]:
        poll = self.poll(poll_id)
        if not poll:
            return [], 0
        counts = [0] * len(poll["options"])
        rows = self._all(
            "SELECT option_index, COUNT(*) AS n FROM poll_votes WHERE poll_id = ? "
            "GROUP BY option_index",
            (poll_id,),
        )
        for row in rows:
            idx = row["option_index"]
            if 0 <= idx < len(counts):
                counts[idx] = row["n"]
        return counts, sum(counts)

    def poll_voters(self, poll_id: str) -> list[list[str]]:
        """Voter ids per option index, for public polls that show who picked what."""
        poll = self.poll(poll_id)
        if not poll:
            return []
        voters: list[list[str]] = [[] for _ in poll["options"]]
        rows = self._all(
            "SELECT option_index, user_id FROM poll_votes WHERE poll_id = ? "
            "ORDER BY voted_at",
            (poll_id,),
        )
        for row in rows:
            idx = row["option_index"]
            if 0 <= idx < len(voters):
                voters[idx].append(row["user_id"])
        return voters

    # ---------------------------------------------------------- spawned signups
    def create_signup(
        self,
        signup_id: str,
        channel_id: str,
        title: str,
        description: str,
        capacity: int | None,
        created_by: str,
        waitlist: bool = False,
        closes_at: float | None = None,
    ) -> None:
        self._write(
            "INSERT INTO spawn_signups (id, channel_id, title, description, "
            "capacity, waitlist, closes_at, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                signup_id,
                channel_id,
                title[:200],
                description[:1000],
                capacity,
                1 if waitlist else 0,
                closes_at,
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_signup_message(self, signup_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_signups SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, signup_id),
        )

    def signup(self, signup_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_signups WHERE id = ?", (signup_id,))

    def close_signup(self, signup_id: str) -> bool:
        return (
            self._execute(
                "UPDATE spawn_signups SET closed = 1 WHERE id = ?", (signup_id,)
            )
            > 0
        )

    def due_open_signups(self, now: float) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM spawn_signups WHERE closed = 0 "
            "AND closes_at IS NOT NULL AND closes_at <= ? ORDER BY closes_at",
            (now,),
        )

    def delete_signup(self, signup_id: str) -> None:
        self._execute_many(
            [
                ("DELETE FROM spawn_signup_members WHERE signup_id = ?", (signup_id,)),
                ("DELETE FROM spawn_signup_waitlist WHERE signup_id = ?", (signup_id,)),
                ("DELETE FROM spawn_signups WHERE id = ?", (signup_id,)),
            ]
        )

    def signup_members(self, signup_id: str) -> list[str]:
        rows = self._all(
            "SELECT user_id FROM spawn_signup_members WHERE signup_id = ? "
            "ORDER BY created_at, rowid",
            (signup_id,),
        )
        return [str(row["user_id"]) for row in rows]

    def signup_waitlist(self, signup_id: str) -> list[str]:
        rows = self._all(
            "SELECT user_id FROM spawn_signup_waitlist WHERE signup_id = ? "
            "ORDER BY created_at, rowid",
            (signup_id,),
        )
        return [str(row["user_id"]) for row in rows]

    def join_signup(self, signup_id: str, user_id: str) -> str:
        """Add a user under the write lock; returns added/waitlisted/already/already_waitlisted/full/missing/closed."""
        with self._write_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT capacity, waitlist, closed, closes_at "
                    "FROM spawn_signups WHERE id = ?",
                    (signup_id,),
                ).fetchone()
                if row is None:
                    return "missing"
                now = utcnow().timestamp()
                if row["closed"] or (
                    row["closes_at"] is not None
                    and float(row["closes_at"]) <= now
                ):
                    if not row["closed"]:
                        conn.execute(
                            "UPDATE spawn_signups SET closed = 1 WHERE id = ?",
                            (signup_id,),
                        )
                        conn.commit()
                    return "closed"
                existing = conn.execute(
                    "SELECT 1 FROM spawn_signup_members WHERE signup_id = ? AND user_id = ?",
                    (signup_id, user_id),
                ).fetchone()
                if existing is not None:
                    return "already"
                capacity = row["capacity"]
                if capacity is not None:
                    count = conn.execute(
                        "SELECT COUNT(*) AS n FROM spawn_signup_members WHERE signup_id = ?",
                        (signup_id,),
                    ).fetchone()["n"]
                    if int(count) >= int(capacity):
                        if not row["waitlist"]:
                            return "full"
                        waiting = conn.execute(
                            "SELECT 1 FROM spawn_signup_waitlist WHERE signup_id = ? AND user_id = ?",
                            (signup_id, user_id),
                        ).fetchone()
                        if waiting is not None:
                            return "already_waitlisted"
                        conn.execute(
                            "INSERT INTO spawn_signup_waitlist (signup_id, user_id, created_at) "
                            "VALUES (?, ?, ?)",
                            (signup_id, user_id, iso()),
                        )
                        conn.commit()
                        return "waitlisted"
                conn.execute(
                    "INSERT INTO spawn_signup_members (signup_id, user_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (signup_id, user_id, iso()),
                )
                conn.execute(
                    "DELETE FROM spawn_signup_waitlist WHERE signup_id = ? AND user_id = ?",
                    (signup_id, user_id),
                )
                conn.commit()
                return "added"
            except Exception:
                conn.rollback()
                raise

    def leave_signup(self, signup_id: str, user_id: str) -> str:
        with self._write_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT closed, closes_at FROM spawn_signups WHERE id = ?",
                    (signup_id,),
                ).fetchone()
                if row is None:
                    return "missing"
                now = utcnow().timestamp()
                if row["closed"] or (
                    row["closes_at"] is not None
                    and float(row["closes_at"]) <= now
                ):
                    if not row["closed"]:
                        conn.execute(
                            "UPDATE spawn_signups SET closed = 1 WHERE id = ?",
                            (signup_id,),
                        )
                        conn.commit()
                    return "closed"
                removed_wait = conn.execute(
                    "DELETE FROM spawn_signup_waitlist WHERE signup_id = ? AND user_id = ?",
                    (signup_id, user_id),
                ).rowcount
                if removed_wait:
                    conn.commit()
                    return "removed_waitlist"
                removed = conn.execute(
                    "DELETE FROM spawn_signup_members WHERE signup_id = ? AND user_id = ?",
                    (signup_id, user_id),
                ).rowcount
                if not removed:
                    conn.commit()
                    return "not_member"
                waiting = conn.execute(
                    "SELECT user_id FROM spawn_signup_waitlist WHERE signup_id = ? "
                    "ORDER BY created_at, rowid LIMIT 1",
                    (signup_id,),
                ).fetchone()
                if waiting is not None:
                    promoted = str(waiting["user_id"])
                    conn.execute(
                        "INSERT OR IGNORE INTO spawn_signup_members "
                        "(signup_id, user_id, created_at) VALUES (?, ?, ?)",
                        (signup_id, promoted, iso()),
                    )
                    conn.execute(
                        "DELETE FROM spawn_signup_waitlist WHERE signup_id = ? AND user_id = ?",
                        (signup_id, promoted),
                    )
                conn.commit()
                return "removed"
            except Exception:
                conn.rollback()
                raise

    def queue_refresh(self, kind: str, item_id: str) -> None:
        self._write(
            "INSERT INTO spawn_refresh_queue (kind, item_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT(kind, item_id) DO NOTHING",
            (kind[:40], str(item_id)[:100], iso()),
        )

    def clear_refresh(self, kind: str, item_id: str) -> None:
        self._execute(
            "DELETE FROM spawn_refresh_queue WHERE kind = ? AND item_id = ?",
            (kind[:40], str(item_id)[:100]),
        )

    def record_refresh_failure(self, kind: str, item_id: str) -> int:
        """Increment a queued refresh's failures and drop it after 10 tries."""
        key_kind = kind[:40]
        key_id = str(item_id)[:100]
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE spawn_refresh_queue SET attempts = attempts + 1 "
                    "WHERE kind = ? AND item_id = ?",
                    (key_kind, key_id),
                )
                row = conn.execute(
                    "SELECT attempts FROM spawn_refresh_queue "
                    "WHERE kind = ? AND item_id = ?",
                    (key_kind, key_id),
                ).fetchone()
                attempts = int(row["attempts"] or 0) if row else 0
                if attempts >= 10:
                    conn.execute(
                        "DELETE FROM spawn_refresh_queue WHERE kind = ? AND item_id = ?",
                        (key_kind, key_id),
                    )
                conn.commit()
                return attempts
            except Exception:
                conn.rollback()
                raise

    def queued_refreshes(self, kind: str, limit: int = 50) -> list[dict[str, Any]]:
        return self._all(
            "SELECT kind, item_id, attempts FROM spawn_refresh_queue WHERE kind = ? "
            "ORDER BY attempts ASC, created_at, rowid LIMIT ?",
            (kind[:40], max(1, limit)),
        )

    # ----------------------------------------------------------- spawned checkins
    def create_checkin(
        self,
        checkin_id: str,
        channel_id: str,
        title: str,
        description: str,
        created_by: str,
    ) -> None:
        self._write(
            "INSERT INTO spawn_checkins (id, channel_id, title, description, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                checkin_id,
                channel_id,
                title[:200],
                description[:1000],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_checkin_message(self, checkin_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_checkins SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, checkin_id),
        )

    def checkin(self, checkin_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_checkins WHERE id = ?", (checkin_id,))

    def delete_checkin(self, checkin_id: str) -> None:
        self._execute_many(
            [
                ("DELETE FROM spawn_checkin_users WHERE checkin_id = ?", (checkin_id,)),
                ("DELETE FROM spawn_checkins WHERE id = ?", (checkin_id,)),
            ]
        )

    def checkin_members(self, checkin_id: str) -> list[str]:
        rows = self._all(
            "SELECT user_id FROM spawn_checkin_users WHERE checkin_id = ? "
            "ORDER BY created_at, rowid",
            (checkin_id,),
        )
        return [str(row["user_id"]) for row in rows]

    def toggle_checkin(self, checkin_id: str, user_id: str) -> str:
        """Toggle one user's check-in under the write lock."""
        with self._write_lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT 1 FROM spawn_checkins WHERE id = ?", (checkin_id,)
            ).fetchone()
            if row is None:
                return "missing"
            existing = conn.execute(
                "SELECT 1 FROM spawn_checkin_users WHERE checkin_id = ? AND user_id = ?",
                (checkin_id, user_id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "DELETE FROM spawn_checkin_users WHERE checkin_id = ? AND user_id = ?",
                    (checkin_id, user_id),
                )
                conn.commit()
                return "removed"
            conn.execute(
                "INSERT INTO spawn_checkin_users (checkin_id, user_id, created_at) "
                "VALUES (?, ?, ?)",
                (checkin_id, user_id, iso()),
            )
            conn.commit()
            return "added"

    # ----------------------------------------------------- spawned shift boards
    def create_shift_board(
        self,
        board_id: str,
        channel_id: str,
        title: str,
        description: str,
        slots: list[dict[str, Any]],
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_shift_boards (id, channel_id, title, description, "
            "slots_json, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                board_id,
                channel_id,
                title[:200],
                description[:1000],
                json.dumps(slots)[:10000],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_shift_board_message(self, board_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_shift_boards SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, board_id),
        )

    def shift_board(self, board_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_shift_boards WHERE id = ?", (board_id,))

    def delete_shift_board(self, board_id: str) -> None:
        self._execute_many(
            [
                ("DELETE FROM spawn_shift_claims WHERE board_id = ?", (board_id,)),
                ("DELETE FROM spawn_shift_boards WHERE id = ?", (board_id,)),
            ]
        )

    def shift_claims(self, board_id: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT user_id, slot_index FROM spawn_shift_claims WHERE board_id = ? "
            "ORDER BY created_at, rowid",
            (board_id,),
        )

    def claim_shift(self, board_id: str, slot_index: int, user_id: str) -> str:
        """Claim/move one slot under the write lock; returns added/moved/already/full/missing."""
        with self._write_lock:
            conn = self._connect()
            board = conn.execute(
                "SELECT slots_json FROM spawn_shift_boards WHERE id = ?", (board_id,)
            ).fetchone()
            if board is None:
                return "missing"
            try:
                slots = json.loads(board["slots_json"] or "[]")
            except (TypeError, ValueError):
                return "missing"
            if not isinstance(slots, list) or not (0 <= slot_index < len(slots)):
                return "missing"
            capacity = int((slots[slot_index] or {}).get("capacity") or 1)
            current = conn.execute(
                "SELECT slot_index FROM spawn_shift_claims WHERE board_id = ? AND user_id = ?",
                (board_id, user_id),
            ).fetchone()
            if current is not None and int(current["slot_index"]) == slot_index:
                return "already"
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM spawn_shift_claims "
                "WHERE board_id = ? AND slot_index = ?",
                (board_id, slot_index),
            ).fetchone()["n"]
            if int(count) >= capacity:
                return "full"
            if current is not None:
                conn.execute(
                    "UPDATE spawn_shift_claims SET slot_index = ?, created_at = ? "
                    "WHERE board_id = ? AND user_id = ?",
                    (slot_index, iso(), board_id, user_id),
                )
                conn.commit()
                return "moved"
            conn.execute(
                "INSERT INTO spawn_shift_claims (board_id, user_id, slot_index, created_at) "
                "VALUES (?, ?, ?, ?)",
                (board_id, user_id, slot_index, iso()),
            )
            conn.commit()
            return "added"

    def leave_shift(self, board_id: str, user_id: str) -> str:
        removed = self._execute(
            "DELETE FROM spawn_shift_claims WHERE board_id = ? AND user_id = ?",
            (board_id, user_id),
        )
        return "removed" if removed else "not_member"

    # ------------------------------------------------------ spawned claim buttons
    def create_claim_button(
        self,
        claim_id: str,
        channel_id: str,
        title: str,
        description: str,
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_claim_buttons (id, channel_id, title, description, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                claim_id,
                channel_id,
                title[:200],
                description[:1000],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_claim_button_message(self, claim_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_claim_buttons SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, claim_id),
        )

    def claim_button(self, claim_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM spawn_claim_buttons WHERE id = ?", (claim_id,)
        )

    def delete_claim_button(self, claim_id: str) -> None:
        self._execute("DELETE FROM spawn_claim_buttons WHERE id = ?", (claim_id,))

    def toggle_claim_button(self, claim_id: str, user_id: str) -> tuple[str, str]:
        """Claim or release a one-person task button; returns (result, claimant)."""
        with self._write_lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT claimed_by FROM spawn_claim_buttons WHERE id = ?", (claim_id,)
            ).fetchone()
            if row is None:
                return "missing", ""
            claimed_by = str(row["claimed_by"] or "")
            if not claimed_by:
                conn.execute(
                    "UPDATE spawn_claim_buttons SET claimed_by = ?, claimed_at = ? WHERE id = ?",
                    (user_id, iso(), claim_id),
                )
                conn.commit()
                return "claimed", user_id
            if claimed_by == user_id:
                conn.execute(
                    "UPDATE spawn_claim_buttons SET claimed_by = NULL, claimed_at = NULL WHERE id = ?",
                    (claim_id,),
                )
                conn.commit()
                return "released", ""
            return "taken", claimed_by

    # ----------------------------------------------------------- spawned forms
    def create_form(
        self,
        form_id: str,
        channel_id: str,
        destination_channel_id: str,
        title: str,
        description: str,
        message_text: str,
        button_label: str,
        fields: list[dict[str, Any]],
        anonymous: bool,
        created_by: str = "",
    ) -> None:
        fields_json = json.dumps(fields, ensure_ascii=False)
        if len(fields_json) > 20000:
            raise ValueError("form fields payload is too large")
        self._write(
            "INSERT INTO spawn_forms (id, channel_id, destination_channel_id, "
            "title, description, message_text, button_label, fields_json, "
            "anonymous, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                form_id,
                channel_id,
                destination_channel_id or channel_id,
                title[:200],
                description[:1000],
                message_text[:2000],
                button_label[:100],
                fields_json,
                1 if anonymous else 0,
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_form_message(self, form_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_forms SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, form_id),
        )

    def form(self, form_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_forms WHERE id = ?", (form_id,))

    def delete_form(self, form_id: str) -> None:
        self._execute_many(
            [
                ("DELETE FROM spawn_form_submissions WHERE form_id = ?", (form_id,)),
                ("DELETE FROM spawn_forms WHERE id = ?", (form_id,)),
            ]
        )

    def add_form_submission(
        self,
        form_id: str,
        user_id: str,
        answers: list[dict[str, Any]],
        summary: str,
        delivered: bool = False,
    ) -> int:
        safe_answers = [
            {
                "label": str(item.get("label") or "")[:200],
                "value": str(item.get("value") or "")[:4000],
            }
            for item in answers[:20]
            if isinstance(item, dict)
        ]
        answers_json = json.dumps(safe_answers, ensure_ascii=False)
        if len(answers_json) > 200000:
            raise ValueError("form answers payload is too large")
        return self._write(
            "INSERT INTO spawn_form_submissions (form_id, user_id, answers_json, "
            "summary, delivered, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                form_id,
                (user_id or "")[:100],
                answers_json,
                summary[:20000],
                1 if delivered else 0,
                iso(),
            ),
        )

    def mark_form_delivered(self, submission_id: int) -> None:
        self._write(
            "UPDATE spawn_form_submissions SET delivered = 1, next_delivery_at = NULL "
            "WHERE id = ?",
            (int(submission_id),),
        )

    def record_form_delivery_failure(self, submission_id: int) -> int:
        with self._write_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT delivery_attempts FROM spawn_form_submissions WHERE id = ?",
                    (int(submission_id),),
                ).fetchone()
                if row is None:
                    return 0
                attempts = int(row["delivery_attempts"] or 0) + 1
                delays = [0, 30, 120, 600, 3600, 21600, 86400]
                delay = delays[min(attempts - 1, len(delays) - 1)]
                next_at = iso(utcnow() + timedelta(seconds=delay))
                conn.execute(
                    "UPDATE spawn_form_submissions SET delivery_attempts = ?, "
                    "delivered = 0, next_delivery_at = ? WHERE id = ?",
                    (attempts, next_at, int(submission_id)),
                )
                conn.commit()
                return attempts
            except Exception:
                conn.rollback()
                raise

    def pending_form_deliveries(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM spawn_form_submissions WHERE delivered = 0 "
            "AND (next_delivery_at IS NULL OR next_delivery_at <= ?) "
            "ORDER BY id LIMIT ?",
            (iso(), max(1, limit)),
        )

    def form_submission_count(self, form_id: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM spawn_form_submissions WHERE form_id = ?",
            (form_id,),
        )
        return int((row or {}).get("n") or 0)

    def recent_form_submission_count(self, form_id: str, seconds: int = 60) -> int:
        cutoff = iso(utcnow() - timedelta(seconds=max(1, seconds)))
        row = self._one(
            "SELECT COUNT(*) AS n FROM spawn_form_submissions "
            "WHERE form_id = ? AND created_at >= ?",
            (form_id, cutoff),
        )
        return int((row or {}).get("n") or 0)

    def form_submissions(
        self, form_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM spawn_form_submissions WHERE form_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (form_id, max(1, limit)),
        )

    # ------------------------------------------------------------ spawned raffles
    def create_raffle(
        self,
        raffle_id: str,
        channel_id: str,
        title: str,
        description: str,
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_raffles (id, channel_id, title, description, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                raffle_id,
                channel_id,
                title[:200],
                description[:1000],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_raffle_message(self, raffle_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_raffles SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, raffle_id),
        )

    def raffle(self, raffle_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_raffles WHERE id = ?", (raffle_id,))

    def delete_raffle(self, raffle_id: str) -> None:
        self._execute_many(
            [
                ("DELETE FROM spawn_raffle_entries WHERE raffle_id = ?", (raffle_id,)),
                ("DELETE FROM spawn_raffles WHERE id = ?", (raffle_id,)),
            ]
        )

    def raffle_entries(self, raffle_id: str) -> list[str]:
        rows = self._all(
            "SELECT user_id FROM spawn_raffle_entries WHERE raffle_id = ? "
            "ORDER BY created_at, rowid",
            (raffle_id,),
        )
        return [str(row["user_id"]) for row in rows]

    def toggle_raffle_entry(self, raffle_id: str, user_id: str) -> str:
        with self._write_lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT winner FROM spawn_raffles WHERE id = ?", (raffle_id,)
            ).fetchone()
            if row is None:
                return "missing"
            if row["winner"]:
                return "drawn"
            existing = conn.execute(
                "SELECT 1 FROM spawn_raffle_entries WHERE raffle_id = ? AND user_id = ?",
                (raffle_id, user_id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "DELETE FROM spawn_raffle_entries WHERE raffle_id = ? AND user_id = ?",
                    (raffle_id, user_id),
                )
                conn.commit()
                return "left"
            conn.execute(
                "INSERT INTO spawn_raffle_entries (raffle_id, user_id, created_at) "
                "VALUES (?, ?, ?)",
                (raffle_id, user_id, iso()),
            )
            conn.commit()
            return "entered"

    def set_raffle_winner(self, raffle_id: str, winner: str) -> bool:
        return (
            self._execute(
                "UPDATE spawn_raffles SET winner = ?, drawn_at = ? "
                "WHERE id = ? AND winner IS NULL",
                (winner, iso(), raffle_id),
            )
            > 0
        )

    # ----------------------------------------------------------- spawned counters
    def create_counter(
        self,
        counter_id: str,
        channel_id: str,
        title: str,
        description: str,
        goal: int | None,
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_counters (id, channel_id, title, description, goal, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                counter_id,
                channel_id,
                title[:200],
                description[:1000],
                goal,
                (created_by or "")[:100],
                iso(),
            ),
        )

    def set_counter_message(self, counter_id: str, channel_id: str, ts: str) -> None:
        self._write(
            "UPDATE spawn_counters SET channel_id = ?, message_ts = ? WHERE id = ?",
            (channel_id, ts, counter_id),
        )

    def counter(self, counter_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_counters WHERE id = ?", (counter_id,))

    def delete_counter(self, counter_id: str) -> None:
        self._execute("DELETE FROM spawn_counters WHERE id = ?", (counter_id,))

    def increment_counter(self, counter_id: str) -> int | None:
        with self._write_lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT count FROM spawn_counters WHERE id = ?", (counter_id,)
            ).fetchone()
            if row is None:
                return None
            new_count = int(row["count"] or 0) + 1
            conn.execute(
                "UPDATE spawn_counters SET count = ? WHERE id = ?",
                (new_count, counter_id),
            )
            conn.commit()
            return new_count

    def reset_counter(self, counter_id: str) -> bool:
        return (
            self._execute(
                "UPDATE spawn_counters SET count = 0 WHERE id = ?", (counter_id,)
            )
            > 0
        )

    # ------------------------------------------------- spawned reminder buttons
    def create_reminder_button(
        self,
        button_id: str,
        when_text: str,
        reminder_text: str,
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_reminder_buttons (id, when_text, reminder_text, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                button_id,
                when_text[:100],
                reminder_text[:1000],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def reminder_button(self, button_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM spawn_reminder_buttons WHERE id = ?", (button_id,)
        )

    def delete_reminder_button(self, button_id: str) -> None:
        self._execute(
            "DELETE FROM spawn_reminder_buttons WHERE id = ?", (button_id,)
        )

    # ----------------------------------------------------- spawned info buttons
    def create_info_button(
        self,
        info_id: str,
        body: str,
        snippet_name: str = "",
        created_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO spawn_info_buttons (id, body, snippet_name, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                info_id,
                body[:4000],
                snippet_name[:100],
                (created_by or "")[:100],
                iso(),
            ),
        )

    def info_button(self, info_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM spawn_info_buttons WHERE id = ?", (info_id,))

    def delete_info_button(self, info_id: str) -> None:
        self._execute("DELETE FROM spawn_info_buttons WHERE id = ?", (info_id,))

    # ---------------------------------------------------------------- ai usage
    def record_ai_usage(
        self,
        *,
        day: str,
        kind: str,
        model: str,
        user_id: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        self._write(
            "INSERT INTO ai_usage (day, created_at, kind, model, user_id, prompt_tokens, "
            "completion_tokens, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                day,
                iso(),
                kind,
                model,
                user_id or "",
                max(0, int(prompt_tokens)),
                max(0, int(completion_tokens)),
                max(0.0, float(cost_usd)),
            ),
        )

    def ai_usage_summary(self, day: str, user_id: str | None = None) -> tuple[float, int]:
        """(spent_usd, calls) for a day in one indexed query."""
        if user_id is None:
            row = self._one(
                "SELECT COALESCE(SUM(cost_usd), 0) AS total, COUNT(*) AS n "
                "FROM ai_usage WHERE day = ?",
                (day,),
            )
        else:
            row = self._one(
                "SELECT COALESCE(SUM(cost_usd), 0) AS total, COUNT(*) AS n "
                "FROM ai_usage WHERE day = ? AND user_id = ?",
                (day, user_id),
            )
        if not row:
            return 0.0, 0
        return float(row["total"]), int(row["n"])

    def ai_spend(self, day: str, user_id: str | None = None) -> float:
        return self.ai_usage_summary(day, user_id)[0]

    def ai_calls(self, day: str, user_id: str | None = None) -> int:
        return self.ai_usage_summary(day, user_id)[1]

    def ai_usage(self, day: str, user_id: str | None = None) -> list[dict[str, Any]]:
        where = "day = ?" if user_id is None else "day = ? AND user_id = ?"
        params: tuple[Any, ...] = (day,) if user_id is None else (day, user_id)
        return self._all(
            "SELECT kind, model, COUNT(*) AS calls, "
            "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd "
            f"FROM ai_usage WHERE {where} GROUP BY kind, model ORDER BY cost_usd DESC",
            params,
        )

    def ai_usage_by_user(self, day: str, limit: int = 10) -> list[dict[str, Any]]:
        return self._all(
            "SELECT user_id, COUNT(*) AS calls, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd "
            "FROM ai_usage WHERE day = ? AND user_id != '' "
            "GROUP BY user_id ORDER BY cost_usd DESC LIMIT ?",
            (day, max(1, limit)),
        )

    # ---------------------------------------------------------------- threads
    def mark_thread(self, channel_id: str, thread_ts: str, owner: str = "bot") -> None:
        """Record an identity that answered here.

        A thread can belong to both identities: the bot app and boi may reply in
        the same thread, and whichever spoke last must not evict the other.
        """
        self._write(
            "INSERT INTO bot_threads (channel_id, thread_ts, created_at, owner) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(channel_id, thread_ts) DO UPDATE SET owner = "
            "CASE WHEN instr(',' || bot_threads.owner || ',', ',' || excluded.owner || ',') > 0 "
            "THEN bot_threads.owner ELSE bot_threads.owner || ',' || excluded.owner END",
            (channel_id, thread_ts, iso(), owner),
        )

    def thread_owners(self, channel_id: str, thread_ts: str) -> set[str]:
        row = self._one(
            "SELECT owner FROM bot_threads WHERE channel_id = ? AND thread_ts = ?",
            (channel_id, thread_ts),
        )
        raw = str(row["owner"]) if row and row.get("owner") else ""
        return {part for part in raw.split(",") if part}

    def is_thread(self, channel_id: str, thread_ts: str, owner: str | None = None) -> bool:
        owners = self.thread_owners(channel_id, thread_ts)
        if owner:
            return owner in owners
        return bool(owners)

    def thread_owner(self, channel_id: str, thread_ts: str) -> str | None:
        owners = self.thread_owners(channel_id, thread_ts)
        if not owners:
            return None
        return ",".join(sorted(owners))

    # --------------------------------------------------------------- dm chats
    def add_dm_chat(self, user_id: str, thread_ts: str, title: str = "") -> None:
        now = iso()
        self._write(
            "INSERT INTO dm_chats (user_id, thread_ts, title, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, thread_ts) DO UPDATE SET "
            "last_used_at = excluded.last_used_at",
            (user_id, thread_ts, title[:300], now, now),
        )

    def dm_chat(self, user_id: str, thread_ts: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM dm_chats WHERE user_id = ? AND thread_ts = ?",
            (user_id, thread_ts),
        )

    def dm_chats(self, user_id: str, limit: int = 25) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM dm_chats WHERE user_id = ? AND archived = 0 "
            "ORDER BY COALESCE(last_used_at, created_at) DESC LIMIT ?",
            (user_id, max(1, limit)),
        )

    def rename_dm_chat(self, user_id: str, thread_ts: str, title: str) -> bool:
        return (
            self._execute(
                "UPDATE dm_chats SET title = ? WHERE user_id = ? AND thread_ts = ?",
                (title[:300], user_id, thread_ts),
            )
            > 0
        )

    def archive_dm_chat(self, user_id: str, thread_ts: str) -> bool:
        return (
            self._execute(
                "UPDATE dm_chats SET archived = 1 WHERE user_id = ? AND thread_ts = ?",
                (user_id, thread_ts),
            )
            > 0
        )

    def touch_dm_chat(self, user_id: str, thread_ts: str) -> None:
        self._write(
            "UPDATE dm_chats SET last_used_at = ? WHERE user_id = ? AND thread_ts = ?",
            (iso(), user_id, thread_ts),
        )

    def prune_dm_chats(self, user_id: str, keep: int = 50) -> int:
        """Drop the oldest chats past the per-user cap, in one statement."""
        keep = max(1, keep)
        return self._execute(
            "DELETE FROM dm_chats WHERE user_id = ? AND archived = 0 AND thread_ts NOT IN ("
            + "  SELECT thread_ts FROM dm_chats WHERE user_id = ? AND archived = 0 "
            + "  ORDER BY COALESCE(last_used_at, created_at) DESC LIMIT ?"
            + ")",
            (user_id, user_id, keep),
        )

    def prune_old_dm_chats(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = iso(utcnow() - timedelta(days=days))
        return self._execute(
            "DELETE FROM dm_chats WHERE COALESCE(last_used_at, created_at) < ?",
            (cutoff,),
        )

    def active_dm_chat(self, user_id: str) -> str | None:
        return self.kv_get(f"dm_active:{user_id}")

    def set_active_dm_chat(self, user_id: str, thread_ts: str | None) -> None:
        key = f"dm_active:{user_id}"
        if thread_ts:
            self.kv_set(key, thread_ts)
        else:
            self.kv_del(key)

    # ----------------------------------------------------------- secret chats
    def mark_secret_thread(
        self, user_id: str, thread_ts: str, expires_at: str | None = None
    ) -> None:
        self._write(
            "INSERT INTO dm_secret_threads (user_id, thread_ts, created_at, expires_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, thread_ts) DO UPDATE SET "
            "expires_at = excluded.expires_at",
            (user_id, thread_ts, iso(), expires_at),
        )

    def is_secret_thread(self, user_id: str, thread_ts: str) -> bool:
        # A thread that was ever secret stays secret until it is explicitly
        # unmarked. Expiry only drops the in-memory turns; if an old thread
        # became normal again, a late reply would start being saved.
        row = self._one(
            "SELECT 1 AS ok FROM dm_secret_threads WHERE user_id = ? AND thread_ts = ?",
            (user_id, thread_ts),
        )
        return bool(row)

    def unmark_secret_thread(self, user_id: str, thread_ts: str) -> None:
        self._execute(
            "DELETE FROM dm_secret_threads WHERE user_id = ? AND thread_ts = ?",
            (user_id, thread_ts),
        )

    def secret_threads(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM dm_secret_threads WHERE user_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, limit)),
        )

    def prune_secret_threads(self, days: int = 0) -> int:
        if days <= 0:
            return 0
        cutoff = iso(utcnow() - timedelta(days=days))
        return self._execute(
            "DELETE FROM dm_secret_threads WHERE created_at < ?",
            (cutoff,),
        )

    # -------------------------------------------------------------------- faq
    def add_faq(
        self,
        question: str,
        answer: str,
        *,
        section_id: str = "",
        created_by: str = "",
    ) -> int:
        return self._write(
            "INSERT INTO faq_entries (question, answer, section_id, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                question.strip()[:500],
                answer.strip()[:4000],
                section_id or "",
                created_by or "",
                iso(),
            ),
        )

    def list_faq(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM faq_entries ORDER BY id LIMIT ?", (max(1, limit),)
        )

    def update_faq(
        self,
        faq_id: int,
        *,
        question: str = "",
        answer: str = "",
        section_id: str = "",
    ) -> bool:
        row = self._one("SELECT * FROM faq_entries WHERE id = ?", (faq_id,))
        if not row:
            return False
        new_question = question.strip()[:500] if question.strip() else str(row["question"])
        new_answer = answer.strip()[:4000] if answer.strip() else str(row["answer"])
        new_section = section_id if section_id else str(row["section_id"] or "")
        return (
            self._execute(
                "UPDATE faq_entries SET question = ?, answer = ?, section_id = ? WHERE id = ?",
                (new_question, new_answer, new_section, faq_id),
            )
            > 0
        )

    def delete_faq(self, faq_id: int) -> bool:
        return self._execute("DELETE FROM faq_entries WHERE id = ?", (faq_id,)) > 0

    def clear_faq(self) -> int:
        return self._execute("DELETE FROM faq_entries")

    def replace_faq(
        self, entries: list[dict[str, Any]], created_by: str = ""
    ) -> int:
        """Validate all entries, then atomically replace the FAQ table."""
        normalized: list[tuple[str, str, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("each FAQ entry must be an object")
            question = str(entry.get("question") or "").strip()
            answer = str(entry.get("answer") or "").strip()
            if not question or not answer:
                raise ValueError("each FAQ entry needs a question and answer")
            normalized.append(
                (
                    question[:500],
                    answer[:4000],
                    str(entry.get("section_id") or "")[:200],
                )
            )
        if not normalized:
            raise ValueError("no FAQ entries to import")
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM faq_entries")
                now = iso()
                for question, answer, section_id in normalized:
                    conn.execute(
                        "INSERT INTO faq_entries "
                        "(question, answer, section_id, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (question, answer, section_id, created_by[:100], now),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return len(normalized)

    def search_faq(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        words = {
            word
            for word in re.findall(r"[a-z0-9]+", (query or "").lower())
            if len(word) > 2
        }
        if not words:
            return []
        rows = self.list_faq(500)
        scored: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            haystack = f"{row.get('question', '')} {row.get('answer', '')}".lower()
            score = sum(1 for word in words if word in haystack)
            if score:
                scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [row for _score, row in scored[: max(1, limit)]]

    # ------------------------------------------------------------------- bans
    def add_ban(
        self,
        user_id: str,
        *,
        reason: str = "",
        created_by: str = "",
        expires_at: str | None = None,
    ) -> None:
        self._write(
            "INSERT INTO bans (user_id, reason, created_by, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
            "reason = excluded.reason, created_by = excluded.created_by, "
            "created_at = excluded.created_at, expires_at = excluded.expires_at",
            (user_id, (reason or "")[:2000], (created_by or "")[:100], iso(), expires_at),
        )

    def ban_for(self, user_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM bans WHERE user_id = ? AND "
            "(expires_at IS NULL OR expires_at > ?)",
            (user_id, iso()),
        )

    def bans(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM bans WHERE expires_at IS NULL OR expires_at > ? "
            "ORDER BY created_at DESC",
            (iso(),),
        )

    def remove_ban(self, user_id: str) -> bool:
        return self._execute("DELETE FROM bans WHERE user_id = ?", (user_id,)) > 0

    # --------------------------------------------------------- scheduled tasks
    def add_scheduled_task(
        self,
        *,
        user_id: str,
        channel_id: str,
        thread_ts: str | None,
        prompt: str,
        next_run: float,
        recurrence: str | None,
    ) -> int:
        return self._write(
            "INSERT INTO scheduled_tasks (user_id, channel_id, thread_ts, prompt, "
            "recurrence, next_run, created_at, enabled) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (user_id, channel_id, thread_ts, prompt[:6000], (recurrence[:200] if recurrence else recurrence), next_run, iso()),
        )

    def due_scheduled_tasks(self, now: float) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND next_run <= ? "
            "ORDER BY next_run",
            (now,),
        )

    def scheduled_tasks(self, user_id: str | None = None) -> list[dict[str, Any]]:
        if user_id:
            return self._all(
                "SELECT * FROM scheduled_tasks WHERE user_id = ? ORDER BY id",
                (user_id,),
            )
        return self._all("SELECT * FROM scheduled_tasks ORDER BY id")

    def scheduled_task(self, task_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,))

    def advance_scheduled_task(self, task_id: int, next_run: float | None) -> None:
        if next_run is None:
            self._write(
                "UPDATE scheduled_tasks SET enabled = 0, last_run = ? WHERE id = ?",
                (utcnow().timestamp(), task_id),
            )
        else:
            self._write(
                "UPDATE scheduled_tasks SET next_run = ?, last_run = ? WHERE id = ?",
                (next_run, utcnow().timestamp(), task_id),
            )

    def set_scheduled_task_enabled(self, task_id: int, enabled: bool) -> bool:
        return (
            self._execute(
                "UPDATE scheduled_tasks SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, task_id),
            )
            > 0
        )

    def finish_scheduled_task(self, task_id: int, result: str) -> None:
        self._write(
            "UPDATE scheduled_tasks SET last_result = ? WHERE id = ?",
            (result[:4000], task_id),
        )

    def delete_scheduled_task(self, task_id: int, user_id: str | None = None) -> bool:
        if user_id:
            return (
                self._execute(
                    "DELETE FROM scheduled_tasks WHERE id = ? AND user_id = ?",
                    (task_id, user_id),
                )
                > 0
            )
        return self._execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,)) > 0

    # ------------------------------------------------------------------ games
    def set_game(self, user_id: str, game: str, state: str) -> None:
        self._write(
            "INSERT INTO games (user_id, game, state, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET game = excluded.game, "
            "state = excluded.state, updated_at = excluded.updated_at",
            (user_id, (game or "")[:50], (state or "")[:20000], iso()),
        )

    def game(self, user_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM games WHERE user_id = ?", (user_id,))

    def clear_game(self, user_id: str) -> bool:
        return self._execute("DELETE FROM games WHERE user_id = ?", (user_id,)) > 0

    # --------------------------------------------------------- recap journal
    def add_recap_entry(
        self,
        *,
        user_id: str,
        day: str,
        text: str,
        kind: str = "public",
        channel_id: str = "",
        message_ts: str = "",
    ) -> int:
        return self._write(
            "INSERT INTO recap_entries (user_id, day, kind, channel_id, message_ts, "
            "text, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(channel_id, message_ts) DO NOTHING",
            (user_id, day, kind, channel_id, message_ts, text[:8000], iso()),
        )

    def recap_entries(
        self, user_id: str, *, day: str | None = None, since: str | None = None
    ) -> list[dict[str, Any]]:
        if day is not None:
            return self._all(
                "SELECT * FROM recap_entries WHERE user_id = ? AND day = ? "
                "ORDER BY id",
                (user_id, day),
            )
        if since is not None:
            return self._all(
                "SELECT * FROM recap_entries WHERE user_id = ? AND day >= ? "
                "ORDER BY day, id",
                (user_id, since),
            )
        return self._all(
            "SELECT * FROM recap_entries WHERE user_id = ? ORDER BY day DESC, id DESC "
            "LIMIT 100",
            (user_id,),
        )

    # --------------------------------------------------------- message counts
    def set_message_count(self, user_id: str, day: str, count: int) -> None:
        self._write(
            "INSERT INTO message_counts (user_id, day, count, checked_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, day) DO UPDATE SET "
            "count = excluded.count, checked_at = excluded.checked_at",
            (user_id, day, max(0, int(count)), iso()),
        )

    def message_count(self, user_id: str, day: str) -> int | None:
        row = self._one(
            "SELECT count FROM message_counts WHERE user_id = ? AND day = ?",
            (user_id, day),
        )
        return int(row["count"]) if row else None

    # ------------------------------------------------------------ mcp servers
    def add_mcp_server(self, name: str, url: str, created_by: str = "") -> int:
        return self._write(
            "INSERT INTO mcp_servers (name, url, enabled, created_by, created_at, updated_at) "
            "VALUES (?, ?, 1, ?, ?, ?)",
            ((name or "")[:100], (url or "")[:2000], (created_by or "")[:100], iso(), iso()),
        )

    def mcp_server(self, name: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM mcp_servers WHERE name = ?", (name,))

    def mcp_server_by_id(self, server_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM mcp_servers WHERE id = ?", (server_id,))

    def mcp_servers(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM mcp_servers ORDER BY name")

    def enabled_mcp_servers(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM mcp_servers WHERE enabled = 1 ORDER BY name"
        )

    def set_mcp_enabled(self, name: str, enabled: bool) -> bool:
        return (
            self._execute(
                "UPDATE mcp_servers SET enabled = ?, updated_at = ? WHERE name = ?",
                (1 if enabled else 0, iso(), name),
            )
            > 0
        )

    def set_mcp_tools(self, server_id: int, tools: list[dict[str, Any]]) -> None:
        self._write(
            "UPDATE mcp_servers SET tools_json = ?, last_error = '', updated_at = ? "
            "WHERE id = ?",
            (json.dumps(tools, ensure_ascii=False), iso(), server_id),
        )

    def set_mcp_error(self, server_id: int, error: str) -> None:
        self._write(
            "UPDATE mcp_servers SET last_error = ?, updated_at = ? WHERE id = ?",
            (error[:1000], iso(), server_id),
        )

    def delete_mcp_server(self, name: str) -> bool:
        return self._execute("DELETE FROM mcp_servers WHERE name = ?", (name,)) > 0

    # ---------------------------------------------------------------- anchors
    def anchor(self, channel_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM anchors WHERE channel_id = ?", (channel_id,))

    def anchors(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM anchors ORDER BY channel_id")

    def upsert_anchor(
        self,
        channel_id: str,
        text: str,
        *,
        message_ts: str | None = None,
        enabled: bool = True,
        updated_by: str = "",
    ) -> None:
        self._write(
            "INSERT INTO anchors (channel_id, text, message_ts, enabled, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(channel_id) DO UPDATE SET "
            "text = excluded.text, enabled = excluded.enabled, "
            "updated_by = excluded.updated_by, updated_at = excluded.updated_at, "
            "message_ts = COALESCE(excluded.message_ts, anchors.message_ts)",
            (channel_id, text[:3000], message_ts, 1 if enabled else 0, (updated_by or "")[:100], iso()),
        )

    def set_anchor_message(self, channel_id: str, message_ts: str) -> None:
        self._write(
            "UPDATE anchors SET message_ts = ?, posted_at = ? WHERE channel_id = ?",
            (message_ts, utcnow().timestamp(), channel_id),
        )

    def set_anchor_posted_at(self, channel_id: str) -> None:
        self._write(
            "UPDATE anchors SET posted_at = ? WHERE channel_id = ?",
            (utcnow().timestamp(), channel_id),
        )

    def set_anchor_enabled(self, channel_id: str, enabled: bool) -> None:
        self._write(
            "UPDATE anchors SET enabled = ? WHERE channel_id = ?",
            (1 if enabled else 0, channel_id),
        )

    def delete_anchor(self, channel_id: str) -> bool:
        self._execute(
            "DELETE FROM anchor_approvals WHERE proposal_id IN "
            "(SELECT id FROM anchor_proposals WHERE channel_id = ?)",
            (channel_id,),
        )
        self._execute("DELETE FROM anchor_proposals WHERE channel_id = ?", (channel_id,))
        return self._execute("DELETE FROM anchors WHERE channel_id = ?", (channel_id,)) > 0

    def create_anchor_proposal(
        self,
        channel_id: str,
        text: str,
        proposed_by: str,
        expires_at: str | None,
    ) -> int:
        return self._write(
            "INSERT INTO anchor_proposals (channel_id, text, proposed_by, status, "
            "created_at, expires_at) VALUES (?, ?, ?, 'pending', ?, ?)",
            (channel_id, text[:3000], proposed_by, iso(), expires_at),
        )

    def anchor_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM anchor_proposals WHERE id = ?", (proposal_id,)
        )

    def pending_anchor_proposals(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM anchor_proposals WHERE status = 'pending' "
            "ORDER BY created_at, id"
        )

    def pending_anchor_proposal(self, channel_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM anchor_proposals WHERE channel_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (channel_id,),
        )

    def approve_anchor_proposal(self, proposal_id: int, user_id: str) -> bool:
        return (
            self._execute(
                "INSERT INTO anchor_approvals (proposal_id, user_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT(proposal_id, user_id) DO NOTHING",
                (proposal_id, user_id, iso()),
            )
            > 0
        )

    def anchor_approval_count(self, proposal_id: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM anchor_approvals WHERE proposal_id = ?",
            (proposal_id,),
        )
        return int(row["n"]) if row else 0

    def anchor_approvers(self, proposal_id: int) -> list[str]:
        return [
            row["user_id"]
            for row in self._all(
                "SELECT user_id FROM anchor_approvals WHERE proposal_id = ? "
                "ORDER BY created_at",
                (proposal_id,),
            )
        ]

    def set_anchor_proposal_message(
        self, proposal_id: int, channel_id: str, message_ts: str
    ) -> None:
        self._write(
            "UPDATE anchor_proposals SET message_channel = ?, message_ts = ? WHERE id = ?",
            (channel_id, message_ts, proposal_id),
        )

    def expire_anchor_proposals(self, now: str | None = None) -> int:
        moment = now or iso()
        return self._execute(
            "UPDATE anchor_proposals SET status = 'expired', decided_at = ? "
            "WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < ?",
            (moment, moment),
        )

    def decide_anchor_proposal(
        self, proposal_id: int, status: str, decided_by: str = ""
    ) -> None:
        self._write(
            "UPDATE anchor_proposals SET status = ?, decided_at = ?, decided_by = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, iso(), decided_by or "", proposal_id),
        )

    def finish_anchor_applied(self, proposal_id: int, applied_by: str = "") -> bool:
        """Mark an applied proposal, even if expiry raced the Slack post."""
        return (
            self._execute(
                "UPDATE anchor_proposals SET status = 'applied', decided_at = ?, "
                "decided_by = ? WHERE id = ? AND status IN ('pending', 'expired')",
                (iso(), applied_by or "", proposal_id),
            )
            > 0
        )

    # --------------------------------------------------------------- snippets
    def add_snippet(self, name: str, body: str, created_by: str = "") -> None:
        self._write(
            "INSERT INTO snippets (name, body, created_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
            "body = excluded.body, updated_at = excluded.updated_at",
            (name[:100], body[:8000], (created_by or "")[:100], iso(), iso()),
        )

    def snippet(self, name: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM snippets WHERE name = ?", (name,))

    def list_snippets(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM snippets ORDER BY name LIMIT ?", (max(1, limit),)
        )

    def delete_snippet(self, name: str) -> bool:
        return self._execute("DELETE FROM snippets WHERE name = ?", (name,)) > 0

    def use_snippet(self, name: str) -> dict[str, Any] | None:
        self._write("UPDATE snippets SET uses = uses + 1 WHERE name = ?", (name,))
        return self.snippet(name)

    def search_snippets(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        like = f"%{_like_escape(query)}%"
        return self._all(
            "SELECT * FROM snippets WHERE name LIKE ? ESCAPE '\\' "
            "OR body LIKE ? ESCAPE '\\' ORDER BY uses DESC, name LIMIT ?",
            (like, like, max(1, limit)),
        )

    # ----------------------------------------------------------- ping police
    def set_ping_rule(
        self,
        channel_id: str,
        target: str,
        message: str | None = None,
        created_by: str = "",
    ) -> bool:
        """Add or update a rule. Returns True when it was new."""
        existing = self.ping_rule(channel_id, target)
        self._write(
            "INSERT INTO ping_rules (channel_id, target, message, enabled, created_by, created_at) "
            "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(channel_id, target) DO UPDATE SET "
            "message = excluded.message",
            (channel_id, target, message[:1000] if message else None, created_by or "", iso()),
        )
        return existing is None

    def ping_rule(self, channel_id: str, target: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM ping_rules WHERE channel_id = ? AND target = ?",
            (channel_id, target),
        )

    def ping_rules(self, channel_id: str | None = None) -> list[dict[str, Any]]:
        if channel_id is None:
            return self._all("SELECT * FROM ping_rules ORDER BY channel_id, target")
        return self._all(
            "SELECT * FROM ping_rules WHERE channel_id = ? ORDER BY target",
            (channel_id,),
        )

    def set_ping_rule_enabled(self, channel_id: str, target: str, enabled: bool) -> bool:
        return (
            self._execute(
                "UPDATE ping_rules SET enabled = ? WHERE channel_id = ? AND target = ?",
                (1 if enabled else 0, channel_id, target),
            )
            > 0
        )

    def delete_ping_rule(self, channel_id: str, target: str) -> bool:
        return (
            self._execute(
                "DELETE FROM ping_rules WHERE channel_id = ? AND target = ?",
                (channel_id, target),
            )
            > 0
        )

    def add_ping_thread_groups(self, channel_id: str, thread_ts: str, groups: list[str]) -> None:
        """Remember which user groups a thread has pinged (parent or replies)."""
        if not groups:
            return
        row = self._one(
            "SELECT groups FROM ping_threads WHERE channel_id = ? AND thread_ts = ?",
            (channel_id, thread_ts),
        )
        known: list[str] = []
        if row:
            try:
                known = [str(g) for g in json.loads(row["groups"] or "[]")]
            except (TypeError, ValueError):
                known = []
        merged = list(dict.fromkeys(known + list(groups)))
        self._write(
            "INSERT INTO ping_threads (channel_id, thread_ts, groups, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(channel_id, thread_ts) DO UPDATE SET "
            "groups = excluded.groups",
            (channel_id, thread_ts, json.dumps(merged)[:4000], iso()),
        )

    def ping_thread_groups(self, channel_id: str, thread_ts: str) -> list[str]:
        row = self._one(
            "SELECT groups FROM ping_threads WHERE channel_id = ? AND thread_ts = ?",
            (channel_id, thread_ts),
        )
        if not row:
            return []
        try:
            return [str(g) for g in json.loads(row["groups"] or "[]")]
        except (TypeError, ValueError):
            return []

    def record_ping_warnings(
        self, channel_id: str, thread_ts: str, user_id: str, targets: list[str]
    ) -> str:
        """Record warnings and return their timestamp (to undo a failed send)."""
        now = iso_us()
        sql = (
            "INSERT INTO ping_warnings (channel_id, thread_ts, user_id, target, warned_at) "
            "VALUES (?, ?, ?, ?, ?)"
        )
        self._execute_many(
            [(sql, (channel_id, thread_ts, user_id, target, now)) for target in targets]
        )
        return now

    def forget_ping_warnings(
        self, channel_id: str, thread_ts: str, user_id: str, warned_at: str
    ) -> int:
        # Also drops rows already marked ignored: if the send failed, nobody
        # saw the warning, so a post made meanwhile isn't "posted anyway".
        return self._execute(
            "DELETE FROM ping_warnings WHERE channel_id = ? AND thread_ts = ? "
            "AND user_id = ? AND warned_at = ?",
            (channel_id, thread_ts, user_id, warned_at),
        )

    def mark_ping_warnings_ignored(
        self,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        posted_at: datetime | None = None,
    ) -> int:
        """The warned person posted anyway: mark their open warnings there.

        Only warnings from before the post count, so the same message seen a
        second time (bot app and boi both deliver it) can't mark a newer one.
        """
        posted = iso_us(posted_at)
        return self._execute(
            "UPDATE ping_warnings SET ignored_at = ? WHERE channel_id = ? "
            "AND thread_ts = ? AND user_id = ? AND ignored_at IS NULL "
            "AND warned_at <= ?",
            (posted, channel_id, thread_ts, user_id, posted),
        )

    def ping_warning_stats(
        self, channel_id: str | None = None, days: int = 30
    ) -> list[dict[str, Any]]:
        since = iso(datetime.now(timezone.utc) - timedelta(days=max(1, days)))
        where = "warned_at >= ?"
        params: list[Any] = [since]
        if channel_id:
            where += " AND channel_id = ?"
            params.append(channel_id)
        return self._all(
            "SELECT channel_id, target, COUNT(*) AS warned, "
            "SUM(CASE WHEN ignored_at IS NULL THEN 0 ELSE 1 END) AS ignored "
            f"FROM ping_warnings WHERE {where} GROUP BY channel_id, target "
            "ORDER BY warned DESC",
            params,
        )

    def prune_ping_data(self, days: int = 90) -> int:
        """Drop old warnings and threads so the tables don't grow forever."""
        cutoff = iso(datetime.now(timezone.utc) - timedelta(days=max(1, days)))
        removed = self._execute("DELETE FROM ping_warnings WHERE warned_at < ?", (cutoff,))
        removed += self._execute("DELETE FROM ping_threads WHERE created_at < ?", (cutoff,))
        return removed

    # --------------------------------------------------------- help channels
    def add_help_channel(
        self, channel_id: str, mode: str = "ask", created_by: str = ""
    ) -> None:
        self._write(
            "INSERT INTO help_channels (channel_id, mode, created_by, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(channel_id) DO UPDATE SET "
            "mode = excluded.mode",
            (channel_id, mode or "ask", created_by or "", iso()),
        )

    def remove_help_channel(self, channel_id: str) -> bool:
        return (
            self._execute("DELETE FROM help_channels WHERE channel_id = ?", (channel_id,))
            > 0
        )

    def list_help_channels(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM help_channels ORDER BY channel_id")

    def help_channel(self, channel_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM help_channels WHERE channel_id = ?", (channel_id,)
        )

    def is_help_channel(self, channel_id: str) -> bool:
        return self.help_channel(channel_id) is not None

    # --------------------------------------------------------- pending actions
    def create_pending_action(
        self,
        *,
        token: str,
        user_id: str,
        channel_id: str,
        thread_ts: str | None,
        tool_name: str,
        args: str,
        summary: str,
        expires_at: str,
    ) -> str:
        self._write(
            "INSERT INTO pending_actions (id, user_id, channel_id, thread_ts, tool_name, "
            "args, summary, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (
                token,
                user_id,
                channel_id,
                thread_ts,
                tool_name[:100],
                (args or "")[:8000],
                (summary or "")[:500],
                iso(),
                expires_at,
            ),
        )
        return token

    def pending_action(self, token: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM pending_actions WHERE id = ?", (token,))

    def set_pending_action_message(self, token: str, message_ts: str) -> None:
        self._write(
            "UPDATE pending_actions SET message_ts = ? WHERE id = ?",
            (message_ts, token),
        )

    def decide_pending_action(
        self, token: str, status: str, decided_by: str
    ) -> bool:
        changed = self._execute(
            "UPDATE pending_actions SET status = ?, decided_at = ?, decided_by = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, iso(), decided_by, token),
        )
        return changed > 0

    def finish_pending_action(self, token: str, status: str, result: str) -> None:
        self._write(
            "UPDATE pending_actions SET status = ?, result = ?, decided_at = COALESCE(decided_at, ?) "
            "WHERE id = ?",
            (status, result[:8000], iso(), token),
        )

    def clear_pending_action_args(self, token: str) -> None:
        """Drop sensitive tool arguments after the action is decided."""
        self._execute(
            "UPDATE pending_actions SET args = '{}' WHERE id = ?", (token,)
        )

    def expire_pending_actions(self, now: str | None = None) -> int:
        cutoff = now or iso()
        # The sweep may run long after the requester moved on; don't leave a
        # forgotten query sitting in the pending-action row. Keep both updates
        # together so a failure cannot clear args without marking the action.
        _cleared, expired = self._execute_many(
            [
                (
                    "UPDATE pending_actions SET args = '{}' "
                    "WHERE status = 'pending' AND expires_at < ? "
                    "AND tool_name IN ('forget', 'nugget_command')",
                    (cutoff,),
                ),
                (
                    "UPDATE pending_actions SET status = 'expired', decided_at = ? "
                    "WHERE status = 'pending' AND expires_at < ?",
                    (cutoff, cutoff),
                ),
            ]
        )
        return expired

    # --------------------------------------------------------------- feedback
    def add_feedback(
        self,
        *,
        message_ts: str,
        channel_id: str,
        thread_ts: str | None = None,
        user_id: str = "",
        author_id: str = "",
        rating: int | None = None,
        kind: str = "rating",
        body: str = "",
        model: str = "",
        tools: Iterable[str] = (),
        latency_ms: int = 0,
        cost_usd: float = 0.0,
    ) -> int:
        tools_json = json.dumps(list(tools), ensure_ascii=False)
        return self._write(
            "INSERT INTO feedback (message_ts, channel_id, thread_ts, user_id, author_id, "
            "rating, kind, body, model, tools, latency_ms, cost_usd, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(message_ts, user_id, kind) DO UPDATE SET "
            "channel_id = excluded.channel_id, thread_ts = excluded.thread_ts, "
            "author_id = excluded.author_id, rating = excluded.rating, "
            "body = excluded.body, model = excluded.model, tools = excluded.tools, "
            "latency_ms = excluded.latency_ms, cost_usd = excluded.cost_usd",
            (
                message_ts or "",
                channel_id or "",
                thread_ts,
                user_id or "",
                author_id or "",
                rating,
                kind or "rating",
                (body or "")[:2000],
                (model or "")[:200],
                tools_json[:2000],
                max(0, int(latency_ms or 0)),
                max(0.0, float(cost_usd or 0.0)),
                iso(),
            ),
        )

    def delete_feedback(
        self, *, message_ts: str, user_id: str, kind: str = "rating"
    ) -> bool:
        return (
            self._execute(
                "DELETE FROM feedback WHERE message_ts = ? AND user_id = ? AND kind = ?",
                (message_ts, user_id, kind),
            )
            > 0
        )

    # --------------------------------------------------------- emoji uploads
    def add_emoji_upload(
        self,
        *,
        name: str,
        user_id: str,
        channel_id: str = "",
        message_ts: str = "",
        source: str = "",
        animated: bool = False,
        size_bytes: int = 0,
        status: str = "added",
        error: str = "",
    ) -> int:
        return self._write(
            "INSERT INTO emoji_uploads (name, user_id, channel_id, message_ts, source, "
            "animated, bytes, status, error, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (name or "")[:100],
                user_id or "",
                channel_id or "",
                message_ts or "",
                source or "",
                1 if animated else 0,
                int(size_bytes or 0),
                (status or "added")[:50],
                (error or "")[:500],
                iso(),
            ),
        )

    def update_emoji_upload(self, row_id: int, *, status: str, error: str = "") -> None:
        self._execute(
            "UPDATE emoji_uploads SET status = ?, error = ? WHERE id = ?",
            (status or "", error or "", int(row_id)),
        )

    def emoji_uploads(
        self,
        *,
        name: str = "",
        user_id: str = "",
        limit: int = 20,
        status: str = "",
        not_status: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if not_status:
            clauses.append("status != ?")
            params.append(not_status)
        if name:
            clauses.append("name = ?")
            params.append(name)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(max(1, min(200, int(limit or 20))))
        return self._all(
            f"SELECT * FROM emoji_uploads {where}ORDER BY id DESC LIMIT ?",
            params,
        )

    def feedback_answer(self, message_ts: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM feedback WHERE message_ts = ? AND kind = 'answer' "
            "ORDER BY id DESC LIMIT 1",
            (message_ts or "",),
        )

    def latest_feedback_answer(
        self, channel_id: str, thread_ts: str | None = None
    ) -> dict[str, Any] | None:
        if thread_ts:
            return self._one(
                "SELECT * FROM feedback WHERE kind = 'answer' AND channel_id = ? "
                "AND thread_ts = ? ORDER BY id DESC LIMIT 1",
                (channel_id, thread_ts),
            )
        return self._one(
            "SELECT * FROM feedback WHERE kind = 'answer' AND channel_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (channel_id,),
        )

    def feedback_rows(
        self, since: str, *, kind: str | None = None, limit: int = 5000
    ) -> list[dict[str, Any]]:
        if kind:
            return self._all(
                "SELECT * FROM feedback WHERE created_at >= ? AND kind = ? "
                "ORDER BY id DESC LIMIT ?",
                (since, kind, max(1, limit)),
            )
        return self._all(
            "SELECT * FROM feedback WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
            (since, max(1, limit)),
        )

    def feedback_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM feedback")
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, int]:
        since_24h = iso(utcnow() - timedelta(hours=24))
        since_7d = iso(utcnow() - timedelta(days=7))
        one = lambda sql, params=(): int((self._one(sql, params) or {"n": 0})["n"])  # noqa: E731
        return {
            "members": one("SELECT COUNT(*) AS n FROM members"),
            "joins_24h": one("SELECT COUNT(*) AS n FROM member_events WHERE kind = 'join' AND created_at >= ?", (since_24h,)),
            "joins_7d": one("SELECT COUNT(*) AS n FROM member_events WHERE kind = 'join' AND created_at >= ?", (since_7d,)),
            "leaves_24h": one("SELECT COUNT(*) AS n FROM member_events WHERE kind = 'leave' AND created_at >= ?", (since_24h,)),
            "pending_access": one("SELECT COUNT(*) AS n FROM access_requests WHERE status = 'pending'"),
            "approved_access": one("SELECT COUNT(*) AS n FROM access_requests WHERE status = 'approved'"),
            "denied_access": one("SELECT COUNT(*) AS n FROM access_requests WHERE status = 'denied'"),
            "open_polls": one("SELECT COUNT(*) AS n FROM polls WHERE closed = 0"),
            "reminders": one("SELECT COUNT(*) AS n FROM reminders WHERE done = 0"),
            "messages": one("SELECT COUNT(*) AS n FROM messages"),
            "notes": one("SELECT COUNT(*) AS n FROM notes"),
            "tasks": one("SELECT COUNT(*) AS n FROM tasks WHERE done = 0"),
            "feedback": one("SELECT COUNT(*) AS n FROM feedback"),
        }
