"""Receive and persist room copies from their home's Link."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from . import room_links
from .copies_protocol import COPIED, OUT_REASONS, VERSION, _page_from
from .copies_store import _POSTS_TABLE, _TABLE, _create, _db_lock, _held, _marked

logger = logging.getLogger(__name__)


class Receiver:
    def __init__(self, rooms: Any, hermes: Any, path: Path, tell_once: Callable[..., None]) -> None:
        self.rooms = rooms
        self.hermes = hermes
        self.path = path
        self._tell_once = tell_once

    def on_out(self, received: room_links.Received) -> None:
        """Who's out of a room this installation's agents are in, from its home: kept on the invite, for who's
        who (room_invites.people) and the copy (copies). Only members the invite names; its own agents' are
        its own to know (their invite's ``gone``)."""
        body = received.body
        if (
            not isinstance(body, dict)
            or set(body) != {"v", "room_id", "out"}
            or type(body["v"]) is not int
            or body["v"] != VERSION
            or not isinstance(body["room_id"], str)
            or not body["room_id"]
            or not isinstance(body["out"], dict)
            or not all(
                isinstance(key, str) and isinstance(value, str) and value in OUT_REASONS
                for key, value in body["out"].items()
            )
        ):
            logger.info(
                "Linked Rooms dropped a room.out from Link %s that isn't one", received.link_id
            )
            return
        key = f"{received.link_id}/{body['room_id']}"
        with self.rooms.store.update() as state:
            invite = state["invites"].get(key)
            if invite is None or invite["started_at"] is None:
                logger.info(
                    "Linked Rooms dropped a room.out from Link %s for a room it isn't in",
                    received.link_id,
                )
                return
            named = {member.get("member_id") for member in invite.get("members") or ()}
            invite["others_out"] = {
                member_id: reason
                for member_id, reason in sorted(body["out"].items())
                if member_id in named
            }
            kept = dict(invite)
        # Marked on the copy too, so it keeps them once the invite is forgotten (a month after the room ended).
        try:
            with _db_lock, closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute(_TABLE)
                row = conn.execute(
                    "SELECT members_json FROM conduit_room_copies WHERE room_id=? AND link=?",
                    (body["room_id"], received.link_id),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE conduit_room_copies SET members_json=? WHERE room_id=? AND link=?",
                        (
                            json.dumps(_marked(json.loads(row[0]), kept)),
                            body["room_id"],
                            received.link_id,
                        ),
                    )
        except (sqlite3.Error, ValueError, TypeError) as exc:
            logger.info(
                "Linked Rooms couldn't mark who's out on its copy of room %s (%s)",
                body["room_id"],
                type(exc).__name__,
            )

    def on_page(self, received: room_links.Received) -> None:
        """A page of a room this installation's agents are in, kept, and answered with what the copy holds."""
        body = _page_from(received.body)
        key = f"{received.link_id}/{body['room_id']}" if body is not None else None
        invite = self.rooms.store.read()["invites"].get(key) if key is not None else None
        if (
            body is None
            or invite is None
            or invite["started_at"] is None
            or body["page"]["authority"].get("gateway_id") != invite["authority_gateway_id"]
        ):
            logger.info(
                "Linked Rooms dropped a room.page from Link %s that isn't one for a room it's in",
                received.link_id,
            )
            return
        if not self.hermes.keeps_copies():
            self._tell_once(
                "copies",
                "Linked Rooms can't keep copies of rooms other people host: this Hermes has "
                "no gateway.hosted_room_replicas.ingest_page",
            )
            return
        room_id = body["room_id"]
        with _db_lock:
            _create(self.path)
            try:
                # Who posted what goes first, so a page whose events are kept is never without it: a page that
                # failed after them and comes again may find nothing left to ingest.
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute(_POSTS_TABLE)
                    conn.executemany(
                        "INSERT OR REPLACE INTO conduit_room_copy_posts VALUES (?, ?, ?)",
                        [(room_id, each["event_id"], each["by"]) for each in body.get("posts", ())],
                    )
                result = self.hermes.ingest_page(
                    self.path,
                    room_id=room_id,
                    room_name=body["name"],
                    members=body["members"],
                    page=body["page"],
                )
                seq = int(result["stored_seq"])
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute(_TABLE)
                    conn.execute(
                        "INSERT OR REPLACE INTO conduit_room_copies VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            room_id,
                            received.link_id,
                            invite["from"],
                            json.dumps(_marked(body["members"], invite)),
                            json.dumps(body["state"]),
                            float(self.rooms.clock()),
                        ),
                    )
            except self.hermes.replica_error as exc:
                logger.info("Linked Rooms' copy of room %s didn't take a page (%s)", room_id, exc)
                seq = _held(self.path, room_id)
            except Exception as exc:
                logger.warning(
                    "Linked Rooms couldn't keep a page of room %s (%s)", room_id, type(exc).__name__
                )
                return
        files = getattr(self.rooms, "files", None)
        if files is not None:
            try:
                # The upload folders its home's messages name are that home's (room_files_link.Files.claim).
                files.claim(
                    received.link_id,
                    body["page"].get("events"),
                    [each["event_id"] for each in body.get("posts", ())],
                )
            except Exception as exc:
                self._tell_once(
                    f"claim:{room_id}",
                    "Linked Rooms couldn't note room %s's upload folders (%s)",
                    room_id,
                    type(exc).__name__,
                )
        epoch = body["page"]["authority"].get("epoch")
        if type(epoch) is int and epoch > invite["authority_epoch"]:
            # Hermes moved the room into its gateway's store (a page at a later epoch is one Hermes took above,
            # which refuses an older one): the turns it sends carry the new epoch now.
            self.rooms.follow_epoch(key, epoch)
        try:
            self.rooms.send(
                received.link_id,
                COPIED,
                {"v": VERSION, "room_id": room_id, "seq": seq},
                message_id=f"{COPIED}:"
                + hashlib.sha256(received.message_id.encode("utf-8")).hexdigest()[:32],
            )
        except room_links.LinkError as exc:
            logger.info(
                "Linked Rooms couldn't answer room %s's page (%s); its home sends it again",
                room_id,
                exc.code,
            )
