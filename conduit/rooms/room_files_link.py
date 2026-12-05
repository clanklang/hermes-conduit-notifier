"""Room files carried over Links, for Linked Rooms (Eric 2026-11-08: every participant in a room sees the same
thing).

A picture or file sent into a room is stored on the room's home (Conduit's ``POST /room-files``, under
``<hermes home>/conduit/room-files/<upload>/<name>``) and the message carries an ``@file:`` reference to that
path. The home's own agents read it there; an agent on someone else's Hermes can't, and Hermes' peer route
carries no files (a member dispatch has no field for them). So the home carries each file a room message names
to every Link with an agent in the room, as it sends the room's pages (room_copies): ``room.file`` envelopes of
CHUNK_BYTES each, sealed like every envelope, and the member's Hermes keeps the file under its own room-files
root at the same ``<upload>/<name>``, answering ``room.file_got`` once it has the whole file. A turn that comes
for one of its agents names the home's path; room_bridge_member swaps in the kept copy's (``localized``), so the
agent reads the same file on its own host, and the member's Conduit draws it from there too.

Only this host's uploads of at most MAX_FILE_BYTES go: every file a Link is owed in one pass, up to PASS_BYTES,
each again after WAIT_S without its answer, up to MAX_TRIES. A member takes them only from the Link of a room it's in,
under an upload folder and name of the shape the home writes, and only when the bytes match the digest. What
went and what's coming is kept in ``conduit-rooms/files.json`` beside rooms.json, owner only; chunks wait in
``conduit-rooms/incoming/`` until the file is whole.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import room_identity, room_links
from .files_disk import FREE_FLOOR_BYTES as FREE_FLOOR_BYTES
from .files_disk import INCOMING_TTL_S as INCOMING_TTL_S
from .files_disk import LOCK_NAME as LOCK_NAME
from .files_disk import RETENTION_S as RETENTION_S
from .files_disk import TOTAL_BYTES as TOTAL_BYTES
from .files_disk import _disk_thread_lock as _disk_thread_lock
from .files_disk import _held, _sweep
from .files_disk import _room_for as _room_for
from .files_disk import disk_lock as disk_lock
from .files_disk import files_root as files_root
from .files_protocol import _REFERENCE, _TAIL, _quoted
from .files_protocol import CHUNK as CHUNK
from .files_protocol import CHUNK_BYTES as CHUNK_BYTES
from .files_protocol import GOT as GOT
from .files_protocol import KINDS as KINDS
from .files_protocol import MAX_FILE_BYTES as MAX_FILE_BYTES
from .files_protocol import VERSION as VERSION
from .files_protocol import _chunk_from as _chunk_from
from .files_protocol import _name_ok as _name_ok
from .files_protocol import references as references
from .files_send import MAX_KEPT as MAX_KEPT
from .files_send import MAX_TRIES as MAX_TRIES
from .files_send import PASS_BYTES as PASS_BYTES
from .files_send import WAIT_S as WAIT_S
from .files_send import Sender
from .files_store import FILE_NAME as FILE_NAME
from .files_store import Store as Store
from .files_store import _origin_at, _thread_lock
from .files_store import origin_of as origin_of

logger = logging.getLogger(__name__)

INCOMING = "incoming"

# How often a guest sweeps the room files it keeps, whether or not more arrive.
SWEEP_S = 3600

# Pieces of files not yet whole, together.
INCOMING_BYTES = 64 * 1024 * 1024

# How long a member's turn waits for a file its prompt names that's still on its way: well inside the home's
# wait for its answer (room_bridge_home.WAIT_S), which Hermes' client asks again after anyway.
ARRIVAL_WAIT_S = 8.0

# Which Link sent each file kept here, at most this many (older ones go first).
MAX_ORIGINS = 20000


def localized(
    text: str,
    root: Any,
    *,
    wait_s: float = ARRIVAL_WAIT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    origin: str | None = None,
) -> str:
    """``text`` with each reference to another host's room file swapped for this host's copy of it, waiting up
    to ``wait_s`` for copies still on their way. One that never came keeps the home's path. ``origin``: the Link
    the turn came over; only a copy that Link's home sent is swapped in."""
    found = references(text)
    if not found:
        return text
    local_root = files_root(root)
    wanted = {(folder, name): local_root / folder / name for _, folder, name in found}
    missing = {key for key, path in wanted.items() if not path.is_file()}
    deadline = clock() + wait_s
    while missing and clock() < deadline:
        sleep(0.25)
        missing = {key for key in missing if not wanted[key].is_file()}

    def swap(match: re.Match) -> str:
        path = next(group for group in match.groups() if group is not None)
        tail = _TAIL.search(path)
        if (
            tail is None
            or (tail.group(1), tail.group(2)) in missing
            or (tail.group(1), tail.group(2)) not in wanted
        ):
            return match.group(0)
        if origin is not None and origin_of(root, tail.group(1), tail.group(2)) != origin:
            return match.group(0)
        local = str(wanted[(tail.group(1), tail.group(2))])
        if local == path:
            return match.group(0)
        return "@file:" + _quoted(local)

    return _REFERENCE.sub(swap, text)


class Files:
    """The room files of the rooms over Links of ``rooms`` (room_invites.Rooms): what its loop sends and its
    Links bring."""

    def __init__(self, rooms: Any) -> None:
        self.rooms = rooms
        self.store = Store(rooms.root)
        self._swept = float("-inf")
        self._sender = Sender(rooms, self.store)

    def sweep(self) -> None:
        """What the rooms loop does each pass, at most every SWEEP_S: the room files kept here age out and
        come under TOTAL_BYTES as uploads do, on a guest no more files reach or whose Conduit uploads under a
        profile (whose sweep runs on that profile's folder)."""
        now = self.rooms.clock()
        if now - self._swept < SWEEP_S:
            return
        self._swept = now
        # Pieces of files that never finished too, on a guest no more pieces reach.
        with _thread_lock:
            _sweep(Path(self.rooms.root) / room_identity.DIRECTORY / INCOMING, now)
        root = files_root(self.rooms.root)
        if not root.is_dir():
            return
        try:
            with disk_lock(self.rooms.root):
                _room_for(root, 0, now)
                self._forget_gone()
        except OSError as exc:
            logger.info("Linked Rooms couldn't sweep the room files here (%s)", type(exc).__name__)

    # --- The home ------------------------------------------------------------------------

    def note(self, room_id: str, link_id: str, events: Any) -> None:
        self._sender.note(room_id, link_id, events)

    def send_files(self) -> None:
        self._sender.send_files()

    def on_got(self, received: room_links.Received) -> None:
        self._sender.on_got(received)

    # --- A member ------------------------------------------------------------------------

    def claim(self, link_id: str, events: Any, posts: Any = ()) -> None:
        """The upload folders a page from ``link_id`` names, as that home's: a file in one comes only from
        it, so another home linked here that read the path in a room page can't send its own bytes first.
        Only the home's own people's messages count, as on the home (``posts`` are linked people's)."""
        folders = {
            folder
            for event in events or ()
            if isinstance(event, dict)
            and event.get("kind") == "message.user"
            and event.get("event_id") not in set(posts or ())
            for _path, folder, _name in references(
                (event.get("payload") if isinstance(event.get("payload"), dict) else {}).get("text")
            )
        }
        if folders:
            with self.store.update() as state:
                for folder in folders:
                    self._claim(state, folder, link_id)

    def _claim(self, state: dict[str, Any], folder: str, link_id: str) -> bool:
        """Whether ``folder`` is ``link_id``'s, claiming it when no home has; the first home to name it keeps
        it. Past MAX_ORIGINS the oldest claims go, those of folders not here first."""
        homes = state.setdefault("homes", {})
        home = homes.get(folder)
        if isinstance(home, dict) and isinstance(home.get("link"), str):
            return home["link"] == link_id
        homes[folder] = {"link": link_id, "at": self.rooms.clock()}
        if len(homes) > MAX_ORIGINS:
            root = files_root(self.rooms.root)
            oldest = sorted(
                (each for each in homes if each != folder),
                key=lambda each: ((root / each).is_dir(), _origin_at(homes[each])),
            )
            for each in oldest[: len(homes) - MAX_ORIGINS]:
                del homes[each]
        return True

    def home_of(self, folder: str) -> str | None:
        home = self.store.read().get("homes", {}).get(folder)
        return (
            home.get("link")
            if isinstance(home, dict) and isinstance(home.get("link"), str)
            else None
        )

    def on_chunk(self, received: room_links.Received) -> None:
        """A piece of a room file from the home of a room this installation's agents are in; the file is kept
        once it's whole and its digest matches."""
        body = _chunk_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.file from Link %s that isn't one", received.link_id
            )
            return
        state = self.rooms.store.read()
        if not any(
            invite["link"] == received.link_id
            and invite["room_id"] == body["room_id"]
            and (
                invite.get("status") == "started"
                # A disbanded room's last files still come, as its last pages do; never once its
                # agents left or were taken out.
                or (invite.get("status") == "ended" and invite.get("reason") == "disbanded")
            )
            for invite in state["invites"].values()
        ):
            logger.info(
                "Linked Rooms dropped a room.file from Link %s for a room it isn't in",
                received.link_id,
            )
            return
        target = files_root(self.rooms.root) / body["folder"] / body["name"]
        key = f"{body['folder']}/{body['name']}"
        if self.home_of(body["folder"]) not in (None, received.link_id):
            logger.warning(
                "Linked Rooms refused room file %s from Link %s: its upload folder is another home's",
                key,
                received.link_id,
            )
            return
        if target.is_file():
            # Kept already (sent again before its answer came): answered once, on its last piece, when it's
            # this home's and these bytes. Another home's file under the same folder and name stays as it is.
            if body["index"] != body["count"] - 1:
                return
            if (
                origin_of(self.rooms.root, body["folder"], body["name"]) != received.link_id
                or _digest(target) != body["sha"]
            ):
                logger.warning(
                    "Linked Rooms refused room file %s from Link %s: another file has its folder and "
                    "name here",
                    key,
                    received.link_id,
                )
                return
        else:
            whole = self._take(received.link_id, body)
            if whole is None:
                return
            if not self._keep(target, whole, body, received.link_id):
                return
        try:
            self.rooms.send(
                received.link_id,
                GOT,
                {
                    "v": VERSION,
                    "room_id": body["room_id"],
                    "folder": body["folder"],
                    "name": body["name"],
                    "sha": body["sha"],
                },
                message_id=f"{GOT}:"
                + hashlib.sha256(
                    json.dumps([body["sha"], body["folder"], body["name"], body["index"]]).encode()
                ).hexdigest()[:32],
            )
        except room_links.LinkError as exc:
            logger.info(
                "Linked Rooms couldn't answer a room file from Link %s (%s); the home sends it again",
                received.link_id,
                exc.code,
            )

    def _note_origin(self, key: str, link_id: str) -> bool:
        """Which Link sent ``key``, unless its folder is another home's. Past MAX_ORIGINS, the records of
        files gone from here go first, then the oldest files with theirs, so no file kept here is without
        its sender."""
        root = files_root(self.rooms.root)
        with self.store.update() as kept:
            if not self._claim(kept, key.split("/", 1)[0], link_id):
                return False
            origins = kept.setdefault("kept", {})
            origins[key] = {"link": link_id, "at": self.rooms.clock()}
            if len(origins) <= MAX_ORIGINS:
                return True
            for old in [old for old in origins if old != key and not (root / old).is_file()]:
                del origins[old]
            oldest = sorted(
                (old for old in origins if old != key), key=lambda old: _origin_at(origins[old])
            )
            over = len(origins) - MAX_ORIGINS
            for old in oldest:
                if over <= 0:
                    break
                with contextlib.suppress(OSError):
                    (root / old).unlink()
                # A file that wouldn't go (held open on Windows) keeps its sender; the next oldest goes instead.
                if not os.path.lexists(root / old):
                    del origins[old]
                    over -= 1
        return True

    def _forget_gone(self) -> None:
        """The records of files the sweep took."""
        root = files_root(self.rooms.root)
        with self.store.update() as kept:
            origins = kept.get("kept")
            if isinstance(origins, dict):
                for old in [old for old in origins if not (root / old).is_file()]:
                    del origins[old]
            homes = kept.get("homes")
            if isinstance(homes, dict):
                # A folder named a day ago that never came, or one the sweep took.
                now = self.rooms.clock()
                for old in [
                    old
                    for old in homes
                    if not (root / old).is_dir() and now - _origin_at(homes[old]) > INCOMING_TTL_S
                ]:
                    del homes[old]

    def _take(self, link_id: str, body: dict[str, Any]) -> bytes | None:
        """Keeps one chunk; the file's bytes once every chunk is here."""
        incoming = Path(self.rooms.root) / room_identity.DIRECTORY / INCOMING
        folder = incoming / hashlib.sha256(f"{link_id}\0{body['sha']}".encode()).hexdigest()[:32]
        with _thread_lock:
            try:
                incoming.mkdir(parents=True, exist_ok=True, mode=0o700)
                _sweep(incoming, self.rooms.clock())
                if (
                    _held(incoming) + len(body["data"]) > INCOMING_BYTES
                    or shutil.disk_usage(incoming).free - len(body["data"]) < FREE_FLOOR_BYTES
                ):
                    logger.info(
                        "Linked Rooms dropped a piece of room file %s/%s from Link %s: no room for it here",
                        body["folder"],
                        body["name"],
                        link_id,
                    )
                    return None
                folder.mkdir(exist_ok=True, mode=0o700)
                (folder / f"{body['index']:05d}").write_bytes(body["data"])
                parts = sorted(folder.iterdir())
                if len(parts) < body["count"]:
                    return None
                whole = b"".join(part.read_bytes() for part in parts[: body["count"]])
            except OSError as exc:
                logger.info(
                    "Linked Rooms dropped a piece of room file %s/%s from Link %s (%s)",
                    body["folder"],
                    body["name"],
                    link_id,
                    type(exc).__name__,
                )
                return None
            shutil.rmtree(folder, ignore_errors=True)
        if len(whole) != body["size"] or hashlib.sha256(whole).hexdigest() != body["sha"]:
            logger.info(
                "Linked Rooms dropped room file %s/%s from Link %s: it didn't match its digest",
                body["folder"],
                body["name"],
                link_id,
            )
            return None
        return whole

    def _keep(
        self, target: Path, whole: bytes, body: dict[str, Any], link_id: str | None = None
    ) -> bool:
        name = None
        try:
            root = files_root(self.rooms.root)
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with disk_lock(self.rooms.root):
                if not _room_for(root, len(whole), self.rooms.clock()):
                    logger.info(
                        "Linked Rooms didn't keep room file %s/%s: room files are full here (%d GB, or "
                        "under %d GB free)",
                        body["folder"],
                        body["name"],
                        TOTAL_BYTES >> 30,
                        FREE_FLOOR_BYTES >> 30,
                    )
                    return False
                # Checked again on the final path, whatever the name let through.
                inside = os.path.dirname(os.path.abspath(target.parent)) == os.path.abspath(
                    root
                ) and os.path.dirname(os.path.abspath(target)) == os.path.abspath(target.parent)
                if inside:
                    target.parent.mkdir(exist_ok=True, mode=0o700)
                    inside = os.path.dirname(os.path.realpath(target.parent)) == os.path.realpath(
                        root
                    )
                if not inside:
                    logger.warning(
                        "Linked Rooms didn't keep room file %s/%s: it would land outside room files",
                        body["folder"],
                        body["name"],
                    )
                    return False
                if target.parent.is_symlink() or target.is_symlink():
                    # Nothing Linked Rooms or an upload makes: a carried file is never written through one.
                    logger.warning(
                        "Linked Rooms didn't keep room file %s/%s: its folder here is a symlink",
                        body["folder"],
                        body["name"],
                    )
                    return False
                # Record the sender before the file becomes visible, under the sweep lock.
                if link_id is not None and not self._note_origin(
                    f"{body['folder']}/{body['name']}", link_id
                ):
                    logger.warning(
                        "Linked Rooms refused room file %s/%s from Link %s: its upload folder "
                        "is another home's",
                        body["folder"],
                        body["name"],
                        link_id,
                    )
                    return False
                descriptor, name = tempfile.mkstemp(prefix=".carried.", dir=target.parent)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(whole)
                os.chmod(name, 0o600)
                os.replace(name, target)
                name = None
                return True
        except OSError as exc:
            if name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(name)
            level = (
                logging.WARNING if exc.errno not in (errno.ENOSPC, errno.EDQUOT) else logging.INFO
            )
            logger.log(
                level,
                "Linked Rooms couldn't keep room file %s/%s (%s)",
                body["folder"],
                body["name"],
                type(exc).__name__,
            )
            return False


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
