"""Read chat place, title and worker details from Hermes."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from . import pulse_hermes as _runtime


def chain_ids(home: Path, chat_id: str) -> set[str]:
    """``chat_id`` and the chats in its compression chain, up and down."""
    rows = _runtime._run(
        home,
        (
            "WITH RECURSIVE up(id, parent) AS (SELECT id, parent_session_id FROM sessions WHERE id = ? "
            "UNION SELECT s.id, s.parent_session_id FROM sessions s JOIN up ON s.id = up.parent), "
            "chain(id) AS (SELECT id FROM up UNION SELECT s.id FROM sessions s JOIN chain c ON s.parent_session_id = c.id) "
            "SELECT id FROM chain"
        ),
        (chat_id,),
    )
    return {row["id"] for row in rows} | {chat_id}


def chat_places(home: Path, ids: Iterable[str]) -> dict[str, tuple[str, float]]:
    """Where each chat in ``ids`` runs and when it last moved: its source
    (Hermes' platform name, "" for the app's own) and the latest activity
    through its compression chain, for Do it to tell a messaging chat or a
    stale one from a good place to act (issue 3827)."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _runtime._run(
        home,
        (
            "WITH RECURSIVE chain(start, id) AS (SELECT id, id FROM sessions WHERE id IN (SELECT value FROM json_each(?)) "
            "UNION SELECT c.start, s.id FROM sessions s JOIN chain c ON s.parent_session_id = c.id "
            "WHERE COALESCE(s.source, '') != 'tool') "
            "SELECT c.start, (SELECT COALESCE(source, '') FROM sessions WHERE id = c.start) AS source, "
            "MAX(MAX(COALESCE(s.last_activity_at, 0), COALESCE(s.started_at, 0), "
            "COALESCE((SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id), 0))) AS moved "
            "FROM chain c JOIN sessions s ON s.id = c.id GROUP BY c.start"
        ),
        (json.dumps(wanted),),
    )
    return {row["start"]: ((row["source"] or "").lower(), float(row["moved"] or 0)) for row in rows}


def chat_titles(home: Path, ids: Iterable[str]) -> dict[str, str]:
    """Titles of the chats in ``ids``."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _runtime._run(
        home,
        "SELECT id, title FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(wanted),),
    )
    return {row["id"]: row["title"] or "" for row in rows}


def worker_tasks(home: Path, ids: Iterable[str]) -> dict[str, str]:
    """The ones of ``ids`` that are a Kanban task's worker, each with its
    task's id ("" when no message names it): a tagged worker's from its
    first message, or that of the session it was compressed from."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _runtime._run(
        home, _runtime._WORKERS, (json.dumps(wanted), _runtime._WORKER_DEPTH, _runtime._PROMPT_TAIL)
    )
    found: dict[str, str] = {}
    for row in rows:
        source = (row["source"] or "").lower()
        tail = row["tail"] if isinstance(row["tail"], str) else ""
        prompt = (
            _runtime._WORKER_PROMPT.search(tail)
            if (row["size"] or 0) <= len(tail) or source == _runtime.WORKER_SOURCE
            else None
        )
        if row["depth"] == 0:
            if source == _runtime.WORKER_SOURCE:
                found[row["start"]] = ""
            elif (
                source in _runtime.LEGACY_WORKER_SOURCES
                and prompt
                and tail.strip().lower().startswith("work kanban task")
            ):
                found[row["start"]] = prompt.group(1)
                continue
        if (
            row["start"] in found
            and not found[row["start"]]
            and source == _runtime.WORKER_SOURCE
            and prompt
        ):
            found[row["start"]] = prompt.group(1)
    return found


def chain_messages(
    home: Path, *, chat_id: str, after_id: int, max_chars: int, limit: int, said: bool = False
) -> list[sqlite3.Row]:
    """``chat_messages`` with ``newest``, through the chat and the sessions
    it continued into (compression, branches): the last ``limit`` visible
    user and assistant rows after row ``after_id``, oldest first. With
    ``said``, only rows with text (not a reply that only called tools)."""
    rows = _runtime._run(
        home,
        (
            "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN chain c "
            "ON s.parent_session_id = c.id) "
            "SELECT id, role, substr("
            + _runtime._shown()
            + ", 1, ?) AS content, timestamp FROM messages "
            "WHERE session_id IN (SELECT id FROM chain) AND id > ? AND role IN ('user', 'assistant') "
            "AND active = 1 AND display_kind IS NULL AND "
            + _runtime._not_summary()
            + " "
            + (_runtime.SAID if said else "")
            + "ORDER BY id DESC LIMIT ?"
        ),
        (chat_id, max_chars, after_id, limit),
    )
    return rows[::-1]
