"""Read room membership and delete hidden sessions from Hermes stores."""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ... import hermes_store  # ty: ignore[import-not-found]
from . import room_rules

logger = logging.getLogger(f"{__package__}.room_cleanup.store")

STATE_DB = "state.db"
_ROOM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

SOURCE = "bot_room"

ROOM_TITLE = "Group: "

# Hermes numbers a title that's taken " #N" (hermes_state_titles).
_TITLE = re.compile(r"Group: ([A-Za-z0-9][A-Za-z0-9._:-]{0,127})(?: #\d+)?")

_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

# What Hermes' delete raises for a session whose ledger still has a turn.
_BUSY = frozenset({"session_busy", "unknown_execution"})

# Hermes' delete, as the cleanup calls it (SessionDB.delete_sessions).
_DELETE_PARAMETERS = frozenset(
    {"sessions_dir", "exclude_active_write_guards", "skipped_ids", "include_compression_chain"}
)

# Hermes keeps at most 512 disbanded rooms in a store.
MAX_SWEEP_ROOMS = 512

MAX_ROOM_SESSIONS = 4096

ROOMS_PER_QUERY = 100

READ_TIMEOUT = 5.0


class CleanupError(RuntimeError):
    """Why a room's hidden chats weren't deleted; ``status`` is the HTTP
    status the route answers with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def check_room_id(value: Any) -> str:
    if not isinstance(value, str) or not _ROOM_ID.fullmatch(value):
        raise CleanupError("That isn't a room id.")
    return value


def _delete_rooms(plan: dict[Path, set[str]], what: str) -> tuple[int, int, int]:
    """(deleted, kept, failed) over each home's chats for its rooms; a home
    whose store fails is logged, counts as one failed, and the others still
    go."""
    deleted = kept = failed = 0
    for home, room_ids in plan.items():
        try:
            done, waiting, broken = _delete(home, _room_sessions(home / STATE_DB, room_ids))
        except Exception:
            logger.warning(
                "conduit_push: couldn't delete the hidden chats of %s in %s",
                what,
                home,
                exc_info=True,
            )
            failed += 1
            continue
        deleted += done
        kept += waiting
        failed += broken
    return deleted, kept, failed


def _delete(home: Path, session_ids: list[str]) -> tuple[int, int, int]:
    """(deleted, kept: a turn still finishing, failed) with Hermes' own
    delete, one chat at a time so one that's busy or fails keeps only
    itself."""
    if not session_ids:
        return 0, 0, 0
    shared = not hermes_store.has_storage_interface()
    # An older Hermes shares its stores through its registry; the storage
    # interface shares them itself.
    registry = importlib.import_module("hermes_state_registry") if shared else None
    db = (
        registry.acquire(home / STATE_DB) if registry is not None else hermes_store.open_store(home)
    )
    deleted = kept = failed = 0
    try:
        for session_id in session_ids:
            skipped: list[str] = []
            try:
                deleted += db.delete_sessions(
                    [session_id],
                    sessions_dir=home / "sessions",
                    exclude_active_write_guards=True,
                    skipped_ids=skipped,
                    include_compression_chain=True,
                )
            except Exception as error:
                if getattr(error, "reason", None) in _BUSY:
                    kept += 1
                else:
                    failed += 1
                    logger.warning(
                        "conduit_push: Hermes couldn't delete hidden chat %s in %s",
                        session_id,
                        home,
                        exc_info=True,
                    )
                continue
            kept += len(skipped)
    finally:
        if registry is not None:
            registry.release_or_close(db)
        else:
            db.close()
    return deleted, kept, failed


def _room_sessions(path: Path, room_ids: Iterable[str]) -> list[str]:
    """The hidden sessions in one store titled for these rooms, looked up by
    their titles a batch of rooms at a time. Opens it read-only, so a home
    without one gets none made."""
    if not path.is_file():
        return []
    rooms = sorted(
        {
            room_id
            for room_id in room_ids
            if isinstance(room_id, str) and _ROOM_ID.fullmatch(room_id)
        }
    )
    found: list[str] = []
    for start in range(0, len(rooms), ROOMS_PER_QUERY):
        batch = rooms[start : start + ROOMS_PER_QUERY]
        # The title, or the title Hermes numbered; a room id has no GLOB metacharacters.
        titles = " OR ".join("title = ? OR title GLOB ?" for _ in batch)
        params = [
            value
            for room_id in batch
            for value in (ROOM_TITLE + room_id, f"{ROOM_TITLE}{room_id} #[0-9]*")
        ]
        rows = _select(
            path,
            f"SELECT id, title FROM sessions WHERE source = ? AND ({titles}) LIMIT ?",
            (SOURCE, *params, MAX_ROOM_SESSIONS),
        )
        wanted = set(batch)
        found += [
            str(row[0])
            for row in rows
            if isinstance(row[1], str)
            and (match := _TITLE.fullmatch(row[1]))
            and match.group(1) in wanted
        ]
    return found


def _disbanded(store: Path) -> list[tuple[str, tuple[str, ...]]]:
    rows = _select(
        store,
        "SELECT room_id, members_json FROM hosted_rooms WHERE disbanded_at IS NOT NULL "
        "ORDER BY disbanded_at DESC LIMIT ?",
        (MAX_SWEEP_ROOMS,),
    )
    rooms = []
    everyone: tuple[str, ...] | None = None
    for room_id, members in rows:
        if not isinstance(room_id, str) or not _ROOM_ID.fullmatch(room_id):
            continue
        try:
            profiles = _local_profiles(members)
        except (TypeError, ValueError, RecursionError):
            # A roster that can't be read: the room's chats are looked for in every agent's home.
            if everyone is None:
                everyone = _every_profile(store)
            profiles = everyone
        if profiles:
            rooms.append((room_id, profiles))
    return rooms


def _going_here(room_id: str, home: Path) -> bool:
    for store in room_rules.room_stores(home):
        try:
            rows = _select(
                store, "SELECT disbanded_at FROM hosted_rooms WHERE room_id = ?", (room_id,)
            )
        except Exception as error:
            raise CleanupError(
                f"Couldn't tell whether room {room_id} is still going here; try again.", 503
            ) from error
        if rows and rows[0][0] is None:
            return True
    return False


def _select(path: Path, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Rows of a read-only query; none from a store that isn't there or
    has no such table (no rooms, or another Hermes' shape of them)."""
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as error:
        if any(missing in str(error).lower() for missing in ("no such table", "no such column")):
            return []
        raise
    finally:
        conn.close()


def _local_profiles(members_json: Any) -> tuple[str, ...]:
    """The profiles of a roster's agents on this host (target local, or
    none). Raises ValueError for a roster that isn't one."""
    members = json.loads(members_json)
    if not isinstance(members, list):
        raise ValueError("the room's members aren't a list")
    profiles: list[str] = []
    for member in members:
        target = member.get("target") if isinstance(member, dict) else None
        if not isinstance(member, dict) or (
            target is not None
            and not (isinstance(target, dict) and target.get("kind", "local") == "local")
        ):
            continue
        profile = member.get("profile")
        if isinstance(profile, str) and _PROFILE.fullmatch(profile) and profile not in profiles:
            profiles.append(profile)
    return tuple(profiles)


def _homes(profiles: set[str], store: Path) -> dict[str, list[Path]]:
    """Where each agent keeps its sessions: the home the store's profile
    seats it from (``hosted_rooms.profiles``), and its profile's home. Only
    homes with a session store."""
    configured = _configured_homes(store.parent) if profiles else {}
    homes: dict[str, list[Path]] = {}
    for profile in sorted(profiles):
        found = [configured[profile]] if profile in configured else []
        try:
            from hermes_cli.profiles import get_profile_dir  # ty: ignore[import-not-found]

            found.append(Path(get_profile_dir(profile)))
        except Exception:
            logger.debug("conduit_push: no home for profile %r", profile, exc_info=True)
        homes[profile] = [
            home
            for index, home in enumerate(found)
            if home not in found[:index] and (home / STATE_DB).is_file()
        ]
    return homes


def _every_profile(store: Path) -> tuple[str, ...]:
    """Every agent on this host, for a room whose roster can't be read:
    Hermes' profiles, and those ``hosted_rooms.profiles`` places."""
    names = set(_configured_homes(store.parent))
    try:
        from hermes_cli.profiles import list_profile_names  # ty: ignore[import-not-found]

        names.update(list_profile_names())
    except Exception:
        logger.debug("conduit_push: couldn't list this host's profiles", exc_info=True)
    return tuple(
        sorted(name for name in names if isinstance(name, str) and _PROFILE.fullmatch(name))
    )


def _configured_homes(home: Path) -> dict[str, Path]:
    """The ``hosted_rooms.profiles`` homes in one profile's config
    (gateway/session_hosted_members.py): absolute paths only, as Hermes
    takes them."""
    try:
        from hermes_cli.config_effective import load_user_config_effective  # ty: ignore[import-not-found]

        section = load_user_config_effective(home / "config.yaml").get("hosted_rooms")
    except Exception:
        logger.debug("conduit_push: couldn't read hosted_rooms.profiles in %s", home, exc_info=True)
        return {}
    profiles = section.get("profiles") if isinstance(section, dict) else None
    if not isinstance(profiles, dict):
        return {}
    return {
        name: Path(value)
        for name, value in profiles.items()
        if isinstance(name, str) and isinstance(value, str) and Path(value).is_absolute()
    }


def _can_delete() -> bool:
    """Whether this Hermes deletes a session with its compression chain,
    skipping a turn's (SessionDB.delete_sessions), through its shared stores.
    The storage interface (Hermes' 2026-11-18 canary on) always does."""
    if hermes_store.has_storage_interface():
        return True
    try:
        delete = importlib.import_module("hermes_state").SessionDB.delete_sessions
        registry = importlib.import_module("hermes_state_registry")
        parameters = set(inspect.signature(delete).parameters)
    except Exception:
        return False
    return (
        parameters >= _DELETE_PARAMETERS
        and callable(getattr(registry, "acquire", None))
        and callable(getattr(registry, "release_or_close", None))
    )
