"""Disbanding a group room ends its agents' hidden chats on its home (designs/cross-owner-agents).

Each agent in a room Hermes hosts keeps a hidden session for it (source
bot_room, titled "Group: <room id>"), and Hermes keeps those after the room is
disbanded, though Conduit says disbanding ends them. Once Hermes' disband_room
returns, the plugin deletes the sessions of the home's own agents for that
room, in every room, the way Hermes' own delete does: with their compressed
history and their helpers' chats, but not a turn's that's still finishing. One
of those, or one Hermes' delete fails on, is tried again shortly, then a minute
after the plugin next loads, which also ends what rooms disbanded before this
version left behind. A room whose roster can't be read is looked for in every
agent's home on this host. Agents on other people's Hermes keep theirs (Eric,
2026-10-26); forget_room is how their owner deletes one later, from
`hermes conduit-push rooms forget` or Conduit. A room with people linked in
(room_invites.py) ends for them first: their Hermes are told, and undo their
agents' joins. A host that sets cleanup_disbanded_rooms to off keeps every
room's hidden chats, and one that sets conduit_rooms_only keeps those of
rooms Conduit didn't make (room_settings.py, notifier #443); the people linked
into a room are told it ended either way.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ... import hermes_store, on_duty  # ty: ignore[import-not-found]
from . import room_rules, room_settings
from .cleanup_store import _PROFILE as _PROFILE
from .cleanup_store import (
    _ROOM_ID,
    STATE_DB,
    _can_delete,
    _delete,
    _delete_rooms,
    _disbanded,
    _every_profile,
    _going_here,
    _homes,
    _local_profiles,
    _room_sessions,
    _select,
)
from .cleanup_store import CleanupError as CleanupError
from .cleanup_store import check_room_id as check_room_id

logger = logging.getLogger(__name__)

ROOMS = "gateway.hosted_rooms"

FUNCTION = "disband_room"

_GUARD_FLAG = "__conduit_room_guard__"

# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_room_cleanup_guards"

# Set on Hermes' module: one sweep for every copy of the plugin a process
# loads (the dashboard's and the plugin's own), until one unloads.
_SWEPT_FLAG = "__conduit_room_sweep__"

RETRY_AFTER_S = 30.0

SWEEP_AFTER_S = 60.0

# As Conduit's other routes word a store that can't be read (artifacts).
STORE_BUSY = "Hermes' session store is busy; try again shortly."

_lock = threading.Lock()

# Hermes' room module this load guards, Hermes' own function and this load's guard.
_guarded: tuple[Any, Callable[..., Any], Callable[..., Any]] | None = None

_stop = threading.Event()

_sweeper: threading.Thread | None = None

_logged: set[str] = set()


def forget_room(room_id: Any, home: Path) -> dict[str, Any]:
    """Deletes this profile's hidden chats for a room, the way a disband
    deletes the home's: a member host's copy of a room hosted elsewhere, or
    what a disband left here. If the room is still going elsewhere, the
    agent starts over in a fresh session on its next turn there. A room
    still going here is the home's to disband."""
    room_id = check_room_id(room_id)
    if not _can_delete():
        raise CleanupError(
            "This Hermes can't delete a chat with its earlier history; update Hermes.", 501
        )
    home = Path(home)
    if _going_here(room_id, home):
        raise CleanupError(
            f"Room {room_id} is hosted here and still going: disband it to end its chats.", 409
        )
    try:
        deleted, kept, failed = _delete(home, _room_sessions(home / STATE_DB, {room_id}))
    except Exception as error:
        logger.warning(
            "conduit_push: couldn't delete room %s's hidden chats in %s",
            room_id,
            home,
            exc_info=True,
        )
        raise CleanupError(STORE_BUSY, 503) from error
    if failed:
        raise CleanupError(
            f"Hermes couldn't delete {failed} hidden chat{'' if failed == 1 else 's'} for room "
            f"{room_id}; try again shortly.",
            503,
        )
    return {"room_id": room_id, "deleted": deleted, "kept": kept}


def sweep(home: Path | None = None) -> int:
    """Deletes what's left of the hidden chats of this host's agents in the
    rooms disbanded here (a turn that was still finishing, a room disbanded
    before this version), the newest rooms of each store first, unless the
    host's room settings keep them. Returns how many it deleted."""
    home = Path(home) if home is not None else _hermes_home()
    if home is None:
        return 0
    if room_settings.cleanup_disbanded(home) == room_settings.OFF:
        logger.info(
            "conduit_push: cleanup_disbanded_rooms is off, so the hidden chats of disbanded group rooms "
            "stay on this host"
        )
        return 0
    plan: dict[Path, set[str]] = {}
    for store in room_rules.room_stores(home):
        try:
            rooms = _disbanded(store)
        except Exception:
            logger.warning(
                "conduit_push: couldn't read the disbanded rooms in %s; the plugin tries again when it "
                "next loads",
                store,
                exc_info=True,
            )
            continue
        rooms = [
            (room_id, profiles)
            for room_id, profiles in rooms
            if room_settings.applies(room_id, home)
        ]
        homes = _homes({profile for _, profiles in rooms for profile in profiles}, store)
        for room_id, profiles in rooms:
            for profile in profiles:
                for member_home in homes.get(profile, ()):
                    plan.setdefault(member_home, set()).add(room_id)
    deleted, kept, failed = _delete_rooms(plan, "rooms disbanded on this host")
    if deleted:
        logger.info(
            "conduit_push: deleted %d hidden chats of group rooms disbanded on this host", deleted
        )
    if kept:
        logger.info(
            "conduit_push: %d hidden chats of group rooms disbanded on this host are still finishing a "
            "turn; the plugin deletes them when it next loads",
            kept,
        )
    if failed:
        logger.warning(
            "conduit_push: couldn't delete every hidden chat of the group rooms disbanded on this host; "
            "the plugin tries again when it next loads"
        )
    return deleted


def cleans(room_id: Any, home: Any) -> bool:
    """Whether disbanding this room deletes its hidden chats on this host,
    as the host's room settings have it."""
    return room_settings.cleanup_disbanded(home) == room_settings.DELETE and room_settings.applies(
        room_id, home
    )


def _guard(original: Callable[..., Any]) -> Callable[..., Any]:
    def disband_room(store: Any, *args: Any, **kwargs: Any) -> Any:
        room_id = kwargs.get("room_id")
        # Hermes names the room database by its path, or (its 2026-11-18
        # canary on) by a store handle and a placement.
        try:
            db_path = hermes_store.room_db_path(store, kwargs.get("placement"))
        except Exception:
            logger.warning(
                "conduit_push: couldn't tell which room database disbands room %s; its hidden chats "
                "stay until the plugin next loads",
                room_id,
                exc_info=True,
            )
            return original(store, *args, **kwargs)
        # Read first: Hermes can prune the room's row in the disband's own
        # transaction. A room whose chats stay has nothing to read.
        try:
            wanted = cleans(room_id, db_path.parent)
        except Exception:
            logger.warning(
                "conduit_push: couldn't read the room settings; deleting room %s's hidden chats as by "
                "default",
                room_id,
                exc_info=True,
            )
            wanted = True
        profiles = _before(db_path, room_id) if wanted else ()
        result = original(store, *args, **kwargs)
        if profiles is None:
            logger.warning(
                "conduit_push: couldn't read room %s's members before it was disbanded; looking for its "
                "hidden chats in every agent's home on this host",
                room_id,
            )
        try:
            _in_background(
                functools.partial(_after, room_id, profiles, db_path), "conduit-room-cleanup"
            )
        except Exception:
            logger.warning(
                "conduit_push: couldn't start deleting the hidden chats of room %s; the plugin "
                "deletes them when it next loads",
                room_id,
                exc_info=True,
            )
        return result

    functools.update_wrapper(disband_room, original)
    setattr(disband_room, _GUARD_FLAG, True)
    return disband_room


def _before(db_path: Any, room_id: Any) -> tuple[str, ...] | None:
    """The room's agents on this host; None when its roster can't be read."""
    if not isinstance(room_id, str) or not _ROOM_ID.fullmatch(room_id):
        return ()
    try:
        rows = _select(
            Path(db_path), "SELECT members_json FROM hosted_rooms WHERE room_id = ?", (room_id,)
        )
        return _local_profiles(rows[0][0]) if rows else ()
    except Exception:
        logger.debug(
            "conduit_push: couldn't read room %s's members before it was disbanded",
            room_id,
            exc_info=True,
        )
        return None


def _after(room_id: Any, profiles: tuple[str, ...] | None, store: Path) -> None:
    """What follows a disband: the people linked into a room over Links
    are told it ended, then this host's agents' hidden chats go."""
    if isinstance(room_id, str) and _ROOM_ID.fullmatch(room_id):
        _end_linked(room_id, store)
    if profiles is None or profiles:
        _end(room_id, profiles, store)


def _end_linked(room_id: str, store: Path) -> None:
    """A room over Links that started on this installation ends for the
    people linked into it, whose Hermes undo their agents' joins
    (room_invites, N5b); never raises."""
    try:
        from . import room_identity, room_invites

        room_invites.disbanded(room_identity.root_home(store.parent), room_id)
    except Exception:
        logger.warning(
            "conduit_push: couldn't tell the people linked into room %s that it was disbanded",
            room_id,
            exc_info=True,
        )


def _end(room_id: str, profiles: tuple[str, ...] | None, store: Path) -> None:
    """The cleanup after one disband, in every agent's home when the room's
    roster couldn't be read (None); never raises."""
    try:
        if profiles is None:
            profiles = _every_profile(store)
        plan = {
            home: {room_id} for homes in _homes(set(profiles), store).values() for home in homes
        }
        what = f"room {room_id}"
        _, kept, failed = _delete_rooms(plan, what)
        if (kept or failed) and not _stop.wait(RETRY_AFTER_S):
            _, kept, failed = _delete_rooms(plan, what)
        if kept:
            logger.info(
                "conduit_push: %d of room %s's hidden chats on this host are still finishing a turn; the "
                "plugin deletes them when it next loads",
                kept,
                room_id,
            )
        if failed:
            logger.warning(
                "conduit_push: couldn't delete every hidden chat of room %s on this host; the plugin "
                "tries again when it next loads",
                room_id,
            )
    except Exception:
        logger.warning(
            "conduit_push: couldn't delete the hidden chats of room %s after it was disbanded; the plugin "
            "tries again when it next loads",
            room_id,
            exc_info=True,
        )


def _hermes_home() -> Path | None:
    try:
        from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

        return Path(get_hermes_home())
    except Exception:
        return None


def _start(work: Callable[[], None], name: str) -> None:
    threading.Thread(target=work, name=name, daemon=True).start()


# Hermes' disband call returns before its room's chats are deleted.
_in_background = _start


def _sweep_later(stop: threading.Event) -> None:
    # Off the plugin's load, so Hermes starts as fast as before.
    if stop.wait(SWEEP_AFTER_S):
        return
    try:
        sweep()
    except Exception:
        logger.warning(
            "conduit_push: couldn't delete the hidden chats of group rooms disbanded on this host",
            exc_info=True,
        )


def _missing(what: str) -> None:
    if what not in _logged:
        _logged.add(what)
        logger.info(
            "conduit_push: %s, so disbanding a group room leaves its agents' hidden chats on this host",
            what,
        )


def install() -> bool:
    """Guards Hermes' disband_room, once per process, and sweeps a minute
    after the first load since the plugin last unloaded (a load whose sweep
    can't start leaves it to the next). Imports it, since the plugin can
    load before the gateway or the dashboard starts its rooms; both room
    services look it up on the module when they disband. False when this
    Hermes has no rooms, or can't delete a chat whole."""
    global _guarded, _stop, _sweeper
    with _lock:
        if _guarded is not None:
            return True
        try:
            rooms = importlib.import_module(ROOMS)
        except Exception:
            logger.debug("conduit_push: no Hermes group rooms to clean up after", exc_info=True)
            return False
        own = getattr(rooms, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            _missing(f"Hermes' group rooms have no {FUNCTION}")
            return False
        if not _can_delete():
            _missing("this Hermes can't delete a session with its compression chain")
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, rooms, FUNCTION, guard)
        _guarded = (rooms, own, guard)
        _stop = threading.Event()
        _sweeper = None
        if not getattr(rooms, _SWEPT_FLAG, False):
            try:
                sweeper = threading.Thread(
                    target=_sweep_later, args=(_stop,), name="conduit-room-sweep", daemon=True
                )
                sweeper.start()
            except Exception:
                logger.warning(
                    "conduit_push: couldn't start deleting the hidden chats of group rooms disbanded on "
                    "this host; the plugin tries again when it next loads",
                    exc_info=True,
                )
            else:
                # Marked only once it runs, so the plugin's other copy (they
                # meet on Hermes' module) sweeps if this one couldn't. Both
                # sweeping is harmless: a chat is deleted once.
                setattr(rooms, _SWEPT_FLAG, True)
                _sweeper = sweeper
        return True


def uninstall() -> None:
    """Takes this load's guard off duty and stops a retry or a sweep that
    hasn't run (the plugin unloads), so the next load sweeps. Another load's
    guard takes over, else Hermes' own function goes back (on_duty)."""
    global _guarded
    with _lock:
        guarded, _guarded = _guarded, None
        _stop.set()
        if guarded is not None:
            rooms, own, guard = guarded
            on_duty.hand_back(ON_DUTY, rooms, FUNCTION, own, guard)
            setattr(rooms, _SWEPT_FLAG, False)
