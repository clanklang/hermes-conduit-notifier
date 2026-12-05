"""Reading the calls store's file into a well-formed state, and checking its inputs."""

from __future__ import annotations

import importlib
import json
import secrets
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

from .store_inputs import (
    _as_dict,
    _as_list,
    _clip,
    _place_ids,
    _reason,
    _rules,
    _session_ids,
    _title,
)
from .store_limits import (
    _WATCH_ID,
    ALERT_KINDS,
    BOOL_SETTINGS,
    CALL_KINDS,
    CALL_OUTCOMES,
    DAY_S,
    DEFAULT_SETTINGS,
    DELIVERY_STATES,
    DELIVERY_TTL_S,
    HOUR_S,
    INT_BOUNDS,
    MAX_DELIVERED,
    MAX_HISTORY,
    MAX_OUTCOMES,
    MAX_RECENT_ENDS,
    MAX_RINGS,
    MAX_SEEDED,
    MAX_TOLD,
    ORIGINS,
    OUTCOME_TTL_S,
    OUTCOMES,
    RECENT_END_TTL_S,
    RING_KINDS,
    RING_STATES,
    RING_TTL_S,
    VERSION,
    WATCH_TTL_S,
)
from .waiting_entries import _capped_waiting, _waiting_entry

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    msvcrt: Any = importlib.import_module("msvcrt")
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":")) + "\n"


def _new_watch(
    ids: list[str],
    now: float,
    *,
    title: str = "",
    origin: str = "conduit",
    reason: str = "",
    asked: bool = False,
    hold_until: float = 0.0,
) -> dict[str, Any]:
    return {
        "id": secrets.token_hex(12),
        "session_ids": ids,
        "title": title,
        "created_at": now,
        "expires_at": now + WATCH_TTL_S,
        "hold_until": hold_until,
        "pending": None,
        "origin": origin,
        "reason": reason,
        "asked": asked,
    }


def _allowed(settings: dict[str, Any], watch: dict[str, Any]) -> bool:
    """Whether the user's settings still allow this kind of call."""
    if not settings["enabled"]:
        return False
    if watch["origin"] == "alert":
        return settings["alerts"]
    if watch["origin"] == "tool":
        return settings["when_asked"] if watch["asked"] else settings["decides"]
    return True


def _decide(
    state: dict[str, Any],
    watch: dict[str, Any],
    outcome: str,
    now: float,
    place_blocked: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Whether a consumed watch calls, within the user's settings and limits.
    A call counts against them once decided, even if its delivery later fails
    (the usual push goes out then): erring towards fewer calls, never more."""
    settings = state["settings"]
    result: dict[str, Any] = {"watch": watch, "outcome": outcome}
    if not _allowed(settings, watch):
        return {**result, "status": "off"}
    if state["presence_until"] > now or (watch["origin"] != "conduit" and _in_call(state, now)):
        # The user is talking to Hermes right now: no ringing over it.
        return {**result, "status": "busy"}
    if place_blocked is not None and (settings["avoid_places"] or settings["avoid_unknown_place"]):
        try:
            blocked = place_blocked(settings)
        except Exception:
            blocked = False
        if blocked:
            # Not counted against the limits: nothing rang.
            return {**result, "status": "limited", "reason": "place"}
    history = state["history"]
    if history and now - max(history) < settings["min_gap_s"]:
        return {**result, "status": "limited", "reason": "gap"}
    if sum(1 for at in history if now - at < HOUR_S) >= settings["per_hour"]:
        return {**result, "status": "limited", "reason": "hour"}
    if sum(1 for at in history if now - at < DAY_S) >= settings["per_day"]:
        return {**result, "status": "limited", "reason": "day"}
    history.append(now)
    return {**result, "status": "call"}


def _in_call(state: dict[str, Any], now: float) -> bool:
    """Conduit holds a watch through the call it was asked for in (an app
    without presence too). Not for a held watch's own call: its siblings in
    that call run out moments apart once the phone has gone away. A call
    with no held watch (one a ringing call opened) is covered by presence
    alone."""
    return any(
        watch["origin"] == "conduit" and watch["hold_until"] > now for watch in state["watches"]
    )


def _normalized(raw: Any, now: float) -> dict[str, Any]:
    """A well-formed state from whatever is on disk, with expired entries
    dropped. Anything malformed reads as its default."""
    raw = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULT_SETTINGS)
    stored = _as_dict(raw.get("settings"))
    for key in BOOL_SETTINGS:
        if isinstance(stored.get(key), bool):
            settings[key] = stored[key]
    for key, (low, high) in INT_BOUNDS.items():
        value = stored.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            settings[key] = value
    settings["rules"] = _rules(stored.get("rules")) or ""
    settings["avoid_places"] = _place_ids(stored.get("avoid_places")) or []
    watches = []
    for watch in _as_list(raw.get("watches")):
        try:
            if watch["expires_at"] > now and _WATCH_ID.match(str(watch["id"])):
                origin = watch.get("origin") if watch.get("origin") in ORIGINS else "conduit"
                pending = watch.get("pending")
                kinds = ALERT_KINDS if origin == "alert" else OUTCOMES
                if not (
                    isinstance(pending, dict)
                    and pending.get("outcome") in kinds
                    and isinstance(pending.get("session_id"), str)
                ):
                    pending = None
                if origin == "alert" and pending is None:
                    continue
                hold_until = watch.get("hold_until", 0.0)
                watches.append(
                    {
                        "id": str(watch["id"]),
                        "session_ids": _session_ids(watch["session_ids"]),
                        "title": _title(watch.get("title")),
                        "created_at": float(watch["created_at"]),
                        "expires_at": float(watch["expires_at"]),
                        "hold_until": float(hold_until)
                        if isinstance(hold_until, (int, float)) and not isinstance(hold_until, bool)
                        else 0.0,
                        "pending": {
                            "outcome": pending["outcome"],
                            "session_id": pending["session_id"],
                        }
                        if pending
                        else None,
                        "origin": origin,
                        "reason": _reason(watch.get("reason")),
                        "asked": watch.get("asked") is True,
                    }
                )
        except (KeyError, TypeError, ValueError):
            continue
    stored_history = _as_list(raw.get("history"))
    history = sorted(
        float(at)
        for at in stored_history
        if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < DAY_S
    )
    history = history[-MAX_HISTORY:]
    ends = []
    for end in _as_list(raw.get("ends")):
        if (
            isinstance(end, dict)
            and isinstance(end.get("session_id"), str)
            and end.get("outcome") in OUTCOMES
            and isinstance(end.get("at"), (int, float))
            and now - end["at"] < RECENT_END_TTL_S
        ):
            ends.append(
                {"session_id": end["session_id"], "outcome": end["outcome"], "at": float(end["at"])}
            )
    seeded = []
    for entry in _as_list(raw.get("seeded")):
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and _WATCH_ID.match(entry["id"])
            and isinstance(entry.get("status"), str)
            and isinstance(entry.get("at"), (int, float))
            and not isinstance(entry.get("at"), bool)
            and now - entry["at"] < DAY_S
        ):
            seeded.append({"id": entry["id"], "status": entry["status"], "at": float(entry["at"])})
    outcomes = []
    for entry in _as_list(raw.get("outcomes")):
        try:
            at = entry["at"]
            if (
                isinstance(at, (int, float))
                and not isinstance(at, bool)
                and now - at < OUTCOME_TTL_S
                and _WATCH_ID.match(str(entry["id"]))
                and entry["outcome"] in CALL_OUTCOMES
            ):
                outcomes.append(
                    {
                        "id": str(entry["id"]),
                        "session_ids": _session_ids(entry["session_ids"]),
                        "outcome": entry["outcome"],
                        "kind": entry.get("kind") if entry.get("kind") in CALL_KINDS else None,
                        "title": _title(entry.get("title")),
                        "reason": _reason(entry.get("reason")),
                        "at": float(at),
                    }
                )
        except (KeyError, TypeError, ValueError):
            continue
    told = []
    for entry in _as_list(raw.get("told")):
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and _WATCH_ID.fullmatch(entry["id"])
            and isinstance(entry.get("at"), (int, float))
            and not isinstance(entry.get("at"), bool)
            and now - entry["at"] < OUTCOME_TTL_S
        ):
            told.append({"id": entry["id"], "at": float(entry["at"])})
    computer = raw.get("computer_at", 0.0)
    computer_at = (
        float(computer)
        if isinstance(computer, (int, float)) and not isinstance(computer, bool) and computer <= now
        else 0.0
    )
    presence = raw.get("presence_until", 0.0)
    presence_until = (
        float(presence)
        if isinstance(presence, (int, float)) and not isinstance(presence, bool) and presence > now
        else 0.0
    )
    waiting = []
    for entry in _as_list(raw.get("waiting")):
        kept = _waiting_entry(entry, now) if isinstance(entry, dict) else None
        if kept is not None:
            waiting.append(kept)
    delivered = []
    for entry in _as_list(raw.get("delivered")):
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and _WATCH_ID.match(entry["id"])
            and entry.get("state") in DELIVERY_STATES
            and isinstance(entry.get("at"), (int, float))
            and not isinstance(entry.get("at"), bool)
            and now - entry["at"] < DELIVERY_TTL_S
        ):
            delivered.append({"id": entry["id"], "state": entry["state"], "at": float(entry["at"])})
    rings = []
    for entry in _as_list(raw.get("rings")):
        kept = _ring_entry(entry, now) if isinstance(entry, dict) else None
        if kept is not None:
            rings.append(kept)
    return {
        "v": VERSION,
        "settings": settings,
        "watches": watches,
        "history": history,
        "ends": ends[-MAX_RECENT_ENDS:],
        "seeded": seeded[-MAX_SEEDED:],
        "presence_until": presence_until,
        "outcomes": outcomes[-MAX_OUTCOMES:],
        "told": told[-MAX_TOLD:],
        "waiting": _capped_waiting(waiting),
        "delivered": delivered[-MAX_DELIVERED:],
        "rings": rings[-MAX_RINGS:],
        "computer_at": computer_at,
    }


def _ring_sessions(value: Any) -> list[str]:
    """A ring's sessions; none when the call lost them (it still rings)."""
    try:
        return _session_ids(value)
    except (TypeError, ValueError):
        return []


def _ring_entry(entry: dict[str, Any], now: float) -> dict[str, Any] | None:
    at = entry.get("at")
    if (
        not isinstance(at, (int, float))
        or isinstance(at, bool)
        or not 0 <= now - at < RING_TTL_S
        or not isinstance(entry.get("id"), str)
        or not _WATCH_ID.match(entry["id"])
    ):
        return None
    session_ids = _ring_sessions(entry.get("session_ids"))
    changed = entry.get("changed")
    return {
        "id": entry["id"],
        "kind": entry.get("kind") if entry.get("kind") in RING_KINDS else None,
        "title": _title(entry.get("title")),
        "reason": _reason(entry.get("reason")),
        "session_ids": session_ids,
        "name": _clip(entry.get("name"), 64),
        "heading": _clip(entry.get("heading"), 120),
        "body": _clip(entry.get("body"), 500),
        "at": float(at),
        "state": entry.get("state") if entry.get("state") in RING_STATES else "ringing",
        "changed": float(changed)
        if isinstance(changed, (int, float)) and not isinstance(changed, bool) and changed >= at
        else float(at),
    }


@contextmanager
def _exclusive(handle: Any) -> Generator[None]:
    # The same locking as client.state_file_lock: flock where there is one,
    # a first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):  # about a minute
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield
