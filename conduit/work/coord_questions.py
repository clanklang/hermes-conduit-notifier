"""Find and cache questions still waiting on the user."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

from ... import stamps  # ty: ignore[import-not-found]
from . import work_store

# What open_questions found, by registry, with the registry's stamp: the
# asked note asks before every model call of every chat, and Needs you and
# the Work panel on each poll (notifier issue 983). Any write to the
# registry ends it. Questions asked in chats are kept OPEN_QUESTIONS_TTL_S at
# most besides, so a chat the user deleted lets go of its questions within
# seconds, as the 2 s policy read does; the Bot Chat's own, which only a
# write can change, and none waiting are kept until a write (#997's review).
OPEN_QUESTIONS_TTL_S = 2.0
OPEN_QUESTIONS_KEPT = 64
_open_kept: OrderedDict[str, tuple[tuple, float, list[dict]]] = OrderedDict()
_open_lock = threading.Lock()


def open_questions(store: work_store.Store) -> list[dict]:
    """The questions still waiting on the user, oldest first. One whose
    workstreams have all been resolved since is withdrawn first: nothing is
    left to decide, and it would wait on the user for good. So is one asked
    in a chat the user deleted since; a chat they filed keeps its questions
    (Eric, 2026-11-21)."""
    key = str(store.path)
    stamp = stamps.sqlite_store(store.path)
    now = time.monotonic()
    if stamp is not None:
        with _open_lock:
            known = _open_kept.get(key)
            if (
                known is not None
                and known[0] == stamp
                and (not any(row.get("chat") for row in known[2]) or known[1] > now)
            ):
                _open_kept.move_to_end(key)
                return [dict(row) for row in known[2]]
    found = _open_questions(store)
    if found is not None and stamp is not None:
        with _open_lock:
            # Kept with the stamp read before: a withdrawal just now changes
            # the registry, so the next call reads it again.
            # Its seconds count from the end of the read: a slow one still keeps.
            _open_kept[key] = (
                stamp,
                time.monotonic() + OPEN_QUESTIONS_TTL_S,
                [dict(row) for row in found],
            )
            _open_kept.move_to_end(key)
            while len(_open_kept) > OPEN_QUESTIONS_KEPT:
                _open_kept.popitem(last=False)
    return found or []


def forget_open_questions() -> None:
    """The plugin unloads: a reload reads the registry again."""
    with _open_lock:
        _open_kept.clear()


def _open_questions(store: work_store.Store) -> list[dict] | None:
    """open_questions, read now; None when the registry can't be read."""
    try:
        rows = store.proposals_open()
        gone = []
        for row in rows:
            if row.get("chat"):
                if _chat_gone(store.home, row["chat"]):
                    gone.append(row["id"])
                continue
            works = [store.get(ref) for ref in work_store.proposal_refs(row)]
            # Resolved since it was asked: one about work that was already
            # closed then ("Start W1 over") still has its decision to make.
            if works and all(work is None or work.closed_at > row["created_at"] for work in works):
                gone.append(row["id"])
        if gone:
            store.proposals_withdraw(gone)
    except sqlite3.Error:
        return None
    return [row for row in rows if row["id"] not in gone]


def _chat_gone(home: Path, chat: str) -> bool:
    """Whether the profile no longer has the chat a question was asked in
    (the user deleted it); False when its sessions can't be read."""
    try:
        from ..rooms import room_chats

        return not room_chats._chat_exists(home, chat)
    except Exception:
        return False
