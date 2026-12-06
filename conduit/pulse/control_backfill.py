"""Manage backfill requests and their persisted progress."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import (
    pulse,
    pulse_hermes,
    pulse_memory,
)
from . import pulse_control as _runtime


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def days_value(value: Any) -> int | None:
    """A backfill's days, 1 to 365, or None."""
    return (
        value
        if isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= _runtime.MAX_DAYS
        else None
    )


def stored_days(pulse_store: Any) -> int:
    return (
        days_value(pulse_store.get("memory_backfill_days"))
        or pulse.store.DEFAULTS["memory_backfill_days"]
    )


def daily_tokens(pulse_store: Any) -> int:
    cap = pulse_store.get("memory_daily_tokens")
    return int(cap) if _number(cap) and cap > 0 else pulse.store.DEFAULTS["memory_daily_tokens"]


def _backfills(pulse_store: Any) -> tuple[Any, dict | None, dict | None]:
    """The stored value, the backfill if it has a window, and that one if it's reading."""
    stored = pulse_store.get("memory_backfill")
    backfill = stored if pulse_memory.has_window(stored) else None
    return stored, backfill, backfill if backfill and backfill.get("active") else None


def backfill_state(pulse_store: Any) -> dict[str, Any]:
    """{"state": none|reading|paused|done|cancelled, "from", "to", "days",
    "narrow", "unreadable"}; "narrow" when a finished one didn't read a
    profile memory reads now: it read this profile only, or left that one
    out."""
    _, backfill, _ = _backfills(pulse_store)
    if backfill is None:
        return {"state": "none"}
    state = (
        "cancelled"
        if backfill.get("cancelled")
        else "done"
        if backfill.get("done")
        else "reading"
        if backfill.get("active")
        else "paused"
    )
    stalled = pulse_store.get("memory_backfill_unreadable")
    return {
        "state": state,
        "from": backfill["from"],
        "to": backfill["to"],
        "days": days_value(backfill.get("days")),
        "narrow": bool(backfill.get("done"))
        and not pulse_memory.covers_scope(pulse_store, backfill),
        "unreadable": [str(name) for name in stalled]
        if state == "reading" and isinstance(stalled, list)
        else [],
    }


def backfill_stop(pulse_store: Any) -> None:
    _, _, active = _backfills(pulse_store)
    if not active:
        raise _runtime.Refused("not_running")
    if not pulse_store.swap("memory_backfill", active, {**active, "active": False}):
        raise _runtime.Refused("changed")


def backfill_cancel(pulse_store: Any) -> None:
    """Drops an unfinished backfill. What it read stays; memory counts as
    read back only to where it began."""
    _, backfill, _ = _backfills(pulse_store)
    if not backfill or backfill.get("done"):
        raise _runtime.Refused("nothing_to_cancel")
    if not pulse_store.swap(
        "memory_backfill",
        backfill,
        {
            "from": backfill["to"],
            "to": backfill["to"],
            "active": False,
            "done": True,
            "cancelled": True,
            "scope": pulse_memory.scope(pulse_store, backfill),
            "left_out": pulse_memory.leaves_out(pulse_store, backfill),
        },
    ):
        raise _runtime.Refused("changed")
    pulse_store.clear_backfill_marks()
    pulse_store.set("memory_backfill_unreadable", [])


def _window(
    pulse_store: Any, home: Path, days: int, now: float, *, starting: bool
) -> tuple[tuple[float, float], Any]:
    """The window ``days`` reads and the home chat, or Refused."""
    _, backfill, active = _backfills(pulse_store)
    if active:
        raise _runtime.Refused("reading", **{"from": active["from"]})
    if not starting and backfill and not backfill.get("done"):
        raise _runtime.Refused("paused", **{"from": backfill["from"]})
    if starting and not pulse_store.get("memory"):
        raise _runtime.Refused("memory_off")
    since = pulse_store.get("memory_since")
    if starting and not _number(since):
        # Memory hasn't run yet: set where live reading starts first (unless its first run
        # just did), so the window ends exactly there.
        pulse_store.swap("memory_since", since, now)
    window = pulse_memory.backfill_window(pulse_store, days, now)
    if window is None:
        raise _runtime.Refused("already_read", days=days)
    chat, problem = pulse.home_chat(pulse_store, Path(home), looks_elsewhere=True)
    if chat is None:
        raise _runtime.Refused("no_home_chat", problem=problem)
    return window, chat


def backfill_estimate(
    pulse_store: Any, home: Path, days: int | None = None, now: float | None = None
) -> dict[str, Any]:
    """What reading back ``days`` (else the last asked) would cost:
    {"days", "from", "to", "chats", "chars", "chunks", "tokens",
    "daily_tokens", "days_needed", "unreadable"}. Remembers the days, so a
    start without them reads what was shown."""
    now = time.time() if now is None else now
    days = days_value(days) or stored_days(pulse_store)
    window, chat = _window(pulse_store, home, days, now, starting=False)
    try:
        cost = pulse_memory.estimate(
            pulse.memory_sources(pulse_store, Path(home), chat.chat_id), window
        )
    except pulse_hermes.HermesUnreadable as error:
        raise _runtime.Refused("unreadable", error=type(error).__name__) from error
    pulse_store.set("memory_backfill_days", days)
    cap = daily_tokens(pulse_store)
    return {
        "days": days,
        "from": window[0],
        "to": window[1],
        "chats": cost["chats"],
        "chars": cost["chars"],
        "chunks": cost["chunks"],
        "tokens": cost["tokens"],
        "daily_tokens": cap,
        "days_needed": -(-cost["tokens"] // cap),
        "unreadable": list(cost["unreadable"]),
    }


def backfill_start(
    pulse_store: Any, home: Path, days: int | None = None, now: float | None = None
) -> dict[str, Any]:
    """Starts (or carries on) reading back ``days`` (else the last asked):
    {"from", "to", "days", "resumed"}."""
    now = time.time() if now is None else now
    asked = days_value(days)
    days = asked or stored_days(pulse_store)
    stored, backfill, _ = _backfills(pulse_store)
    window, _ = _window(pulse_store, home, days, now, starting=True)
    resuming = (
        isinstance(backfill, dict)
        and not backfill.get("done")
        and (backfill.get("from"), backfill.get("to")) == window
    )
    if resuming:
        days = days_value(backfill.get("days")) or days
    if not pulse_store.swap(
        "memory_backfill",
        stored,
        {
            "from": window[0],
            "to": window[1],
            "days": days,
            "active": True,
            "done": False,
            "started_at": now,
            "scope": pulse_memory.scope(pulse_store, backfill if resuming else None),
            "left_out": pulse_memory.leaves_out(pulse_store, backfill if resuming else None),
        },
    ):
        raise _runtime.Refused("changed")
    if not resuming:  # older windows' marks count as none; drop them
        pulse_store.clear_backfill_marks(keep_window=window[0])
    if asked:  # a later estimate or start without days reads the same
        pulse_store.set("memory_backfill_days", asked)
    pulse_store.set("memory_requested", True)
    return {"from": window[0], "to": window[1], "days": days, "resumed": resuming}
