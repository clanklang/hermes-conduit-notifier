"""Read room sessions, continuations and membership from Hermes stores."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

STATE_DB = "state.db"

# hosted_rooms.default_db_path(): the legacy service's rooms, in the root home.
LEGACY_ROOMS_DB = "shared-state.db"

ROOM_SOURCE = "bot_room"

ROOM_SESSION_ID = re.compile(r"room_[0-9a-f]{32}")

ROOM_TITLE = "Group: "

_ROOM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

# An older Hermes numbered a continuation's title ("Group: <room id> #2").
_NUMBERED = re.compile(r"\s+#\d+$")

# Sessions followed to find a session's room: back through compactions and
# delegations, and forward to the continuation holding a compacted title.
LINEAGE_HOPS = 32

# Children of one session read when looking for its continuation.
MAX_CHILDREN = 16

_LINEAGE_COLUMNS = ("parent_session_id", "end_reason", "model_config")

# Profiles whose stores are read for a room another profile owns.
MAX_PROFILE_STORES = 64

# Hermes' own budget for a read-only reader (as room_memory): a rollback-journal
# store keeps readers waiting while another process commits, and a WAL
# writer's checkpoint shows them "disk I/O error" for a few milliseconds.
READ_TIMEOUT = 5.0

READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05

_Read = TypeVar("_Read")


class RoomStoreError(RuntimeError):
    """A room session's room couldn't be read, so whether it has other
    people's agents in it is unknown."""


class SessionStoreError(RoomStoreError):
    """A session's own record couldn't be read, so whether it's a room's at
    all is unknown."""


@dataclass(frozen=True)
class RoomTurn:
    room_id: str
    side: str  # "home": the room lives on this host; "member": on another installation
    with_others: bool  # a member from another installation sits in the room
    session_id: str
    # Handles of the members from other installations, when this host has the
    # roster (it hosts the room).
    others: tuple[str, ...] = ()
    # On the home: the peer ids of those members (room_invites.peer_id of
    # their Link, "" for one without), and the Links of the people in it with
    # no agents ("Just me"), None when rooms.json couldn't be read. Only what
    # ``_lifted`` needs to tell a room of the owner's own Hermes apart.
    peers: tuple[str, ...] = ()
    just_me: tuple[str, ...] | None = ()
    # A room whose others all came over own Links (``_lifted``): with_others
    # False, and the turn is told it runs as at home (OWN_FRAMING).
    own: bool = False


def _lineage(path: Path, session_id: str) -> tuple[list[tuple[str, str]], str]:
    """``(id, source)`` from the session back through the session a
    compaction continues and the one that delegated it, and the room title
    the nearest of them holds, else the title Hermes moved forward to a
    compaction's continuation. A delegated child's own title (Hermes titles
    one "Subagent: <goal>") is never the room's. Empty when the session has
    no row (or the store keeps no sessions of the shape Hermes' rooms need)."""
    if not path.exists():
        return [], ""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
        if not {"id", "source", "title"} <= columns:
            return [], ""
        extra = ", ".join(column if column in columns else "NULL" for column in _LINEAGE_COLUMNS)
        select = f"SELECT source, title, {extra} FROM sessions WHERE id = ?"
        hops: list[
            tuple[str, str, str, str, bool]
        ] = []  # (id, source, title, end_reason, delegated)
        current, row = session_id, conn.execute(select, (session_id,)).fetchone()
        while row is not None:
            source, title, parent, end_reason, config = row
            delegated = _delegated(source, config)
            hops.append(
                (
                    current,
                    str(source or "").strip().lower(),
                    str(title or ""),
                    str(end_reason or ""),
                    delegated,
                )
            )
            if not parent or len(hops) >= LINEAGE_HOPS:
                break
            parent_row = conn.execute(select, (parent,)).fetchone()
            # A branch is a conversation of its own.
            if parent_row is None or not (parent_row[3] == "compression" or delegated):
                break
            current, row = str(parent), parent_row
        own = [hop for hop in hops if not hop[4]]
        title = next((hop[2] for hop in own if hop[2].strip()), "")
        if not title and {"parent_session_id", "end_reason"} <= columns:
            compacted = next((hop[0] for hop in own if hop[3] == "compression"), None)
            if compacted is not None:
                title = _moved_title(conn, compacted, columns)
        return [(hop[0], hop[1]) for hop in hops], title
    finally:
        conn.close()


def _moved_title(conn: sqlite3.Connection, session_id: str, columns: set[str]) -> str:
    """The title of the continuation a compacted session's title moved to."""
    config = "model_config" if "model_config" in columns else "NULL"
    newest = "started_at" if "started_at" in columns else "rowid"
    current = session_id
    for _ in range(LINEAGE_HOPS):
        ended = conn.execute("SELECT end_reason FROM sessions WHERE id = ?", (current,)).fetchone()
        if ended is None or ended[0] != "compression":
            return ""
        children = conn.execute(
            f"SELECT id, title, {config} FROM sessions WHERE parent_session_id = ? ORDER BY {newest} DESC LIMIT ?",
            (current, MAX_CHILDREN),
        ).fetchall()
        # The continuation: a child that isn't a branch or a delegation.
        child = next(
            (row for row in children if not _marks(row[2]) & {"_branched_from", "_delegate_from"}),
            None,
        )
        if child is None:
            return ""
        if str(child[1] or "").strip():
            return str(child[1])
        current = str(child[0])
    return ""


def _delegated(source: Any, config: Any) -> bool:
    """Whether a session is a delegated child (Hermes marks one in its
    model_config; one spawned under a gateway turn keeps the turn's source)."""
    marks = _marks(config)
    return "_branched_from" not in marks and (
        "_delegate_from" in marks or str(source or "").strip().lower() == "subagent"
    )


def _marks(config: Any) -> set[str]:
    """The lineage markers set in a session's model_config."""
    try:
        parsed = json.loads(config) if isinstance(config, str) and config else {}
    except (ValueError, RecursionError):
        return set()
    if not isinstance(parsed, dict):
        return set()
    return {key for key in ("_branched_from", "_delegate_from", "_reset_from") if parsed.get(key)}


def _room_id(title: str) -> str:
    if not title.startswith(ROOM_TITLE):
        return ""
    room_id = _NUMBERED.sub("", title[len(ROOM_TITLE) :].strip())
    # A legacy Desktop group's title carries its display name, not a room id.
    return room_id if _ROOM_ID.fullmatch(room_id) else ""


def room_stores(home: Path) -> list[Path]:
    """Where a room can be: this profile's store, the root's, the legacy
    service's, then each profile's (a canonical room lives in its owner's)."""
    root = home.parent.parent if home.parent.name == "profiles" else home
    paths = [home / STATE_DB, root / STATE_DB, root / LEGACY_ROOMS_DB]
    profiles = root / "profiles"
    with contextlib.suppress(OSError):
        paths += sorted(profiles.glob(f"*/{STATE_DB}"))[:MAX_PROFILE_STORES]
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def _room_members(room_id: str, home: Path) -> list[Any] | None:
    """The room's roster, None when no store has the room. A store that
    can't be read only matters when no other store has the room."""
    unreadable: list[Path] = []
    for path in room_stores(home):
        try:
            members = _read(lambda path=path: _members_in(path, room_id))
        except Exception:
            logger.debug(
                "conduit_push: couldn't read room %s from %s", room_id, path, exc_info=True
            )
            unreadable.append(path)
            continue
        if members is not None:
            return members
    if unreadable:
        raise RoomStoreError(f"couldn't read room {room_id}'s members")
    return None


def room_name(room_id: str, home: Any = None) -> str:
    """The name of a room this Hermes hosts, as its members see it, or ""
    when no store that can be read has one (hermes-conduit#2064: its pushes
    are titled with it instead of the hidden chat's ``Group: <room id>``)."""
    if not room_id:
        return ""
    home_path = Path(home) if home is not None else _hermes_home()
    if home_path is None:
        return ""
    for path in room_stores(home_path):
        try:
            name = _read(lambda path=path: _name_in(path, room_id))
        except Exception:
            logger.debug(
                "conduit_push: couldn't read room %s's name from %s", room_id, path, exc_info=True
            )
            continue
        if name is not None:
            return name
    return ""


def _hermes_home() -> Path | None:
    try:
        from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

        return Path(get_hermes_home())
    except Exception:
        return None


def _name_in(path: Path, room_id: str) -> str | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        try:
            row = conn.execute(
                "SELECT name FROM hosted_rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
        except sqlite3.OperationalError as error:
            if any(
                missing in str(error).lower() for missing in ("no such table", "no such column")
            ):
                return None
            raise
        if row is None or not isinstance(row[0], str) or not row[0].strip():
            return None
        return row[0].strip()
    finally:
        conn.close()


def _members_in(path: Path, room_id: str) -> list[Any] | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        try:
            row = conn.execute(
                "SELECT members_json FROM hosted_rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
        except sqlite3.OperationalError as error:
            # A store without rooms, or with another Hermes' shape of them.
            if any(
                missing in str(error).lower() for missing in ("no such table", "no such column")
            ):
                return None
            raise
        if row is None:
            return None
        members = json.loads(row[0])
        if not isinstance(members, list):
            raise ValueError("the room's members aren't a list")
        if not all(_known_member(member) for member in members):
            raise ValueError("a member of the room isn't of a shape Hermes writes")
        return members
    finally:
        conn.close()


def _known_member(member: Any) -> bool:
    """Whether a roster entry has a shape Hermes writes
    (gateway/hosted_room_discussion): an object whose target, if it has one,
    is this host's agent or a peer's."""
    if not isinstance(member, dict):
        return False
    target = member.get("target")
    return target is None or (isinstance(target, dict) and target.get("kind") in ("local", "peer"))


def _read(read: Callable[[], _Read]) -> _Read:
    for attempt in range(READ_RETRIES + 1):
        try:
            return read()
        except sqlite3.Error as error:
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                raise
            time.sleep(READ_RETRY_PAUSE)
    raise AssertionError("unreachable")
