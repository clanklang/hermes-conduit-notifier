"""Read, migrate and remove persisted room replicas."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import urllib.parse
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

from ... import hermes_store  # ty: ignore[import-not-found]
from . import room_identity, room_posts
from .copies_protocol import OUT_MARK, OUT_REASONS, YOURS, out_of_invite

logger = logging.getLogger(__name__)

FILE_NAME = "copies.db"

# The folder whose store keeps the copies under Hermes' storage interface (hermes_store.SHARED_STATE_DB in it).
STORE_DIRECTORY = "copies"

# The copy's reads, as groups.log has them.
MAX_LOG_LIMIT = 500

# A read a writer held past sqlite's own wait is tried again this often (as room_rules).
READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05

_TABLE = """CREATE TABLE IF NOT EXISTS conduit_room_copies (
    room_id TEXT PRIMARY KEY, link TEXT NOT NULL, home_name TEXT NOT NULL, members_json TEXT NOT NULL,
    state_json TEXT NOT NULL, updated_at REAL NOT NULL)"""

# Who wrote the posts the home made for linked people (room_posts): their name there, or null for this
# installation's own owner.
_POSTS_TABLE = """CREATE TABLE IF NOT EXISTS conduit_room_copy_posts (
    room_id TEXT NOT NULL, event_id TEXT NOT NULL, by_name TEXT, PRIMARY KEY (room_id, event_id))"""

_db_lock = threading.Lock()

_move_lock = threading.Lock()


class CopiesError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def path(root: Any) -> Path:
    """The copies' file: ``copies.db``, or on Hermes' storage interface its store's ``shared-state.db``, where the
    ``copies.db`` an older Hermes kept is moved (with its journal files) the first time."""
    folder = Path(root) / room_identity.DIRECTORY
    if not hermes_store.has_storage_interface():
        return folder / FILE_NAME
    file = folder / STORE_DIRECTORY / hermes_store.SHARED_STATE_DB
    old = folder / FILE_NAME
    if old.exists() and not file.exists():
        with _move_lock:
            if old.exists() and not file.exists():
                try:
                    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    for suffix in ("-wal", "-shm", ""):
                        moving = old.with_name(old.name + suffix)
                        if moving.exists():
                            os.replace(moving, file.with_name(file.name + suffix))
                except OSError:
                    logger.warning(
                        "Linked Rooms couldn't move its copies of other people's rooms to %s",
                        file,
                        exc_info=True,
                    )
    return file


def copies(root: Any) -> list[dict[str, Any]]:
    """Each room hosted elsewhere this installation has a copy of, the one that changed last first."""
    from . import room_invites

    invites = room_invites.Store(root).read()["invites"]
    shown = []
    for row in _rows(path(root)):
        invite = invites.get(f"{row['link']}/{row['room_id']}")
        try:
            shown.append(_shown(row, invite))
            if invite is not None:
                _note_yours(path(root), row, invite)
        except (TypeError, ValueError, RecursionError, AttributeError):
            _skipped(
                f"copy:{row['room_id']}",
                "Linked Rooms skipped its copy of room %s: it can't read it",
                row["room_id"],
            )
    return shown


def _note_yours(file: Path, row: sqlite3.Row, invite: dict[str, Any]) -> None:
    """A copy kept before it noted your agents (0.115) notes them while its invite lasts: an ended room's copy
    takes no more pages."""
    members = json.loads(row["members_json"])
    if all(YOURS in member and OUT_MARK in member for member in members):
        return
    try:
        with _db_lock, closing(sqlite3.connect(file)) as conn, conn:
            conn.execute(
                "UPDATE conduit_room_copies SET members_json=? WHERE room_id=? AND members_json=?",
                (json.dumps(_marked(members, invite)), row["room_id"], row["members_json"]),
            )
    except sqlite3.Error:  # noted on a later read
        pass


def copy(root: Any, room_id: Any) -> dict[str, Any]:
    found = next((each for each in copies(root) if each["room_id"] == room_id), None)
    if found is None:
        raise CopiesError("no_copy", "This Hermes has no copy of that room", 404)
    return found


def log(root: Any, room_id: Any, *, since_seq: Any = 0, limit: Any = 100) -> dict[str, Any]:
    """The copy's events after ``since_seq``, in groups.log's shape."""
    if not isinstance(room_id, str) or not room_id:
        raise CopiesError("bad_room", "Name the room")
    if type(since_seq) is not int or since_seq < 0:
        raise CopiesError("bad_since", "since_seq is a whole number, 0 or more")
    if type(limit) is not int or not 1 <= limit <= MAX_LOG_LIMIT:
        raise CopiesError("bad_limit", f"limit is 1 to {MAX_LOG_LIMIT}")
    file = path(root)
    if not file.exists():
        raise CopiesError("no_copy", "This Hermes has no copy of that room", 404)

    def read() -> tuple[Any, list[sqlite3.Row], dict[str, str | None]]:
        with closing(_reader(file)) as conn:
            try:
                room = conn.execute(
                    """SELECT authority_gateway_id, authority_epoch, last_seq FROM
                                    hosted_room_replicas WHERE room_id=?""",
                    (room_id,),
                ).fetchone()
                rows = (
                    conn.execute(
                        """SELECT room_id, seq, event_id, kind, actor_json, authority_epoch,
                                    payload_json, created_at FROM hosted_room_replica_events WHERE room_id=? AND
                                    seq>? ORDER BY seq LIMIT ?""",
                        (room_id, since_seq, limit),
                    ).fetchall()
                    if room is not None
                    else []
                )
            except sqlite3.OperationalError as exc:
                if _busy(exc):
                    raise
                return None, [], {}
            try:
                posts = {
                    row["event_id"]: row["by_name"]
                    for row in conn.execute(
                        "SELECT event_id, by_name FROM conduit_room_copy_posts WHERE room_id=?",
                        (room_id,),
                    )
                }
            except sqlite3.OperationalError as exc:
                if _busy(exc):
                    raise
                posts = {}  # a copy whose home never posted for anyone
            return room, rows, posts

    room, rows, posts = _retried(read)
    if room is None:
        raise CopiesError("no_copy", "This Hermes has no copy of that room", 404)
    events = []
    for row in rows:
        try:
            event = {
                "room_id": row["room_id"],
                "seq": int(row["seq"]),
                "event_id": row["event_id"],
                "kind": row["kind"],
                "actor": json.loads(row["actor_json"]),
                "authority_epoch": None
                if row["authority_epoch"] is None
                else int(row["authority_epoch"]),
                "payload": json.loads(row["payload_json"]),
                "created_at": float(row["created_at"]),
            }
        except (TypeError, ValueError, RecursionError):
            _skipped(
                f"event:{room_id}",
                "Linked Rooms skipped an event of room %s's copy it can't read",
                room_id,
            )
            continue
        if row["event_id"] in posts:
            event["post"] = {"by": posts[row["event_id"]]}
        events.append(event)
    latest = int(room["last_seq"])
    cursor = int(rows[-1]["seq"]) if rows else since_seq
    return {
        "events": events,
        "cursor": cursor,
        "latest_seq": latest,
        "has_more": cursor < latest,
        "authority": {
            "gateway_id": room["authority_gateway_id"],
            "epoch": int(room["authority_epoch"]),
        },
    }


def forget(root: Any, room_id: Any) -> dict[str, Any]:
    """Deletes this installation's copy of a room that's over for it, and what its owner posted there. A room its
    agents are still in is refused (its posts frame their turns: leave first), and so is one this installation
    hosts, whose posts are the home's record of who wrote what."""
    from . import room_invites

    if not isinstance(room_id, str) or not room_id:
        raise CopiesError("bad_room", "Name the room")
    try:
        state = room_invites.Store(root).read()
    except room_invites.RoomsError:
        raise CopiesError(
            "unreadable", "This Hermes can't read its rooms now: try again", 503
        ) from None
    if room_id in state["drafts"]:
        raise CopiesError("hosted", "This Hermes hosts that room: it keeps no copy of it", 409)
    if any(
        invite["room_id"] == room_id and invite["status"] == "started" and invite["joined"]
        for invite in state["invites"].values()
    ):
        raise CopiesError("still_in", "Your agents are still in that room: leave it first", 409)
    file = path(root)
    forgotten = False
    if file.exists():
        with _db_lock, closing(sqlite3.connect(file)) as conn, conn:
            for table in (
                "hosted_room_replica_events",
                "hosted_room_replicas",
                "conduit_room_copies",
                "conduit_room_copy_posts",
            ):
                with suppress(sqlite3.OperationalError):
                    forgotten = (
                        conn.execute(f"DELETE FROM {table} WHERE room_id=?", (room_id,)).rowcount
                        > 0
                        or forgotten
                    )
    room_posts.forget(root, room_id)
    return {"room_id": room_id, "forgotten": forgotten}


def _create(file: Path) -> None:
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    file.parent.chmod(0o700)
    descriptor = os.open(file, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    file.chmod(0o600)


def _reader(file: Path) -> sqlite3.Connection:
    # Quoted, so a home path with ? or # in it is still the file's. Sqlite waits out a writer for 5 s.
    conn = sqlite3.connect(f"file:{urllib.parse.quote(str(file))}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _busy(exc: sqlite3.Error) -> bool:
    """Whether a read failed for a writer, not for what the file holds: tried again (_retried)."""
    text = str(exc).lower()
    return "locked" in text or "busy" in text or "disk i/o error" in text


def _retried(read: Callable[[], Any]) -> Any:
    """A read, tried again after a writer held it past sqlite's own wait, or mid-checkpoint (as room_rules)."""
    for attempt in range(READ_RETRIES + 1):
        try:
            return read()
        except sqlite3.OperationalError as exc:
            if attempt == READ_RETRIES or not _busy(exc):
                raise
            time.sleep(READ_RETRY_PAUSE)


_skipped_told: set[str] = set()


def _skipped(key: str, message: str, *args: Any) -> None:
    if key not in _skipped_told:
        _skipped_told.add(key)
        logger.warning(message, *args)


def _held(file: Path, room_id: str) -> int:
    try:
        with closing(_reader(file)) as conn:
            row = conn.execute(
                "SELECT last_seq FROM hosted_room_replicas WHERE room_id=?", (room_id,)
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row["last_seq"]) if row is not None else 0


def _rows(file: Path) -> list[sqlite3.Row]:
    if not file.exists():
        return []

    def read() -> list[sqlite3.Row]:
        with closing(_reader(file)) as conn:
            try:
                return conn.execute("""SELECT r.room_id, r.name, r.authority_gateway_id, r.last_seq, r.latest_seq,
                    c.link, c.home_name, c.members_json, c.state_json, c.updated_at
                    FROM hosted_room_replicas r JOIN conduit_room_copies c ON c.room_id = r.room_id
                    ORDER BY c.updated_at DESC, r.room_id""").fetchall()
            except sqlite3.OperationalError as exc:
                if _busy(exc):
                    raise
                return []  # a copy that hasn't taken a page yet

    return _retried(read)


def _shown(row: sqlite3.Row, invite: dict[str, Any] | None) -> dict[str, Any]:
    """A copy as Conduit shows it, with what its invite says while this installation keeps it: your agents in it,
    and whether it goes on."""
    state, members = json.loads(row["state_json"]), json.loads(row["members_json"])
    if invite is not None:
        status, reason, started_at, ended_at = (
            invite["status"],
            invite["reason"],
            invite["started_at"],
            invite["ended_at"],
        )
        yours = [
            {
                "member_id": agent["member_id"],
                "profile": agent["profile"],
                "handle": agent["handle"],
            }
            for agent in invite["joined"]
        ]
    else:  # the invite forgotten: your agents as the copy marked them, and left unless its home said it ended
        status, reason, started_at, ended_at = "left", "left", None, None
        yours = [
            {
                "member_id": member["member_id"],
                "profile": member[YOURS],
                "handle": member.get("handle"),
            }
            for member in members
            if isinstance(member.get(YOURS), str)
        ]
    if state.get("ended") is not None:
        status, reason = "ended", state["ended"]
    # Its invite forgotten, who's out as the copy marked them when it last took a page or a room.out.
    out = (
        out_of_invite(invite)
        if invite is not None
        else {
            member["member_id"]: member[OUT_MARK]
            for member in members
            if isinstance(member.get("member_id"), str) and member.get(OUT_MARK) in OUT_REASONS
        }
    )
    members = [
        {key: value for key, value in member.items() if key not in (YOURS, OUT_MARK)}
        for member in members
    ]
    return {
        "room_id": row["room_id"],
        "name": row["name"],
        "link": row["link"],
        "from": row["home_name"],
        "members": members,
        "yours": yours,
        "out": out,
        # In it with none of your agents (room_invites.PERSON): you read it and post in it.
        "just_me": bool(invite and invite.get("just_me")),
        "status": status,
        "reason": reason,
        "started_at": started_at,
        "ended_at": ended_at,
        "state": state,
        "last_seq": int(row["last_seq"]),
        "latest_seq": int(row["latest_seq"]),
        "updated_at": float(row["updated_at"]),
    }


def _marked(members: list[dict[str, Any]], invite: dict[str, Any]) -> list[dict[str, Any]]:
    mine = {
        agent["member_id"]: agent["profile"]
        for agent in [*invite["joined"], *invite.get("gone", ())]
    }
    out = out_of_invite(invite)
    return [
        {
            **member,
            YOURS: mine.get(member.get("member_id")),
            OUT_MARK: out.get(member.get("member_id")),
        }
        for member in members
    ]
