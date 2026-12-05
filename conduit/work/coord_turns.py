"""Identify who started a turn from the saved Hermes prompts."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import work_store

# User rows Hermes writes itself, nobody's message: its summary of the chat
# so far, the request for a final answer when a turn runs out of
# iterations, its continue and recovery nudges ("[System: Your previous ..."), and its
# notes that a background process or subagent finished. A workstream that
# ran out of iterations once passed for the user writing in its chat, so its
# Bot Chat answered [SILENT] to the result (2026-11-15, Furina's W21).
_HERMES_ROWS = (
    "[CONTEXT COMPACTION",
    "[CONTEXT SUMMARY]:",
    "You've reached the maximum number of tool-calling iterations",
    "Continue from the compressed conversation context above.",
    "[System: Your previous ",
    "[System: The previous response ",
    "[System: Continue now.",
    "[IMPORTANT: Background process ",
    "[ASYNC COMPLETE",
    "[ASYNC DELEGATION",
    "[ASYNC BATCH",
    "A background subagent you dispatched earlier has finished.",
    "A background fan-out of ",
)
# The summary a context engine plugin writes in place of Hermes' own: LCM-X
# (hermes-lcm-x, engine.py _summary_part_text) stores its frontier as a user
# row of parts headed "[Session Arc Summary (d1, node 22)]", and a
# compaction carries it forward as a fresh row. Its header as LCM-X matches
# it (_LCM_SUMMARY_PART_HEADER_RE); artifacts_index holds the same one
# (tests/test_artifacts.py) and pulse_hermes its shape in SQL.
LCM_SUMMARY_HEADER = re.compile(
    r"\[(?:Recent|Session Arc|Durable|Depth-\d+) Summary \(d\d+, node \d+\)\]\n"
)
_WAKE_STARTS = "Work update from "
# The work updates that carried another bot's ask (their outbox rows):
# answering it, with a workstream when it takes one, is what that turn is
# for. Kept by the plugin as it sends one, never read from the update's
# words, which hold what workers reported.
_ASK_WAKES = "ask_wakes"
_ASK_WAKES_KEPT = 20
_ASK_WAKE_AGE_S = 6 * 3600.0


def mode(store: work_store.Store) -> str:
    try:
        return store.coordination()
    except sqlite3.Error:
        return "off"


def ask_wake_sent(store: work_store.Store, item: str) -> list[str]:
    """Notes that this work update (its outbox row) carried another bot's
    ask, or the user's yes tapped on a question's card: either makes its
    turn someone's to have acted on, not one the Bot Chat started itself."""
    try:
        kept = json.loads(store.get_meta(_ASK_WAKES) or "[]")
    except ValueError:
        kept = []
    before = [name for name in kept if isinstance(name, str)] if isinstance(kept, list) else []
    marks = [*before, item]
    store.set_meta(_ASK_WAKES, json.dumps(marks[-_ASK_WAKES_KEPT:]))
    return marks[:-_ASK_WAKES_KEPT]  # what this pushed out


def ask_wake_unsent(store: work_store.Store, item: str, before: list[str]) -> None:
    """Takes back ask_wake_sent for an update that never went out: ``before``
    (the marks ask_wake_sent pushed out, which it returned) comes back, so a
    full list loses none of the real updates that one pushed out, and no
    other update's mark comes back with it."""
    try:
        kept = json.loads(store.get_meta(_ASK_WAKES) or "[]")
    except ValueError:
        kept = []
    now = (
        [name for name in kept if isinstance(name, str) and name != item]
        if isinstance(kept, list)
        else []
    )
    restored = [name for name in before if name not in now] + now
    store.set_meta(_ASK_WAKES, json.dumps(restored[-_ASK_WAKES_KEPT:]))


def _carries_ask(store: work_store.Store | None, content: str) -> bool:
    """Whether this saved message holds a work update the plugin sent with
    another bot's ask or the user's tapped yes in it, whole."""
    if store is None:
        return False
    try:
        kept = set(json.loads(store.get_meta(_ASK_WAKES) or "[]"))
        rows = store.outbox_rows("", "wake") if kept else []
    except (ValueError, TypeError, sqlite3.Error):
        return False
    since = time.time() - _ASK_WAKE_AGE_S
    return any(
        row["id"] in kept and row["created_at"] >= since and row["text"] and row["text"] in content
        for row in rows
    )


def _turn_prompts(home: Path, session_id: Any) -> list[tuple[str, Any]] | None:
    """The prompts of the turn under way in this chat, each with its
    display kind: the user rows since the last reply that ended a turn (an
    assistant row with no tool calls). Hermes stores a turn's prompt before
    any tool runs, and keeps a prompt queued at a busy chat in the running
    turn's rows, so there can be more than one. None when it can't be read."""
    path = Path(home) / "state.db"
    if not session_id or not path.exists():
        return None
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        active = " AND active = 1" if "active" in columns else ""
        kind = "display_kind" if "display_kind" in columns else "NULL"
        where = f"session_id = ? AND role = 'user'{active}"
        args: list[str | int] = [str(session_id)]
        limit = 1  # no telling where the turn began: its newest prompt
        if "tool_calls" in columns:
            # However many tool calls the turn has made since.
            ended = db.execute(
                "SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'assistant'"
                f"{active} AND (tool_calls IS NULL OR tool_calls IN ('', '[]', 'null'))",
                (str(session_id),),
            ).fetchone()
            where, limit = where + " AND id > ?", 500
            args.append(ended[0] if ended and ended[0] is not None else 0)
        rows = db.execute(
            f"SELECT content, {kind} FROM messages WHERE {where} ORDER BY id DESC LIMIT {limit}",
            args,
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    # What Hermes writes itself is nobody's message.
    return [
        (content, shown)
        for content, shown in ((text if isinstance(text, str) else "", kind) for text, kind in rows)
        if shown == "steer" or not hermes_own(content)
    ]


def hermes_own(content: str) -> bool:
    """Whether a saved user row is one Hermes wrote itself (_HERMES_ROWS),
    or its context engine's summary (LCM_SUMMARY_HEADER). Hermes saves
    those with no display kind, so a steer is never one."""
    head = content.lstrip()
    return head.startswith(_HERMES_ROWS) or LCM_SUMMARY_HEADER.match(head) is not None


def _users_own(prompt: tuple[str, Any]) -> bool:
    content, shown = prompt
    return shown == "steer" or (shown is None and not content.startswith(_WAKE_STARTS))


def user_wrote(home: Path, session_id: Any) -> bool:
    """Whether the user wrote a message of the Bot Chat's turn under way.
    Unreadable: yes, so their own answer is never refused."""
    prompts = _turn_prompts(home, session_id)
    return prompts is None or not prompts or any(_users_own(prompt) for prompt in prompts)


def self_started(home: Path, session_id: Any, store: work_store.Store | None = None) -> bool:
    """Whether the Bot Chat's turn under way was started by the plugin (a
    work update: hidden, or stored without its mark), not by the user. A
    message of the user's own in the turn, typed first or sent into it,
    makes it theirs, and an update that carries another bot's ask is that
    bot's to have answered (``store`` knows which the plugin sent).
    Unreadable: the user's, so their own instruction is never refused."""
    prompts = _turn_prompts(home, session_id)
    if not prompts or any(_users_own(prompt) for prompt in prompts):
        return False
    return not any(_carries_ask(store, content) for content, _ in prompts)
