"""SQLite layout and migrations for the workstream registry."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS work (
    ref TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    coordinator TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL DEFAULT '{}',
    executor TEXT NOT NULL DEFAULT '{}',
    reply_to TEXT NOT NULL DEFAULT '{}',
    ask_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    last_result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    seen_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    progress TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS work_session ON work (session_id);
CREATE INDEX IF NOT EXISTS work_ask ON work (ask_id);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL DEFAULT '',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS steps_open ON steps (ref, ended_at);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    accepted_at REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    who TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_ref ON events (ref, id);
CREATE UNIQUE INDEX IF NOT EXISTS events_key ON events (key) WHERE key != '';
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    ref TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    answered_at REAL NOT NULL DEFAULT 0
);
"""

_ADDED_COLUMNS = (
    ("progress", "TEXT NOT NULL DEFAULT '{}'"),
    ("turn_at", "REAL NOT NULL DEFAULT 0"),
    ("pinned_at", "REAL NOT NULL DEFAULT 0"),
    ("resolved_by", "TEXT NOT NULL DEFAULT ''"),
    ("reopened_at", "REAL NOT NULL DEFAULT 0"),
    ("left_alone_at", "REAL NOT NULL DEFAULT 0"),
    ("host", "TEXT NOT NULL DEFAULT ''"),
)
_ADDED_OUTBOX_COLUMNS = (
    ("delivered_at", "REAL NOT NULL DEFAULT 0"),
    ("own", "INTEGER NOT NULL DEFAULT 0"),
    ("host", "TEXT NOT NULL DEFAULT ''"),
)
# A question about several workstreams names the rest in ``also`` (space
# apart), ``ref`` keeping the first for older apps; ``new`` is what a
# question asked again after a decline says came up since (Eric 2026-11-10).
_ADDED_PROPOSAL_COLUMNS = (
    ("also", "TEXT NOT NULL DEFAULT ''"),
    ("new", "TEXT NOT NULL DEFAULT ''"),
    # The chat it was asked in, when not the Bot Chat (its answer goes there).
    ("chat", "TEXT NOT NULL DEFAULT ''"),
    ("choices", "TEXT NOT NULL DEFAULT '[]'"),
    ("recommended", "TEXT NOT NULL DEFAULT ''"),
    ("going_ahead", "INTEGER NOT NULL DEFAULT 0"),
    # "clarify": a clarify question that ran out unanswered, kept;
    # ``source_id`` is its card's request id.
    ("source", "TEXT NOT NULL DEFAULT ''"),
    ("source_id", "TEXT NOT NULL DEFAULT ''"),
)


def _add_columns(con: sqlite3.Connection) -> None:
    """A registry from before a column was added gets it (a write opens the
    file this way first, so reads after any write see it)."""
    for table, added in (
        ("work", _ADDED_COLUMNS),
        ("outbox", _ADDED_OUTBOX_COLUMNS),
        ("proposals", _ADDED_PROPOSAL_COLUMNS),
    ):
        have = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for name, definition in added:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
