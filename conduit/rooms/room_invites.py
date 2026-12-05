"""Coordinate rooms hosted across Links and keep their invitations durable."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid as uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..chats import session_titles
from ..notifications import client
from ..notifications.events import event_id, push_event
from . import (
    invite_drafts,
    invite_guest,
    invite_people,
    invite_receive,
    invite_views,
    room_copies,
    room_files_link,
    room_join,
    room_links,
    room_looks,
    room_own_bots,
    room_posts,
    room_start,
    room_work_news,
)
from .invite_renewals import GRANT as GRANT
from .invite_renewals import RENEW_S as RENEW_S
from .invite_renewals import RETRY_S as RETRY_S
from .invite_renewals import Renewals
from .invite_starts import START as START
from .invite_starts import START_TRIES as START_TRIES
from .invite_starts import Starts, end
from .invite_starts import peer_id as peer_id
from .invite_state import KEPT_S as KEPT_S
from .invite_state import LASTS_S as LASTS_S
from .invite_state import (
    _cancel,
    _forget_old,
)
from .invite_state import _queue as _queue
from .invite_views import _PROFILE_MARKERS as _PROFILE_MARKERS
from .invite_words import ANSWER as ANSWER
from .invite_words import ENDED as ENDED
from .invite_words import INVITE as INVITE
from .invite_words import LEAVE as LEAVE
from .invite_words import MAX_DRAFTS as MAX_DRAFTS
from .invite_words import MAX_INVITES as MAX_INVITES
from .invite_words import PERSON as PERSON
from .invite_words import PERSON_MAX as PERSON_MAX
from .invite_words import people_key as people_key
from .invite_words import slots as slots
from .room_membership import MAX_AGENTS as MAX_AGENTS
from .room_membership import (
    RESERVED,
)
from .room_membership import VERSION as VERSION
from .room_membership import RoomsError as RoomsError
from .room_membership import _handle as _handle
from .room_membership import _label as _label
from .room_membership import _person_from as _person_from
from .room_state import DIRECTORY as DIRECTORY
from .room_state import FILE_NAME as FILE_NAME
from .room_state import Store as Store

logger = logging.getLogger(__name__)


# "Just me": a person in a room without agents of theirs, who reads its pages and posts in it. From the guest,
# {in: true} joins while the room waits and {in: false} leaves it once started; from the home, {in: false,
# reason} says it ended for them. Only sent to a home whose link.hello names it: an older one drops it.

KINDS = (
    INVITE,
    ANSWER,
    START,
    GRANT,
    LEAVE,
    ENDED,
    PERSON,
    *room_copies.KINDS,
    *room_posts.KINDS,
    *room_looks.KINDS,
    *room_files_link.KINDS,
    *room_work_news.KINDS,
    *room_own_bots.KINDS,
)


IDLE_S = 2

MAX_BACKOFF_S = 300

TAG_RESERVED = RESERVED | {"default", "hermes"}


class Rooms:
    """The rooms over Links of the installation at ``root``: ``send`` is Links.send, ``link(link_id)`` the Link
    as Links.get shows it, ``profile_home(profile)`` a profile's home, ``joiner`` the member's Hermes calls
    (room_join.Joiner), ``starter`` the home's (room_start.Starter), ``notify(invite)`` what tells the phone
    about a new invite (notify_invite), ``copier`` Hermes' calls for the rooms' copies (room_copies.Hermes) and
    ``poster`` those for posts in them (room_posts.Hermes)."""

    def __init__(
        self,
        root: Any,
        *,
        send: Callable[..., Any] | None = None,
        link: Callable[[str], dict | None] | None = None,
        clock: Callable[[], float] = time.time,
        profile_home: Callable[[str], Path] | None = None,
        joiner: Any = None,
        starter: Any = None,
        notify: Callable[[dict], None] | None = None,
        copier: Any = None,
        poster: Any = None,
    ) -> None:
        self.root = Path(root)
        self.store = Store(self.root)
        if send is None or link is None:
            links = room_links.Links(self.root)
            send = send if send is not None else links.send
            link = link if link is not None else links.get
        self.send = send
        self.link = link
        self.clock = clock
        self.profile_home = profile_home if profile_home is not None else self._profile_home
        self.joiner = joiner
        self.starter = starter
        self.notify = notify if notify is not None else notify_invite
        self._told: set[str] = set()
        self._starts = Starts(self.store, self.clock, lambda: self.starter, self._tell_once)
        self._renewals = Renewals(
            self.store,
            self.clock,
            lambda link_id: self.link(link_id),
            lambda: self.joiner,
            self._leave,
            self._tell_once,
        )
        self.copies = room_copies.Copies(self, hermes=copier)
        self.posts = room_posts.Posts(self, hermes=poster)
        self.looks = room_looks.Looks(self)
        self.files = room_files_link.Files(self)
        self.news = room_work_news.News(self, clock=clock)
        self.own_bots = room_own_bots.OwnBots(self, clock=clock)
        self._notes: Any = None

    # --- The home's drafts ---------------------------------------------------------

    def draft(
        self, name: Any, agents: Any, links: Any, *, where: Any, bring: Any = None
    ) -> dict[str, Any]:
        return invite_drafts.draft(self, name, agents, links, where=where, bring=bring)

    def drafts(self) -> dict[str, Any]:
        return invite_drafts.drafts(self)

    def start(self, room_id: Any) -> dict[str, Any]:
        return invite_drafts.start(self, room_id)

    def withdraw(self, room_id: Any) -> dict[str, Any]:
        return invite_drafts.withdraw(self, room_id)

    def remove(self, room_id: Any, member: Any) -> dict[str, Any]:
        return invite_drafts.remove(self, room_id, member)

    def disbanded(self, room_id: Any) -> None:
        invite_drafts.disbanded(self, room_id)

    # --- Invites to this installation ----------------------------------------------------

    def invites(self) -> list[dict[str, Any]]:
        return invite_guest.invites(self)

    def answer(
        self, link_id: Any, room_id: Any, agents: Any, just_me: Any = False
    ) -> dict[str, Any]:
        return invite_guest.answer(self, link_id, room_id, agents, just_me)

    def remove_invite(self, link_id: Any, room_id: Any) -> dict[str, Any]:
        return invite_guest.remove_invite(self, link_id, room_id)

    def leave(self, link_id: Any, room_id: Any, profiles: Any = None) -> dict[str, Any]:
        return invite_guest.leave(self, link_id, room_id, profiles)

    # --- Envelopes ------------------------------------------------------------------------

    def handle(self, received: room_links.Received) -> None:
        """An envelope from a Link, as the Link's loop hands it over."""
        handler = {
            INVITE: self.on_invite,
            ANSWER: self.on_answer,
            START: self.on_start,
            GRANT: self.on_grant,
            LEAVE: self.on_leave,
            ENDED: self.on_ended,
            PERSON: self.on_person,
            room_copies.PAGE: self.copies.on_page,
            room_copies.COPIED: self.copies.on_copied,
            room_copies.OUT: self.copies.on_out,
            room_posts.POST: self.posts.on_post,
            room_posts.POSTED: self.posts.on_posted,
            room_looks.LOOKS: self.looks.on_looks,
            room_files_link.CHUNK: self.files.on_chunk,
            room_files_link.GOT: self.files.on_got,
            room_work_news.NEWS: self.news.on_news,
            room_own_bots.BOTS: self.own_bots.on_bots,
            room_own_bots.BRING: self.own_bots.on_bring,
        }.get(received.kind)
        if handler is not None:
            handler(received)

    def on_invite(self, received: room_links.Received) -> None:
        invite_receive.on_invite(self, received)

    def on_answer(self, received: room_links.Received) -> None:
        invite_receive.on_answer(self, received)

    def on_person(self, received: room_links.Received) -> None:
        invite_receive.on_person(self, received)

    def on_start(self, received: room_links.Received) -> None:
        invite_receive.on_start(self, received)

    def on_grant(self, received: room_links.Received) -> None:
        invite_receive.on_grant(self, received)

    def on_leave(self, received: room_links.Received) -> None:
        invite_receive.on_leave(self, received)

    def on_ended(self, received: room_links.Received) -> None:
        invite_receive.on_ended(self, received)

    # --- The start ---------------------------------------------------------------------------

    def _follow_gateway(self) -> None:
        self._starts.follow_gateway()

    def follow_epoch(self, key: str, epoch: int) -> None:
        self._renewals.follow_epoch(key, epoch)

    def _leave(self, link_id: str, agent: dict[str, Any]) -> None:
        if not agent.get("grant"):
            return
        try:
            self.joiner.leave(link_id, agent["grant"])
        except Exception as exc:
            logger.warning(
                "Linked Rooms couldn't undo an agent's join over Link %s (%s)",
                link_id,
                type(exc).__name__,
            )

    def _tell_once(self, key: str, message: str, *args: Any) -> None:
        if key not in self._told:
            self._told.add(key)
            logger.info(message, *args)

    # --- The outbox ------------------------------------------------------------------------

    def flush(self) -> None:
        """Sends the envelopes still to go. One the mailbox didn't take stays for a later pass, until it
        would have run out there; one for a Link that ended goes."""
        now = int(self.clock())
        for item in self.store.read()["outbox"]:
            gone = item["until"] <= now
            if not gone:
                try:
                    self.send(item["link"], item["kind"], item["body"], message_id=item["id"])
                except room_links.LinkError as exc:
                    if exc.code != "not_linked":
                        logger.info(
                            "Linked Rooms will send a %s over Link %s later (%s)",
                            item["kind"],
                            item["link"],
                            exc.code,
                        )
                        continue
                    gone = True
            if gone:
                logger.info(
                    "Linked Rooms dropped a %s for Link %s it couldn't send",
                    item["kind"],
                    item["link"],
                )
            with self.store.update() as state:
                state["outbox"] = [
                    other
                    for other in state["outbox"]
                    if (other["id"], other["link"]) != (item["id"], item["link"])
                ]

    def pass_once(self) -> None:
        """What the rooms loop does each time it looks: the envelopes still to go, this installation's agents'
        fresh grants, then the drafts ready to start and the route changes in started rooms, the started rooms'
        copies for the people in them (room_copies), and the notes on rooms elsewhere (room_chats). An installation
        that never had a room over a Link has nothing to look at, but where the dashboard runs in the gateway, the
        loop holds the drafts from the CLI from its first pass (room_start's claim)."""
        if self.starter is not None:
            self.starter.claim()
        # This Hermes' bots, to the other side of each own Link (room_own_bots): before any room is made.
        self.own_bots.pass_once()
        if not self.store.path.exists():
            return
        self.flush()
        self._settle()
        if self.joiner is not None:
            self._renewals.renew()
        if self.starter is not None:
            self._follow_gateway()
            self._starts.start_ready()
            # A room's start goes before its first page: a member's Hermes drops a page for a room it hasn't heard
            # started, and the home sends it again only after a minute without its answer (room_copies.WAIT_S).
            self.flush()
            self.copies.send_pages()
            # The files the pages' messages name, to the Links that got them (room_files_link).
            self.files.send_files()
        # How the started rooms' agents and people look, to the others in them (room_looks): after the starts
        # have gone, so a member's Hermes knows the room before its first looks arrive.
        self.flush()
        self.looks.send_looks()
        self.flush()
        # Work news for linked agents that came too soon after the last, once it may be posted (room_work_news).
        self.news.pass_once()
        # Notes in the private chats of the rooms elsewhere your agents only listen in (room_chats).
        self.notes.pass_once()
        # The room files other homes carried here age out (room_files_link).
        self.files.sweep()

    @property
    def notes(self) -> Any:
        if self._notes is None:
            from . import room_chats

            self._notes = room_chats.Notes(
                self.root, profile_home=self.profile_home, clock=self.clock
            )
        return self._notes

    def _settle(self) -> None:
        """What time has ended: a draft that lapsed ends and says so; a join whose room never started is
        undone once word of it can't come any more (its invite's time and the mailbox's hold); what ended a
        month ago is forgotten, with who the home posted for in it. Started rooms are kept until they end (left,
        removed, disbanded)."""
        now = int(self.clock())
        leaving, forgotten = [], []
        with self.store.update() as state:
            for room_id, draft in list(state["drafts"].items()):
                if draft["status"] == "waiting" and now >= draft["expires_at"]:
                    end(state, room_id, "lapsed", now)
                elif draft["status"] == "ended" and draft["ended_at"] + KEPT_S < now:
                    del state["drafts"][room_id]
                    forgotten.append(room_id)
            for invite in state["invites"].values():
                if invite["status"] == "joined" and now >= invite["expires_at"] + LASTS_S:
                    leaving.extend((invite["link"], agent) for agent in invite["joined"])
                    _cancel(invite, "lapsed", now)
            _forget_old(state, now)
        for link_id, agent in leaving:
            self._leave(link_id, agent)
        for room_id in forgotten:
            try:
                room_posts.forget(self.root, room_id)
            except (sqlite3.Error, OSError) as exc:
                logger.warning(
                    "Linked Rooms couldn't forget who posted in room %s (%s)",
                    room_id,
                    type(exc).__name__,
                )

    # --- Helpers -------------------------------------------------------------------------

    def _profile_home(self, profile: str) -> Path:
        return invite_views._profile_home(self, profile)

    def _profiles(self) -> list[str]:
        return invite_views._profiles(self)


def drafts(root: Any) -> list[dict[str, Any]]:
    """The installation's drafts as ``GET /rooms/drafts`` shows them, with no grant."""
    return _viewer(root).drafts()["drafts"]


def invites(root: Any) -> list[dict[str, Any]]:
    """The invites to the installation as the join card shows them, with no grant."""
    return _viewer(root).invites()


def people(root: Any, room_id: Any, strict: bool = False) -> dict[str, Any] | None:
    return invite_people.people(root, room_id, strict, store=Store)


INVITE_BODY = "Choose which of your agents join, or decline."


def notify_invite(invite: dict[str, Any]) -> None:
    """Tells the phone about a new invite through the relay (room.invite), with the pairing of this process'
    Hermes home: the profile the dashboard runs as. Never fails the Link's loop: the invite list shows it
    anyway, and a relay from before room invites isn't sent one (client.RELAY_GATED)."""
    try:
        sender = invite.get("from") or ""
        client.enqueue(
            push_event(
                "room.invite",
                identifier=event_id("room-invite", invite["link"], invite["room_id"]),
                profile="",
                title=f"{sender or 'Someone'} invited you to {invite['name']}",
                title_label="room.invite",
                body=INVITE_BODY,
                room={
                    "link": invite["link"],
                    "id": invite["room_id"],
                    "name": invite["name"],
                    "from": sender,
                },
            )
        )
    except Exception:
        logger.warning("Linked Rooms couldn't tell the phone about an invite", exc_info=True)


def disbanded(root: Any, room_id: Any) -> None:
    """What room_cleanup's guard calls once Hermes' disband_room returns on the installation at ``root`` (R8): the
    room ends in the rooms running for it in this process, if they are, and its word goes on a rooms loop's next
    pass."""
    rooms = _running.get(str(Path(root)))
    # Nothing is sent from here: the rooms loop sends what this queues.
    (rooms or Rooms(root, send=lambda *args, **kwargs: None, link=lambda link_id: None)).disbanded(
        room_id
    )


def _viewer(root: Any) -> Rooms:
    # Reads only: nothing is sent, no Link is looked at.
    return Rooms(root, send=lambda *args, **kwargs: None, link=lambda link_id: None)


def own_agent(root: Any, profile: str, handle: str | None = None) -> dict[str, Any]:
    """A profile's agent for a room, named as Conduit names it (AppState.createGroupRoom): ``handle`` if given,
    else its bot's mention tag, else the profile's (``hermes`` for the default one), and the bot's name, else
    the profile's."""
    home = Path(root) if profile == "default" else Path(root) / "profiles" / profile
    name = session_titles._given_name(home)
    tag, label = ("hermes", "Hermes") if profile == "default" else (profile, profile)
    return {
        "profile": profile,
        "handle": handle or _mention_tag(name) or tag,
        "display_name": name or label,
    }


def _mention_tag(name: str) -> str:
    """BotMentions.mentionTag's first form of a bot's name: lowercased, each run of anything but a-z, 0-9, _ and
    - made one hyphen, else those taken out; "" when neither is a tag."""
    lowered = name.strip().lower()
    for form in (
        re.sub(r"[^a-z0-9_-]+", "-", lowered).strip("-"),
        re.sub(r"[^a-z0-9_-]", "", lowered),
    ):
        if form and form[0] not in "_-" and form not in TAG_RESERVED:
            return form[:64]
    return ""


_running: dict[str, Rooms] = {}

_running_lock = threading.Lock()


def start(root: Any) -> Rooms:
    """Rooms over Links for the installation at ``root``, started in this process: the handlers for their
    envelopes on this copy of room_links, which run where its loop reads the inbox, and the rooms loop, which
    sends what's still to go and starts each draft that's ready whose room service runs in this process (R3).
    Again, the rooms already started."""
    key = str(Path(root))
    with _running_lock:
        rooms = _running.get(key)
        if rooms is not None:
            return rooms
        rooms = _running[key] = here(root)
        for kind in KINDS:
            room_links.handles(kind)(_on_envelope)
    threading.Thread(target=_loop, args=(rooms,), name="conduit-rooms", daemon=True).start()
    return rooms


def here(root: Any) -> Rooms:
    """Rooms over Links for the installation at ``root``, with this Hermes' own calls for its joins and starts:
    what the rooms loop runs, and what a command uses (its envelopes' handlers and the loop run only where
    ``start`` runs)."""
    return Rooms(root, joiner=room_join.Joiner(root), starter=room_start.Starter(root))


def _on_envelope(received: room_links.Received) -> None:
    rooms = _running.get(str(received.root)) if received.root is not None else None
    if rooms is None:
        logger.info(
            "Linked Rooms dropped a %s for an installation whose rooms aren't running here",
            received.kind,
        )
        return
    rooms.handle(received)


def _loop(rooms: Rooms, sleep: Callable[[float], None] = time.sleep) -> None:
    backoff = 0
    while True:
        try:
            rooms.pass_once()
            backoff = 0
            sleep(IDLE_S)
        except Exception as exc:
            backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
            logger.warning(
                "Linked Rooms couldn't look at its rooms (%s); trying again in %d s",
                getattr(exc, "code", type(exc).__name__),
                backoff,
            )
            sleep(backoff)
