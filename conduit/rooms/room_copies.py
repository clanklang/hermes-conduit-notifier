"""Copies of rooms over Links, for Linked Rooms (designs/cross-owner-agents, N6).

A room's log lives on its home. Every person whose agents are in it keeps a copy on their own Hermes, which their
Conduit reads, so nobody's phone talks to anyone else's server, and they keep what they had when they leave.

The home sends each of them the log a page at a time (room.page), with what the room is doing: whether it ended,
who's answering and how each linked agent's route is. One page waits for its answer (room.copied, the seq the copy
holds) before the next goes, and goes again after a minute without one, so a lost envelope only delays the copy.
The pages leave out one thing: the home's own agents' turn errors, which are Hermes' raw ones. Who left or was taken
out goes beside them, in a room.out of its own whenever that changes, since a member's Hermes otherwise knows it
only for its own agents (an older plugin drops it, and shows everyone as in, as before).

The person's Hermes takes a page only over the Link that invited it to the room, once it started, from the room's
own authority, and keeps it with Hermes' replica store (gateway/hosted_room_replicas.ingest_page), which refuses a
page with a gap or from an older epoch. It keeps it in ``conduit-rooms/copies.db``, owner only, never in Hermes'
own room database, with who it's from and the room's state in a table of the plugin's beside Hermes'. Hermes'
storage interface (its 2026-11-18 canary on) keeps a replica only in a store's ``shared-state.db``, so there the file
is ``conduit-rooms/copies/shared-state.db``, a store of its own, and a ``copies.db`` an older Hermes kept moves
there on first use (``path``).

Hermes' calls come in through ``Hermes``. Nothing here imports Hermes at module level, so the tests give it a
fake, and a Hermes without the log reader or the replica store sends or keeps no copies, with one log line.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import sqlite3
import threading
from typing import Any

from ... import hermes_store  # ty: ignore[import-not-found]
from . import room_links, room_posts
from .copies_protocol import COPIED as COPIED
from .copies_protocol import ENDED as ENDED
from .copies_protocol import KINDS as KINDS
from .copies_protocol import OUT as OUT
from .copies_protocol import OUT_MARK as OUT_MARK
from .copies_protocol import OUT_REASONS as OUT_REASONS
from .copies_protocol import PAGE as PAGE
from .copies_protocol import VERSION as VERSION
from .copies_protocol import YOURS as YOURS
from .copies_protocol import _copy_of as _copy_of
from .copies_protocol import _digest, _out_of, _pair, _shown_members
from .copies_protocol import _receiving as _receiving
from .copies_protocol import just_me as just_me
from .copies_protocol import out_of_invite as out_of_invite
from .copies_receive import Receiver
from .copies_store import FILE_NAME as FILE_NAME
from .copies_store import MAX_LOG_LIMIT as MAX_LOG_LIMIT
from .copies_store import STORE_DIRECTORY as STORE_DIRECTORY
from .copies_store import CopiesError as CopiesError
from .copies_store import copies as copies
from .copies_store import copy as copy
from .copies_store import forget as forget
from .copies_store import log as log
from .copies_store import path as path

logger = logging.getLogger(__name__)

# Who's out goes again this often while it's the same: under the mailbox's 7-day hold, so a guest that was off
# past it still hears.
OUT_AGAIN_S = 6 * 24 * 3600

# A page: Hermes' read_events limit, and a JSON body that fits an envelope sealed (room_envelope.MAX_BYTES, 256 KB).
PAGE_EVENTS = 500

PAGE_BYTES = 160_000

# How long a page waits for its answer before it goes again.
WAIT_S = 60

_OMITTED = {"omitted": True}


class Hermes:
    """Hermes' calls for copies: the home's log reader (gateway/hosted_rooms.read_events) and the member's replica
    store (gateway/hosted_room_replicas.ingest_page and its ReplicaError)."""

    def __init__(self) -> None:
        self._calls: dict[str, Any] | None = None

    def reads_logs(self) -> bool:
        return self._load()["read_events"] is not None

    def keeps_copies(self) -> bool:
        return self._load()["ingest_page"] is not None and self._load()["ReplicaError"] is not None

    def read_events(self, target: Any, **fields: Any) -> dict[str, Any]:
        """A room's log: ``target`` is the home's room service, read from its own store, or the room
        database's path (room_reading)."""
        return hermes_store.service_call(self._load()["read_events"], target, **fields)

    def ingest_page(self, db_path: Any, **fields: Any) -> dict[str, Any]:
        return hermes_store.room_call(self._load()["ingest_page"], db_path, **fields)

    @property
    def replica_error(self) -> type:
        return self._load()["ReplicaError"]

    def _load(self) -> dict[str, Any]:
        if self._calls is None:
            calls: dict[str, Any] = {}
            for module_name, names in (
                ("gateway.hosted_rooms", ("read_events",)),
                ("gateway.hosted_room_replicas", ("ingest_page", "ReplicaError")),
            ):
                try:
                    module = importlib.import_module(module_name)
                except ImportError:
                    module = None
                calls.update((name, getattr(module, name, None)) for name in names)
            self._calls = calls
        return self._calls


class Copies:
    """The copies of the installation whose rooms over Links are ``rooms`` (room_invites.Rooms): its store, its
    Links' send, its clock and its starter, which finds a started room's service."""

    def __init__(self, rooms: Any, *, hermes: Any = None) -> None:
        self.rooms = rooms
        self.hermes = hermes if hermes is not None else Hermes()
        self.path = path(rooms.root)
        self._told: set[str] = set()
        self._told_lock = threading.Lock()
        self._receiver = Receiver(self.rooms, self.hermes, self.path, self._tell_once)

    # --- The home's pages ------------------------------------------------------------------

    def send_pages(self) -> None:
        """What the rooms loop does each pass on the home: a page to each person whose copy is behind the log or
        the room's state, when none is waiting for its answer."""
        stored = self.rooms.store.read()
        drafts = stored["drafts"]
        for room_id, draft in sorted(drafts.items()):
            # Not before its start reaches the Link (a start the mailbox didn't take yet waits in the outbox):
            # a page ahead of it is dropped there, and sent again only after WAIT_S.
            starting = {
                item["link"] for item in stored["outbox"] if item["id"] == f"room.start:{room_id}"
            }
            due = [link_id for link_id in _receiving(draft) if link_id not in starting]
            if not due:
                continue
            if not self.hermes.reads_logs():
                self._tell_once(
                    "logs",
                    "Linked Rooms can't send copies of its rooms: this Hermes has no "
                    "gateway.hosted_rooms.read_events",
                )
                return
            try:
                found = self.rooms.starter.find(draft.get("started_in") or draft["where"])
            except Exception:
                continue
            state = self._state(found, room_id, draft)
            for link_id in due:
                self._send_out(room_id, draft, link_id)
                self._send(room_id, draft, link_id, found, state)

    def _send_out(self, room_id: str, draft: dict[str, Any], link_id: str) -> None:
        """Who's out of the room, to a Link whose copy wasn't told since it changed. Sent before the page that
        follows the change, so a copy never shows the page's events with the member still in."""
        out = _out_of(draft)
        digest = _digest(out)
        told = _copy_of(draft, link_id).get("out")
        now = self.rooms.clock()
        # Told already, and not so long ago that its envelope could have run out at the mailbox unread (a guest
        # off longer than its hold): one goes again before that, so it's never lost.
        if told == digest and now - _copy_of(draft, link_id).get("out_at", now) < OUT_AGAIN_S:
            return
        if not out and told is None:
            return  # nobody's out, and nobody was: nothing to tell
        try:
            self.rooms.send(
                link_id,
                OUT,
                {"v": VERSION, "room_id": room_id, "out": out},
                message_id=f"{OUT}:"
                + hashlib.sha256(
                    json.dumps([room_id, digest, int(now // OUT_AGAIN_S)]).encode("utf-8")
                ).hexdigest()[:32],
            )
        except room_links.LinkError as exc:
            logger.info(
                "Linked Rooms will tell Link %s who's out of room %s later (%s)",
                link_id,
                room_id,
                exc.code,
            )
            return
        with self.rooms.store.update() as stored:
            kept = stored["drafts"].get(room_id)
            if kept is not None and link_id in kept["links"]:
                _copy_of(kept, link_id, keep=True).update(out=digest, out_at=now)

    def _state(self, found: Any, room_id: str, draft: dict[str, Any]) -> dict[str, Any]:
        """What the room is doing, as everyone in it may see it: never its pending actions, the home's own
        approvals."""
        ended = draft["reason"] if draft["status"] == "ended" and draft["reason"] in ENDED else None
        state = {"ended": ended, "working": False, "activity": [], "routes": []}
        if ended is not None:
            return state
        try:
            status = found.service.status(room_id)
        except Exception:
            return state
        if not isinstance(status, dict):
            return state
        state["working"] = status.get("working") is True
        state["activity"] = [
            {"member_id": each["member_id"], "status": each["status"]}
            for each in status.get("member_activity") or ()
            if _pair(each)
        ]
        state["routes"] = [
            {"member_id": each["member_id"], "status": each["status"]}
            for each in status.get("peer_routes") or ()
            if _pair(each)
        ]
        return state

    def _send(
        self, room_id: str, draft: dict[str, Any], link_id: str, found: Any, state: dict[str, Any]
    ) -> None:
        copy = _copy_of(draft, link_id)
        now = self.rooms.clock()
        sent = copy["sent"]
        if sent is not None and now - sent["at"] < WAIT_S:
            return
        try:
            page = self.hermes.read_events(
                found.service,
                room_id=room_id,
                since_seq=copy["acked"],
                limit=PAGE_EVENTS,
                include_disbanded=True,
            )
        except Exception as exc:
            self._tell_once(
                f"read:{room_id}",
                "Linked Rooms couldn't read room %s's log for its copies (%s)",
                room_id,
                type(exc).__name__,
            )
            return
        # The room's authority counts as its state: a room Hermes moved while nothing went on in it still sends
        # a page, from which guests take its later epoch before their agents' next turn (on_page).
        authority = page.get("authority")
        if not isinstance(authority, dict):
            authority = {}
        digest = _digest(
            {**state, "authority": [authority.get("gateway_id"), authority.get("epoch")]}
        )
        if not page.get("events") and digest == copy["state"]:
            if draft["status"] == "ended" and not copy.get("done"):
                with self.rooms.store.update() as stored:
                    kept = stored["drafts"].get(room_id)
                    if kept is not None:
                        _copy_of(kept, link_id, keep=True)["done"] = True
            return
        own = {member["member_id"] for member in draft["members"] if member["link"] is None}
        try:
            posted = room_posts.by_event(
                self.rooms.root,
                room_id,
                [
                    event.get("event_id")
                    for event in page.get("events") or ()
                    if isinstance(event, dict)
                    and event.get("kind") == "message.user"
                    and isinstance(event.get("event_id"), str)
                ],
            )
        except (sqlite3.Error, OSError) as exc:
            # Held for a later pass, so no page goes without who posted what.
            self._tell_once(
                f"posts:{room_id}",
                "Linked Rooms can't send room %s's copy: who posted in it can't be read (%s)",
                room_id,
                type(exc).__name__,
            )
            return
        posts = {
            event_id: None
            if link == link_id
            else room_posts.poster(draft["links"].get(link, {}).get("name"))
            for event_id, link in posted.items()
        }
        body = self._fitted(
            {
                "v": VERSION,
                "room_id": room_id,
                "name": draft["name"],
                "members": _shown_members(draft),
                "page": page,
                "state": state,
            },
            own,
            posts,
        )
        if body is None:
            self._tell_once(
                f"fit:{room_id}",
                "Linked Rooms can't send room %s's copy: its page doesn't fit an "
                "envelope even with one event and no payload",
                room_id,
            )
            return
        events = body["page"]["events"]
        to = events[-1]["seq"] if events else copy["acked"]
        tries = (
            sent["tries"] + 1
            if sent is not None and (sent["to"], sent["digest"]) == (to, digest)
            else 1
        )
        message_id = (
            f"{PAGE}:"
            + hashlib.sha256(
                json.dumps([room_id, copy["acked"], to, digest, tries]).encode("utf-8")
            ).hexdigest()[:32]
        )
        # Kept before it goes: its answer can come before the send returns.
        waiting = {"to": to, "digest": digest, "at": now, "tries": tries}
        with self.rooms.store.update() as stored:
            kept = stored["drafts"].get(room_id)
            if kept is None or _copy_of(kept, link_id)["sent"] != sent:
                return  # gone, or its answer came while this page was read
            _copy_of(kept, link_id, keep=True)["sent"] = waiting
        # The room files its messages name go after it (room_files_link).
        files = getattr(self.rooms, "files", None)
        if files is not None:
            try:
                # Only what the home's own people sent: a linked person's post naming a path carries nothing.
                # From the events as Hermes gave them: one too big for a page goes without its payload.
                whole = {
                    event.get("event_id"): event
                    for event in page.get("events") or ()
                    if isinstance(event, dict)
                }
                files.note(
                    room_id,
                    link_id,
                    [
                        whole.get(event.get("event_id"), event)
                        for event in events
                        if isinstance(event, dict) and event.get("event_id") not in posts
                    ],
                )
            except Exception as exc:
                self._tell_once(
                    f"files:{room_id}",
                    "Linked Rooms couldn't note room %s's files (%s)",
                    room_id,
                    type(exc).__name__,
                )
        try:
            self.rooms.send(link_id, PAGE, body, message_id=message_id)
        except room_links.LinkError as exc:
            gone = exc.code == "not_linked"
            if gone:
                logger.info(
                    "Linked Rooms stopped sending room %s's copy: Link %s ended", room_id, link_id
                )
            else:
                logger.info(
                    "Linked Rooms will send room %s's copy over Link %s later (%s)",
                    room_id,
                    link_id,
                    exc.code,
                )
            with self.rooms.store.update() as stored:
                kept = stored["drafts"].get(room_id)
                copy = (kept.get("copies") or {}).get(link_id) if kept is not None else None
                if copy is not None and copy["sent"] == waiting:
                    # Due again now, under the next try's id: the mailbox may have taken this one.
                    copy["sent"] = {**waiting, "at": now - WAIT_S}
                    if gone:
                        copy["gone"] = True

    @staticmethod
    def _fitted(
        body: dict[str, Any], own: set[str], posts: dict[str, str | None] | None = None
    ) -> dict[str, Any] | None:
        """The page as it goes: without the home's own agents' turn errors, and as many of its events as fit
        PAGE_BYTES, with who wrote those of them the plugin posted (``posts``: their name, or None for the copy's
        own person); one that fits no page goes without its payload, so the copy has no gap. None when even
        that doesn't fit."""
        page = body["page"]
        events = [_kept_event(event, own) for event in page.get("events") or ()]
        authors = posts or {}

        def built(count: int) -> dict[str, Any]:
            shown = events[:count]
            cursor = shown[-1]["seq"] if shown else page.get("cursor", 0)
            built_body = {
                **body,
                "page": {
                    **page,
                    "events": shown,
                    "cursor": cursor,
                    "has_more": cursor < page.get("latest_seq", cursor),
                },
            }
            shown_posts = [
                {"event_id": event["event_id"], "by": authors[event["event_id"]]}
                for event in shown
                if isinstance(event, dict) and event.get("event_id") in authors
            ]
            if shown_posts:
                built_body["posts"] = shown_posts
            return built_body

        def fits(count: int) -> bool:
            # As room_envelope.seal encodes it.
            return (
                len(
                    json.dumps(built(count), separators=(",", ":"), ensure_ascii=False).encode(
                        "utf-8"
                    )
                )
                <= PAGE_BYTES
            )

        if fits(len(events)):
            return built(len(events))
        low, high = 0, len(events)
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if fits(middle) else (low, middle - 1)
        if low == 0 and events:
            events[0] = {**events[0], "payload": dict(_OMITTED)}
            low = 1
        return built(low) if fits(low) else None

    def on_copied(self, received: room_links.Received) -> None:
        """A copy's answer: what it holds, from the Link a page went to. A page it took clears the wait, and one
        it refused (a gap) has the next page start where the copy is."""
        body = received.body
        if (
            not isinstance(body, dict)
            or set(body) != {"v", "room_id", "seq"}
            or body["v"] != VERSION
            or not isinstance(body["room_id"], str)
            or type(body["seq"]) is not int
            or body["seq"] < 0
        ):
            logger.info(
                "Linked Rooms dropped a room.copied from Link %s that isn't one", received.link_id
            )
            return
        with self.rooms.store.update() as state:
            draft = state["drafts"].get(body["room_id"])
            copy = (draft.get("copies") or {}).get(received.link_id) if draft is not None else None
            if copy is None:
                logger.info(
                    "Linked Rooms dropped a room.copied from Link %s for a room it has no copy of",
                    received.link_id,
                )
                return
            sent = copy["sent"]
            if body["seq"] > max(copy["acked"], sent["to"] if sent is not None else 0):
                logger.info(
                    "Linked Rooms dropped a room.copied from Link %s for more of room %s than it sent",
                    received.link_id,
                    body["room_id"],
                )
                return
            copy["acked"] = body["seq"]
            if sent is not None and body["seq"] >= sent["to"]:
                copy["state"] = sent["digest"]
            copy["sent"] = None

    def on_out(self, received: room_links.Received) -> None:
        self._receiver.on_out(received)

    def on_page(self, received: room_links.Received) -> None:
        self._receiver.on_page(received)

    def _tell_once(self, key: str, message: str, *args: Any) -> None:
        with self._told_lock:
            if key in self._told:
                return
            self._told.add(key)
        logger.info(message, *args)


def _kept_event(event: Any, own: set[str]) -> Any:
    if (
        isinstance(event, dict)
        and event.get("kind") == "turn.failed"
        and isinstance(event.get("payload"), dict)
        and event["payload"].get("member_id") in own
    ):
        return {**event, "payload": {**event["payload"], "error": ""}}
    return event
