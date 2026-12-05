"""Send the room files owed to each linked room member."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from typing import Any

from . import room_copies, room_links
from .files_disk import files_root
from .files_protocol import CHUNK, CHUNK_BYTES, MAX_FILE_BYTES, VERSION, references
from .files_store import Store

logger = logging.getLogger(__name__)

# Stay below the mailbox's 64 MB pending limit.
PASS_BYTES = 24 * 1024 * 1024
WAIT_S = 120
MAX_TRIES = 5
MAX_KEPT = 2000


class Sender:
    def __init__(self, rooms: Any, store: Store) -> None:
        self.rooms = rooms
        self.store = store
        self._told: set[str] = set()

    def _tell_once(self, key: str, message: str, *args: Any) -> None:
        # note runs again on each retry of an unanswered page.
        if key in self._told or len(self._told) >= MAX_KEPT:
            return
        self._told.add(key)
        logger.info(message, *args)

    def _upload_roots(self) -> set[str]:
        """Where this installation's uploads are: its root home's room files and each profile's, since
        POST /room-files stores under the profile Conduit names."""
        root = Path(self.rooms.root)
        roots = {os.path.realpath(files_root(root))}
        try:
            profiles = list((root / "profiles").iterdir())
        except OSError:
            profiles = []
        roots.update(
            os.path.realpath(files_root(profile)) for profile in profiles if profile.is_dir()
        )
        return roots

    def note(self, room_id: str, link_id: str, events: Any) -> None:
        """The room files the events of a page going to ``link_id`` name, to send after it."""
        found = [
            (event, ref)
            for event in events or ()
            if isinstance(event, dict) and event.get("kind") == "message.user"
            for ref in references(
                (event.get("payload") if isinstance(event.get("payload"), dict) else {}).get("text")
            )
        ]
        if not found:
            return
        local_roots = self._upload_roots()
        wanted: dict[str, dict[str, Any]] = {}
        for _event, (path, folder, name) in found:
            real = os.path.realpath(path)
            if (
                os.path.dirname(os.path.dirname(real)) not in local_roots
                or os.path.basename(real) != name
                or os.path.basename(os.path.dirname(real)) != folder
            ):
                self._tell_once(
                    f"{link_id}/{folder}/{name}",
                    "Linked Rooms doesn't carry %s/%s to Link %s: it "
                    "isn't one of this host's uploads",
                    folder,
                    name,
                    link_id,
                )
                continue
            try:
                size = os.stat(real).st_size
            except OSError as exc:
                self._tell_once(
                    f"{link_id}/{folder}/{name}",
                    "Linked Rooms doesn't carry %s/%s to Link %s: it can't be read (%s)",
                    folder,
                    name,
                    link_id,
                    type(exc).__name__,
                )
                continue
            if not os.path.isfile(real):
                self._tell_once(
                    f"{link_id}/{folder}/{name}",
                    "Linked Rooms doesn't carry %s/%s to Link %s: it isn't a file",
                    folder,
                    name,
                    link_id,
                )
                continue
            if size > MAX_FILE_BYTES:
                self._tell_once(
                    f"{link_id}/{folder}/{name}",
                    "Linked Rooms doesn't carry %s/%s to Link %s: it's over %d MB",
                    folder,
                    name,
                    link_id,
                    MAX_FILE_BYTES // (1024 * 1024),
                )
                continue
            wanted[f"{folder}/{name}"] = {
                "room": room_id,
                "size": size,
                "base": os.path.dirname(os.path.dirname(real)),
            }
        if not wanted:
            return
        with self.store.update() as state:
            out = state["out"].setdefault(link_id, {})
            for key, entry in wanted.items():
                if key not in out:
                    out[key] = {
                        **entry,
                        "rooms": [room_id],
                        "at": None,
                        "tries": 0,
                        "done": False,
                        "noted": self.rooms.clock(),
                    }
                elif room_id not in _rooms_of(out[key]):
                    # Shared in another room too: it still goes while either has that Link's people in it.
                    out[key]["rooms"] = [*_rooms_of(out[key]), room_id]
            if len(out) > MAX_KEPT:
                # Files the guest has go first; one still owed goes only past that, and says so.
                oldest = sorted(out, key=lambda each: (not out[each]["done"], out[each]["noted"]))
                for key in oldest[: len(out) - MAX_KEPT]:
                    if not out[key]["done"]:
                        logger.info(
                            "Linked Rooms stopped carrying room file %s to Link %s: over %d files are "
                            "waiting for it",
                            key,
                            link_id,
                            MAX_KEPT,
                        )
                    del out[key]

    def send_files(self) -> None:
        """What the rooms loop does each pass on the home: the files each Link is owed, oldest first, all
        their chunks, up to PASS_BYTES a Link (always at least one file), so a message naming several files
        has them on their way within a guest's ARRIVAL_WAIT_S."""
        now = self.rooms.clock()
        state = self.store.read()
        drafts = self.rooms.store.read()["drafts"]
        for link_id, out in sorted(state["out"].items()):
            rooms_for: dict[str, str] = {}
            for key, entry in sorted(out.items()):
                receiving = [
                    room_id
                    for room_id in _rooms_of(entry)
                    if room_id in drafts and _owed(drafts[room_id], link_id)
                ]
                if not receiving:
                    # Nobody of that Link's is in its rooms any more, so its host wouldn't keep the file.
                    self._drop(link_id, key)
                    continue
                rooms_for[key] = receiving[0]
                if (
                    not entry["done"]
                    and entry["tries"] >= MAX_TRIES
                    and entry["at"] is not None
                    and now - entry["at"] >= WAIT_S
                ):
                    logger.info(
                        "Linked Rooms gave up carrying %s to Link %s: no answer after %d tries",
                        key,
                        link_id,
                        MAX_TRIES,
                    )
                    self._drop(link_id, key)
            out = self.store.read()["out"].get(link_id, {})
            due = [
                key
                for key, entry in sorted(out.items(), key=lambda item: item[1]["noted"])
                if not entry["done"]
                and entry["tries"] < MAX_TRIES
                and (entry["at"] is None or now - entry["at"] >= WAIT_S)
            ]
            sent = 0
            for key in due:
                if sent and sent + out[key].get("size", 0) > PASS_BYTES:
                    break
                if key not in rooms_for:
                    continue
                size = self._send_file(link_id, key, {**out[key], "room": rooms_for[key]}, now)
                if size is None:
                    break
                sent += size

    def _send_file(self, link_id: str, due: str, entry: dict[str, Any], now: float) -> int | None:
        """Sends one file's chunks to ``link_id``: the bytes sent (0 when it went no further), or None when
        nothing more goes to that Link this pass."""
        folder, name = due.split("/", 1)
        # Where it was uploaded (an entry from before 0.149's profiles: the root home's), checked again.
        base = entry.get("base")
        if not isinstance(base, str):
            base = os.path.realpath(files_root(self.rooms.root))
        path = Path(base) / folder / name
        if (
            base not in self._upload_roots()
            or os.path.dirname(os.path.dirname(os.path.realpath(path))) != base
        ):
            self._drop(link_id, due)
            return 0
        try:
            data = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            # Swept on the home (a month after its upload): nothing left to carry.
            self._drop(link_id, due)
            return 0
        except OSError as exc:
            # Not readable just now: it stays owed and goes on a later pass.
            self._tell_once(
                f"read:{due}",
                "Linked Rooms couldn't read room file %s to carry it (%s); it tries again",
                due,
                type(exc).__name__,
            )
            return 0
        if len(data) > MAX_FILE_BYTES:
            self._drop(link_id, due)
            return 0
        digest = hashlib.sha256(data).hexdigest()
        count = max(1, math.ceil(len(data) / CHUNK_BYTES))
        tries = entry["tries"] + 1
        with self.store.update() as kept:
            kept_entry = kept["out"].get(link_id, {}).get(due)
            if kept_entry is None or kept_entry["done"]:
                return 0
            kept_entry.update({"at": now, "tries": tries, "sha": digest})
        index = 0
        try:
            for index in range(count):
                body = {
                    "v": VERSION,
                    "room_id": entry["room"],
                    "folder": folder,
                    "name": name,
                    "sha": digest,
                    "size": len(data),
                    "index": index,
                    "count": count,
                    "data": base64.b64encode(
                        data[index * CHUNK_BYTES : (index + 1) * CHUNK_BYTES]
                    ).decode(),
                }
                message_id = (
                    f"{CHUNK}:"
                    + hashlib.sha256(
                        json.dumps([digest, folder, name, index, tries]).encode()
                    ).hexdigest()[:32]
                )
                self.rooms.send(link_id, CHUNK, body, message_id=message_id)
        except room_links.LinkError as exc:
            if exc.code == "not_linked":
                logger.info(
                    "Linked Rooms stopped carrying room files to Link %s: it ended", link_id
                )
                with self.store.update() as kept:
                    kept["out"].pop(link_id, None)
            else:
                logger.info(
                    "Linked Rooms will carry %s to Link %s later (%s)", due, link_id, exc.code
                )
                if index == 0:
                    # Nothing went (the mailbox or the network is down): that isn't one of its tries, and it
                    # goes again next pass, as a room's pages do. The same try's ids go next time.
                    with self.store.update() as kept:
                        kept_entry = kept["out"].get(link_id, {}).get(due)
                        if kept_entry is not None and kept_entry["tries"] == tries:
                            kept_entry.update(tries=entry["tries"], at=entry["at"])
            return None
        return len(data)

    def _drop(self, link_id: str, key: str) -> None:
        with self.store.update() as kept:
            kept["out"].get(link_id, {}).pop(key, None)

    def on_got(self, received: room_links.Received) -> None:
        """A member has a whole file: it isn't sent to that Link again."""
        body = received.body if isinstance(received.body, dict) else {}
        if (
            body.get("v") != VERSION
            or not isinstance(body.get("folder"), str)
            or not isinstance(body.get("name"), str)
        ):
            logger.info(
                "Linked Rooms dropped a room.file_got from Link %s that isn't one", received.link_id
            )
            return
        key = f"{body['folder']}/{body['name']}"
        with self.store.update() as state:
            entry = state["out"].get(received.link_id, {}).get(key)
            # Only for bytes it was sent: an answer before any went says nothing.
            if (
                entry is not None
                and entry.get("sha") is not None
                and entry["sha"] == body.get("sha")
            ):
                entry["done"] = True


def _owed(draft: dict[str, Any], link_id: str) -> bool:
    """Whether a room still owes ``link_id`` its files: one of its people's agents is in it, as for its
    pages (room_copies._receiving), and in a room that ended even once its copy has the end, since the
    last files can come after the last page."""
    receiving = room_copies._receiving(
        {
            **draft,
            "copies": {
                link: {key: value for key, value in copy.items() if key != "done"}
                for link, copy in (draft.get("copies") or {}).items()
            },
        }
    )
    return link_id in receiving


def _rooms_of(entry: dict[str, Any]) -> list[str]:
    rooms = entry.get("rooms")
    return list(rooms) if isinstance(rooms, list) and rooms else [entry["room"]]
