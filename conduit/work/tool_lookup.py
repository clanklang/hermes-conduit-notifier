"""Resolve workstreams across session compaction."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_store
from .screen_views import _LINEAGE_HOPS


def _workstream(
    runtime: ModuleType, session_id: Any, home: Path | None = None
) -> tuple[Path | None, work_store.Work | None]:
    """The workstream a hook's session is, by its stored id, or through the
    compactions it continues (``compression.in_place: false`` gives a
    compacted session a new id; the row then follows it)."""
    home, work, _ = runtime._lookup(session_id, home)
    return home, work


def _lookup(
    runtime: ModuleType, session_id: Any, home: Path | None = None
) -> tuple[Path | None, work_store.Work | None, bool]:
    """``_workstream``, and whether the bot's registry exists but couldn't
    be read (the session may then be a workstream)."""
    home = home or runtime._home()
    if (
        home is None
        or not isinstance(session_id, str)
        or not session_id
        or not work_store.exists(home)
    ):
        return home, None, False
    try:
        store = work_store.Store(home)
        key = (str(store.path), session_id)
        stamp = runtime.stamps.sqlite_store(store.path)
        if stamp is not None:
            with runtime._not_work_lock:
                if runtime._not_work.get(key) == stamp:
                    runtime._not_work.move_to_end(key)
                    return home, None, False
        work, at_work = store.session_lookup(session_id)
        if work is not None or session_id in runtime._not_compacted or not at_work:
            if work is None and stamp is not None:
                # Nothing the store holds can make it one until the store changes.
                with runtime._not_work_lock:
                    runtime._not_work[key] = stamp
                    runtime._not_work.move_to_end(key)
                    while len(runtime._not_work) > runtime.NOT_WORK_KEPT:
                        runtime._not_work.popitem(last=False)
            return home, work, False
        found = runtime._compacted_from(home, session_id, store)
        if found is False:
            with runtime._not_work_lock:
                runtime._not_compacted.add(session_id)
            return home, None, False
        if found is None:
            return home, None, False
        store.update(found.ref, session_id=session_id)
        return home, store.get(found.ref), False
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read the work registry", exc_info=True)
        return home, None, True


def _maybe_workstream(runtime: ModuleType, session_id: Any, home: Path | None) -> bool:
    """A turn's hook couldn't read the registry: the session may be a hidden
    workstream, whose turn must stay quiet, unless it's the Bot Chat (whose
    reply is the one push)."""
    now = time.monotonic()
    if now - runtime._unreadable_warned > 300:
        runtime._unreadable_warned = now  # ty: ignore[missing-attribute]
        runtime.logger.warning(
            "conduit_push: the work registry couldn't be read at a turn's hook; keeping this bot's "
            "turns quiet, except its Bot Chat's, until it can"
        )
    return runtime._titled_bot_chat(session_id, home) is not True


def _compacted_from(home: Path, session_id: str, store: work_store.Store) -> Any:
    """The workstream ``session_id`` continues through compactions, read
    from the bot's own state.db; False when none, None when that can't be
    settled yet (not stored, or unreadable)."""
    import sqlite3

    path = home / "state.db"
    if not path.exists():
        return None
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        current = session_id
        for _ in range(_LINEAGE_HOPS):
            row = db.execute(
                "SELECT parent_session_id FROM sessions WHERE id = ?", (current,)
            ).fetchone()
            if row is None:
                return None if current == session_id else False
            parent = row[0]
            if not parent:
                return False
            ended = db.execute("SELECT end_reason FROM sessions WHERE id = ?", (parent,)).fetchone()
            reason = ended[0] if ended else None
            if not reason:
                return None  # still open: a compaction may be being written, or a subagent runs under it
            if reason != "compression":
                return False  # a branch, or an ended chat this one only came after
            work = store.by_session(parent)
            if work is not None:
                return work
            current = parent
        return False
    except sqlite3.Error:
        return None
    finally:
        db.close()


def is_workstream(runtime: ModuleType, session_id: Any) -> bool:
    return runtime._workstream(session_id)[1] is not None
