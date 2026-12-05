"""Screen state and workstream display across session compaction."""

import logging
import sqlite3
import sys
from pathlib import Path

from ... import screen_lock  # ty: ignore[import-not-found]
from . import work_store

logger = logging.getLogger("hermes.plugins.conduit_push")

_LINEAGE_HOPS = 8


def _screen_ask(progress: dict | None, began: float | None) -> str:
    """What a workstream needs the user to do on the screen, when it said so
    in the turn that began at ``began`` (a mark a turn's start couldn't clear
    is never a later turn's), else ''."""
    progress = progress or {}
    asked = progress.get("screen")
    if not isinstance(asked, str) or not asked or began is None:
        return ""
    return asked if float(progress.get("screen_at") or 0) >= began else ""


def screen_possible() -> bool:
    """Whether this bot has a Bot Screen to send the user to: Hermes runs one
    on Linux only, and a Linux host whose real desktop ``computer_use`` acts
    on has none (Conduit shows no screen there)."""
    if not sys.platform.startswith("linux"):
        return False
    return screen_lock.scope() == screen_lock.BOT


def _screen_snapshot(home: Path) -> dict:
    try:
        return screen_lock.snapshot(home)
    except Exception:
        logger.debug("conduit_push: couldn't read the screen hold", exc_info=True)
        return {"controlling": None, "last": None, "waiting": []}


def _row_screen(work: work_store.Work, screen: dict, profile: str = "") -> tuple[str, float]:
    if not work.session_id:
        return "", 0.0
    controlling = screen.get("controlling") or {}
    last = screen.get("last") or {}
    # By its session, or by its ref when a compaction moved the session the
    # hold or the last use was taken under.
    used = (
        float(last.get("at") or 0)
        if last.get("session_id") == work.session_id or _same_waiter(last, work, profile)
        else 0.0
    )
    if controlling.get("session_id") == work.session_id or _same_waiter(controlling, work, profile):
        return "controlling", used
    if (
        not work.closed_at
        and work.status not in ("stopped", "failed", "interrupted")
        and any(
            (item or {}).get("session_id") == work.session_id
            or _same_waiter(item or {}, work, profile)
            for item in screen.get("waiting") or []
        )
    ):
        return "waiting", used
    return "", used


def _row_screen_ask(work: work_store.Work) -> str:
    """What the workstream waits on the user to do on the screen: asked in
    its last turn (a turn's start clears it), while it's open and at rest."""
    if work.kind != "workstream" or work.closed_at or work.status not in ("done", "ready"):
        return ""
    return _screen_ask(work.progress, work.turn_at or None)


def _compacted_into(home: Path, old: str, session_id: str) -> bool:
    """Whether ``session_id`` continues ``old`` through compactions, read
    from the bot's own state.db (False when that can't be read)."""
    path = home / "state.db"
    if not old or not path.exists():
        return False
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return False
    try:
        current = session_id
        for _ in range(_LINEAGE_HOPS):
            row = db.execute(
                "SELECT parent_session_id FROM sessions WHERE id = ?", (current,)
            ).fetchone()
            parent = row[0] if row else None
            if not parent:
                return False
            ended = db.execute("SELECT end_reason FROM sessions WHERE id = ?", (parent,)).fetchone()
            if not ended or ended[0] != "compression":
                return False
            if parent == old:
                return True
            current = parent
        return False
    except sqlite3.Error:
        return False
    finally:
        db.close()


def _same_waiter(item: dict, work: work_store.Work, profile: str) -> bool:
    """A screen entry (waiting, holder or last use) names this workstream by
    its ref, in its own bot (a host's file is every bot's)."""
    return (
        bool(item.get("ref"))
        and item.get("ref") == work.ref
        and item.get("kind") == "workstream"
        and item.get("profile") == profile
    )
