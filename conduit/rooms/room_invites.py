"""Rooms with other people's agents, over Links, for Linked Rooms (designs/cross-owner-agents, N5a and N5b).

A room whose agents live on more than one Hermes starts as a draft on its home, the Hermes that will host it:
its name, the creator's own agents, and the people invited by Link (room_links.py). Each person's Hermes is sent
a room.invite and shows it (the join card); its answer, a room.answer, brings the agents they chose, each with a
grant their own Hermes minted for its place in the room (room_join.py), or none, to decline. Once everyone has
answered, or the creator starts it anyway, the home creates the room with every member in its running room
service and puts each linked agent's route at the bridge (room_start.py), then tells each person, with a
room.start, that it started with their agents, or that it didn't and why.

While the room goes on, each person's Hermes mints its agents a fresh grant every 12 hours and sends it in a
room.grant, which the home puts in the agent's route, so no grant runs out mid-room. A person takes their agents
out with a room.leave, and the home takes one out, or ends the room when Hermes disbands it (room_cleanup.py), with
a room.ended: an agent that's out is cut off at the home and undone on its own Hermes.

Both sides keep what they need in ``conduit-rooms/rooms.json`` beside links.json, owner only, under a file lock:
the home's drafts, the invites this installation was sent, and the envelopes still to go, each with a message id
of its own, so one sent twice reaches the other side once. Grants travel only inside room.answer and room.grant
envelopes and this file, and are never logged or shown.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..chats import session_titles
from ..notifications import client
from ..notifications.events import event_id, push_event
from . import (
    room_bridge,
    room_choices,
    room_copies,
    room_files_link,
    room_identity,
    room_join,
    room_links,
    room_looks,
    room_own_bots,
    room_posts,
    room_start,
    room_work_news,
)
from .invite_locks import _answer_lock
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
    _ended,
    _forget_old,
    _gone,
    _invite_status,
    _just_me_can_start,
    _member,
    _members,
    _queue,
    _todo,
)
from .room_membership import (
    LABEL_MAX,
    MAX_LINKS,
    RESERVED,
    _answer_from,
    _ended_from,
    _grant_from,
    _handle,
    _invite_from,
    _label,
    _leave_from,
    _person_from,
    _room_name,
    _start_from,
    _where,
)
from .room_membership import MAX_AGENTS as MAX_AGENTS
from .room_membership import VERSION as VERSION
from .room_membership import RoomsError as RoomsError
from .room_state import DIRECTORY as DIRECTORY
from .room_state import FILE_NAME as FILE_NAME
from .room_state import Store as Store

logger = logging.getLogger(__name__)

INVITE, ANSWER = "room.invite", "room.answer"

LEAVE, ENDED = "room.leave", "room.ended"

# "Just me": a person in a room without agents of theirs, who reads its pages and posts in it. From the guest,
# {in: true} joins while the room waits and {in: false} leaves it once started; from the home, {in: false,
# reason} says it ended for them. Only sent to a home whose link.hello names it: an older one drops it.
PERSON = "room.person"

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

MAX_DRAFTS = 20

MAX_INVITES = 50

PERSON_MAX = room_links.NAME_MAX

IDLE_S = 2

MAX_BACKOFF_S = 300

TAG_RESERVED = RESERVED | {"default", "hermes"}


def slots(link_id: str, count: int) -> list[str]:
    """The member ids a Link's agents take in a room this Hermes hosts: never one of its profiles' (they start
    with ``l`` and a hex digest), and never another Link's."""
    return [f"{peer_id(link_id)}-{n}" for n in range(1, count + 1)]


def people_key(link_ids: Any = (), names: Any = ()) -> list[str]:
    """Who else is in a room, as the room choices remember it (decision 9): the Links, and the other people
    by name."""
    return sorted(
        {
            *(f"link:{link_id}" for link_id in link_ids),
            *(f"name:{name.casefold()}" for name in names),
        }
    )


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
        """A new room with the people of ``links``, waiting for their answers: ``agents`` are this
        installation's own, each ``{profile, handle, display_name}`` with its ``choices`` for the room if they
        aren't the last room's with the same people, and ``where`` the room service it starts in
        (room_start.where_from). ``bring`` names, by Link, the profiles of an own Link's Hermes that join by
        themselves (room_own_bots), each Link one of ``links``."""
        name = _room_name(name)
        where = _where(where)
        if (
            not isinstance(links, list)
            or not 1 <= len(links) <= MAX_LINKS
            or len(set(map(str, links))) != len(links)
        ):
            raise RoomsError("bad_links", f"Invite 1 to {MAX_LINKS} people, each once")
        own = self._agents(agents, minimum=1)
        bring = self._bring(bring, links)
        try:
            for agent in own:
                self.joiner.check(agent["profile"], joining=False)
        except room_join.JoinError as exc:
            raise RoomsError(exc.code, str(exc), exc.status) from None
        each = (MAX_AGENTS - len(own)) // len(links)
        if any(len(profiles) > each for profiles in bring.values()):
            raise RoomsError(
                "too_many",
                f"A room has up to {MAX_AGENTS} agents: bring at most {each} of each Hermes' bots",
                409,
            )
        if each < 1:
            raise RoomsError(
                "too_many",
                f"A room has up to {MAX_AGENTS} agents: with {len(own)} of yours, invite "
                f"at most {MAX_AGENTS - len(own)} people",
                409,
            )
        names = {}
        for link_id in links:
            shown = self.link(link_id) if room_links._is_id(link_id) else None
            if shown is None or shown.get("status") != "linked":
                raise RoomsError(
                    "not_linked", "This Hermes isn't linked with one of them (yet)", 404
                )
            names[link_id] = shown["name"]
        supported = self.starter.supported() if self.starter is not None else "no starter"
        if supported is not None:
            raise RoomsError(
                "unsupported", "This Hermes can't host rooms with linked people; update Hermes", 501
            )
        installation = self.starter.installation()
        now = int(self.clock())
        room_id = f"conduit-{uuid.uuid4()}"
        people = people_key(links)
        for agent in own:
            self._choose(agent["profile"], room_id, agent.pop("choices", None), people)
        with self.store.update() as state:
            if (
                sum(1 for draft in state["drafts"].values() if draft["status"] == "waiting")
                >= MAX_DRAFTS
            ):
                raise RoomsError(
                    "too_many_drafts", f"{MAX_DRAFTS} rooms are already waiting for answers", 409
                )
            state["drafts"][room_id] = {
                "name": name,
                "created_at": now,
                "expires_at": now + LASTS_S,
                "status": "waiting",
                "start_now": False,
                "where": where,
                "home_install_id": installation,
                "own": own,
                "links": {
                    link_id: {
                        "name": names[link_id],
                        "slots": slots(link_id, each),
                        "status": "waiting",
                        "join": [],
                        "answered_at": None,
                    }
                    for link_id in links
                },
                "members": None,
                "routes": {},
                "started_at": None,
                "ended_at": None,
                "reason": None,
                "attempts": 0,
            }
            for link_id in links:
                body = {
                    "v": VERSION,
                    "room_id": room_id,
                    "name": name,
                    "home_install_id": installation,
                    "authority_gateway_id": installation,
                    "authority_epoch": 1,
                    "people": [names[other] for other in links if other != link_id],
                    "agents": [
                        {"handle": agent["handle"], "display_name": agent["display_name"]}
                        for agent in own
                    ],
                    "slots": slots(link_id, each),
                    "expires_at": now + LASTS_S,
                }
                _queue(state, link_id, INVITE, room_id, body, now)
                if bring.get(link_id):
                    _queue(
                        state,
                        link_id,
                        room_own_bots.BRING,
                        room_id,
                        {
                            "v": room_own_bots.VERSION,
                            "room_id": room_id,
                            "profiles": bring[link_id],
                        },
                        now,
                    )
        self.flush()
        return self._shown_draft(room_id, self.store.read()["drafts"][room_id])

    def _bring(self, bring: Any, links: Any) -> dict[str, list[str]]:
        """A draft's ``bring``: by Link, the other Hermes' profiles to join by themselves, each Link an own
        one whose other side takes room.bring."""
        if bring is None:
            return {}
        if (
            not isinstance(bring, dict)
            or not isinstance(links, list)
            or not set(bring) <= set(map(str, links))
        ):
            raise RoomsError(
                "bad_bring", "bring names the bots to bring, by Link, each one of the links"
            )
        kept: dict[str, list[str]] = {}
        for link_id, profiles in bring.items():
            if (
                not isinstance(profiles, list)
                or not 1 <= len(profiles) <= MAX_AGENTS - 1
                or not all(
                    isinstance(profile, str) and room_bridge.PROFILE.match(profile)
                    for profile in profiles
                )
                or len(set(profiles)) != len(profiles)
            ):
                raise RoomsError("bad_bring", "bring names each Link's bots by profile, each once")
            if not self.own_bots.brings(link_id):
                raise RoomsError(
                    "not_own",
                    "Only bots of your own other Hermes can be brought, over a Link both "
                    "sides marked as yours, with a plugin that takes it",
                    409,
                )
            kept[link_id] = list(profiles)
        return kept

    def drafts(self) -> dict[str, Any]:
        """The drafts, newest first, with no grant, and whether this Hermes can start them: ``starts`` says
        why not (``unsupported`` on a Hermes without a room service the plugin can use)."""
        state = self.store.read()
        shown = [
            self._shown_draft(room_id, draft)
            for room_id, draft in sorted(
                state["drafts"].items(), key=lambda item: (-item[1]["created_at"], item[0])
            )
        ]
        supported = self.starter.supported() if self.starter is not None else "no starter"
        return {
            "drafts": shown,
            "starts": {
                "available": supported is None,
                "reason": None if supported is None else "unsupported",
            },
        }

    def start(self, room_id: Any) -> dict[str, Any]:
        """Start now: the room starts with whoever has joined on the rooms loop's next pass, and the rest are
        told it started without them."""
        with self.store.update() as state:
            draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
            if draft is None:
                raise RoomsError("no_draft", "There's no room with that id waiting here", 404)
            if draft["status"] != "waiting" or int(self.clock()) >= draft["expires_at"]:
                raise RoomsError("not_waiting", "That room isn't waiting to start", 409)
            draft["start_now"] = True
        return self._shown_draft(room_id, self.store.read()["drafts"][room_id])

    def withdraw(self, room_id: Any) -> dict[str, Any]:
        """Takes back a draft that's waiting: everyone invited who hasn't declined is told, and their Hermes
        undoes their joins (R14)."""
        with self.store.update() as state:
            draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
            if draft is None:
                raise RoomsError("no_draft", "There's no room with that id waiting here", 404)
            if draft["status"] != "waiting" or int(self.clock()) >= draft["expires_at"]:
                raise RoomsError("not_waiting", "That room isn't waiting to start", 409)
            end(state, room_id, "withdrawn", int(self.clock()))
        self.flush()
        return self._shown_draft(room_id, self.store.read()["drafts"][room_id])

    def remove(self, room_id: Any, member: Any) -> dict[str, Any]:
        """Takes a linked person's agent out of the started room ``room_id`` (R7): ``member`` is its member id, or
        its handle with or without @. On the rooms loop's next pass its grant is revoked on its Hermes through the
        bridge, where that answers, and its route cut off; its Hermes is told (room.ended), which undoes its join.
        The same agent again is the first. Returns the draft as GET /rooms/drafts shows it."""
        with self.store.update() as state:
            draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
            if draft is None:
                raise RoomsError("no_draft", "There's no room with that id here", 404)
            if draft["status"] == "ended":
                raise RoomsError("ended", "That room has ended", 409)
            if draft["status"] != "started":
                raise RoomsError("not_started", "That room hasn't started yet", 409)
            found = _member(draft, member)
            if found is None:
                raise RoomsError(
                    "no_member", "There's no agent with that handle or id in that room", 404
                )
            if found["link"] is None:
                raise RoomsError(
                    "own_agent",
                    "That's one of your own agents: Hermes can't take one out of a room, "
                    "so disband the room to end it",
                    409,
                )
            if found.get("status", "in") == "left":
                raise RoomsError("not_in", "That agent left the room", 409)
            if found.get("status", "in") == "in":
                member_id, now = found["member_id"], int(self.clock())
                found["status"] = "removed"
                _todo(draft, member_id, "revoke")
                _queue(
                    state,
                    found["link"],
                    ENDED,
                    room_id,
                    {
                        "v": VERSION,
                        "room_id": room_id,
                        "reason": "removed",
                        "member_ids": [member_id],
                    },
                    now,
                    parts=("removed", member_id),
                )
        self.flush()
        return self._shown_draft(room_id, self.store.read()["drafts"][room_id])

    def disbanded(self, room_id: Any) -> None:
        """Hermes disbanded the room ``room_id`` here (room_cleanup's guard, R8): a room over Links that started
        here ends, and each person with agents still in it is told (room.ended), whose Hermes undoes their joins.
        Hermes' disband revoked the routes itself. What's queued goes on the rooms loop's next pass."""
        if not isinstance(room_id, str) or not self.store.path.exists():
            return
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            if draft is None or draft["status"] not in ("starting", "started"):
                return
            now = int(self.clock())
            for link_id, person in draft["links"].items():
                if draft["status"] == "started":
                    ids = sorted(
                        member["member_id"]
                        for member in draft["members"]
                        if member["link"] == link_id and member.get("status", "in") == "in"
                    )
                else:
                    ids = (
                        sorted(agent["member_id"] for agent in person["join"])
                        if person["status"] == "joined"
                        else []
                    )
                if ids:
                    _queue(
                        state,
                        link_id,
                        ENDED,
                        room_id,
                        {
                            "v": VERSION,
                            "room_id": room_id,
                            "reason": "disbanded",
                            "member_ids": ids,
                        },
                        now,
                        parts=("disbanded", *ids),
                    )
                elif person.get("just_me") is True and person["status"] == "joined":
                    _queue(
                        state,
                        link_id,
                        PERSON,
                        room_id,
                        {"v": VERSION, "room_id": room_id, "in": False, "reason": "disbanded"},
                        now,
                        parts=("disbanded",),
                    )
            draft.update(status="ended", reason="disbanded", ended_at=now)
            draft.pop("route_todo", None)

    # --- Invites to this installation ----------------------------------------------------

    def invites(self) -> list[dict[str, Any]]:
        """The rooms this installation's people are invited to, newest first: the join card, with each of its
        profiles' choices for the room filled in from its last room with the same people."""
        state = self.store.read()
        return [
            self._shown_invite(invite)
            for _, invite in sorted(
                state["invites"].items(), key=lambda item: (-item[1]["received_at"], item[0])
            )
        ]

    def answer(
        self, link_id: Any, room_id: Any, agents: Any, just_me: Any = False
    ) -> dict[str, Any]:
        """Joins the room ``room_id`` the Link ``link_id`` invited this installation to with ``agents``, each
        ``{profile, handle, display_name}`` with its ``choices`` for the room if they aren't the join card's, or
        declines it with none. The same answer again is the first; another is refused (``answered``). A join
        that the home's word on the room or the invite's end crosses is undone (``ended``, ``lapsed``). Returns
        the invite as the join card shows it. ``just_me`` joins with no agents ("Just me", PERSON): to read the
        room and post in it, where the home's plugin takes that."""
        key = f"{link_id}/{room_id}"
        with self._answering():
            invite = (
                self.store.read()["invites"].get(key)
                if isinstance(link_id, str) and isinstance(room_id, str)
                else None
            )
            if invite is None:
                raise RoomsError(
                    "no_invite", "This Hermes wasn't invited to that room over that Link", 404
                )
            if not isinstance(just_me, bool):
                raise RoomsError("bad_agents", "just_me is true or false")
            agents = self._agents(agents, minimum=0)
            if just_me and agents:
                raise RoomsError("bad_agents", "Just me brings no agents")
            if invite["status"] in ("joined", "declined"):
                if [
                    [agent[name] for name in ("profile", "handle", "display_name")]
                    for agent in agents
                ] == [
                    [agent[name] for name in ("profile", "handle", "display_name")]
                    for agent in invite["joined"]
                ] and just_me == bool(invite.get("just_me")):
                    return self._shown_invite(invite)
                raise RoomsError("answered", "This invite has been answered", 409)
            if just_me:
                return self._join_just_me(key, link_id, room_id, invite)
            ended = _ended(invite, int(self.clock()))
            if ended is not None:
                raise ended
            shown = self.link(link_id)
            if shown is None or shown.get("status") != "linked":
                raise RoomsError("not_linked", "This Hermes isn't linked with them any more", 404)
            if len(agents) > len(invite["slots"]):
                raise RoomsError(
                    "too_many",
                    f"This room has places for {len(invite['slots'])} of your agents",
                    409,
                )
            try:
                for agent in agents:
                    self.joiner.check(agent["profile"])
            except room_join.JoinError as exc:
                raise RoomsError(exc.code, str(exc), exc.status) from None
            people = people_key([link_id], invite["people"])
            for agent in agents:
                self._choose(agent["profile"], room_id, agent.pop("choices"), people)
            joined: list[dict[str, Any]] = []
            try:
                for agent, member_id in zip(agents, invite["slots"], strict=False):
                    joined.append(
                        {
                            **agent,
                            "member_id": member_id,
                            **self.joiner.join(
                                link_id,
                                room_id=room_id,
                                home_install_id=invite["home_install_id"],
                                authority_gateway_id=invite["authority_gateway_id"],
                                authority_epoch=invite["authority_epoch"],
                                member_id=member_id,
                                profile=agent["profile"],
                            ),
                        }
                    )
            except BaseException as exc:
                for done in joined:
                    self.joiner.leave(link_id, done["grant"])
                if isinstance(exc, room_join.JoinError):
                    raise RoomsError(exc.code, str(exc), exc.status) from None
                raise
            with self.store.update() as state:
                invite, now = state["invites"].get(key), int(self.clock())
                # The home's word on the room can come in while the agents join, or the invite run out.
                ended = _ended(invite, now)
                if ended is None:
                    invite["status"] = "joined" if joined else "declined"
                    invite["ended_at"] = None if joined else now
                    invite["joined"] = [
                        {
                            **{
                                name: agent[name]
                                for name in (
                                    "member_id",
                                    "profile",
                                    "handle",
                                    "display_name",
                                    "grant",
                                    "status_expires_at",
                                )
                            },
                            "renew_at": now + RENEW_S,
                        }
                        for agent in joined
                    ]
                    body = {
                        "v": VERSION,
                        "room_id": room_id,
                        "join": [
                            {
                                name: agent[name]
                                for name in (
                                    "member_id",
                                    "profile",
                                    "handle",
                                    "display_name",
                                    "grant",
                                    "catalog",
                                )
                            }
                            for agent in joined
                        ],
                    }
                    _queue(state, link_id, ANSWER, room_id, body, now)
            if ended is not None:
                for done in joined:
                    self._leave(link_id, done)
                raise ended
        self.flush()
        return self._shown_invite(self.store.read()["invites"][key])

    def remove_invite(self, link_id: Any, room_id: Any) -> dict[str, Any]:
        """Takes the invite to ``room_id`` over the Link ``link_id`` off Group Chats on every phone of this
        installation: one that started, ran out, or was cancelled or ended. It stays kept (a started room's copy and
        its agents' grants are as they were) and shows with ``removed`` true until it's forgotten. One still waiting
        on an answer or on its room stays (``not_finished``). Returns the invite as the join card shows it."""
        key = f"{link_id}/{room_id}"
        with self._answering():
            invite = (
                self.store.read()["invites"].get(key)
                if isinstance(link_id, str) and isinstance(room_id, str)
                else None
            )
            if invite is None:
                raise RoomsError(
                    "no_invite", "This Hermes wasn't invited to that room over that Link", 404
                )
            if _invite_status(invite, int(self.clock())) in ("waiting", "joined"):
                raise RoomsError(
                    "not_finished",
                    "An invite waiting on an answer or on its room can't be removed",
                    409,
                )
            if not invite.get("removed"):
                with self.store.update() as state:
                    invite = state["invites"].get(key)
                    if invite is not None:
                        invite["removed"] = True
            invite = self.store.read()["invites"].get(key)
            if invite is None:
                raise RoomsError(
                    "no_invite", "This Hermes wasn't invited to that room over that Link", 404
                )
            return self._shown_invite(invite)

    def leave(self, link_id: Any, room_id: Any, profiles: Any = None) -> dict[str, Any]:
        """Takes this installation's agents out of the started room ``room_id`` the Link ``link_id`` invited it to
        (R6): those of ``profiles``, or every one still in (None). Each is undone here (unbound, its grant's scope
        revoked) and the home is told (room.leave), which cuts off its route. Their hidden chats for the room stay
        (rooms forget deletes one). A room that hasn't started is declined, not left (R21). Returns the invite as
        the join card shows it."""
        key = f"{link_id}/{room_id}"
        with self._answering():
            invite = (
                self.store.read()["invites"].get(key)
                if isinstance(link_id, str) and isinstance(room_id, str)
                else None
            )
            if invite is None:
                raise RoomsError(
                    "no_invite", "This Hermes wasn't invited to that room over that Link", 404
                )
            if profiles is not None and (
                not isinstance(profiles, list)
                or not profiles
                or not all(isinstance(profile, str) for profile in profiles)
                or len(set(profiles)) != len(profiles)
            ):
                raise RoomsError("bad_agents", "Name each agent to take out once, by its profile")
            status = _invite_status(invite, int(self.clock()))
            if status == "waiting":
                raise RoomsError(
                    "not_started", "That room hasn't started yet: decline it instead", 409
                )
            if status == "joined":
                raise RoomsError(
                    "not_started",
                    "That room hasn't started yet: you can leave it once it does",
                    409,
                )
            if invite.get("just_me") and profiles is None:
                if status != "started":
                    raise RoomsError("not_in", "You aren't in that room", 409)
                with self.store.update() as state:
                    invite, now = state["invites"][key], int(self.clock())
                    if invite["status"] == "started":
                        invite.update(status="left", reason="left", ended_at=now)
                        _queue(
                            state,
                            link_id,
                            PERSON,
                            room_id,
                            {"v": VERSION, "room_id": room_id, "in": False},
                            now,
                            parts=("left",),
                        )
                self.flush()
                return self._shown_invite(self.store.read()["invites"][key])
            in_room = (
                {agent["profile"]: agent for agent in invite["joined"]}
                if status == "started"
                else {}
            )
            wanted = list(in_room) if profiles is None else profiles
            if not wanted or any(profile not in in_room for profile in wanted):
                raise RoomsError("not_in", "Those agents aren't in that room", 409)
            leaving = [in_room[profile] for profile in wanted]
            for agent in leaving:
                self._leave(link_id, agent)
            with self.store.update() as state:
                invite, now = state["invites"][key], int(self.clock())
                # The home can take them out meanwhile (room.ended): then it knows.
                ids = sorted(
                    agent["member_id"]
                    for agent in invite["joined"]
                    if agent["member_id"] in {each["member_id"] for each in leaving}
                )
                if invite["status"] == "started" and ids:
                    _gone(invite, ids, "left", now)
                    _queue(
                        state,
                        link_id,
                        LEAVE,
                        room_id,
                        {"v": VERSION, "room_id": room_id, "member_ids": ids},
                        now,
                        parts=ids,
                    )
        self.flush()
        return self._shown_invite(self.store.read()["invites"][key])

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
        body = _invite_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.invite from Link %s that isn't one", received.link_id
            )
            return
        now = int(self.clock())
        if body["expires_at"] <= now or body["expires_at"] > now + LASTS_S + 86400:
            logger.info(
                "Linked Rooms dropped a room.invite from Link %s that ran out or says it lasts longer "
                "than invites do",
                received.link_id,
            )
            return
        shown = self.link(received.link_id)
        key = f"{received.link_id}/{body['room_id']}"
        with self.store.update() as state:
            if key in state["invites"]:
                return  # sent again: the first is the invite
            _forget_old(state, now)
            if len(state["invites"]) >= MAX_INVITES:
                logger.warning(
                    "Linked Rooms dropped a room.invite: this Hermes keeps %d", MAX_INVITES
                )
                return
            invite = state["invites"][key] = {
                **body,
                "link": received.link_id,
                "from": shown["name"] if shown else "",
                "received_at": now,
                "status": "waiting",
                "joined": [],
                "members": None,
                "started_at": None,
                "ended_at": None,
                "reason": None,
            }
            told = dict(invite)
        # Bots of this Hermes the home asks for over an own Link join by themselves (room_own_bots): such an
        # invite's push waits for the room.bring, and goes only when they can't join.
        try:
            held = self.own_bots.holds(received.link_id, told)
            if held:
                self.own_bots.hold(key)
        except Exception:
            logger.warning(
                "Linked Rooms couldn't hold room %s's invite push for its bots; pushing it",
                body["room_id"],
                exc_info=True,
            )
            held = False
        if not held:
            self.notify(told)

    def on_answer(self, received: room_links.Received) -> None:
        """A person's answer to a draft: taken only from the Link invited, for its own places, while the draft
        waits, with the installation the Link's answers first came from (R11)."""
        body = _answer_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.answer from Link %s that isn't one", received.link_id
            )
            return
        now = int(self.clock())
        room_id = body["room_id"]
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            person = draft["links"].get(received.link_id) if draft is not None else None
            if person is None:
                logger.info(
                    "Linked Rooms dropped a room.answer from Link %s for a room it wasn't invited to",
                    received.link_id,
                )
                return
            if person["status"] != "waiting":
                return  # sent again: the first is the answer
            if draft["status"] != "waiting" or now >= draft["expires_at"]:
                logger.info(
                    "Linked Rooms dropped a room.answer from Link %s that came after room %s stopped "
                    "waiting",
                    received.link_id,
                    room_id,
                )
                return
            places = [agent["member_id"] for agent in body["join"]]
            installations = {agent["catalog"]["installation_id"] for agent in body["join"]}
            pinned = state["installations"].get(received.link_id)
            if (
                not set(places) <= set(person["slots"])
                or len(installations) > 1
                or (pinned is not None and installations - {pinned})
                or any(
                    room_bridge.grant_scope(agent["grant"])
                    != {
                        "home_install_id": draft["home_install_id"],
                        "room_id": room_id,
                        "member_id": agent["member_id"],
                        "target_profile": agent["profile"],
                    }
                    for agent in body["join"]
                )
            ):
                logger.info(
                    "Linked Rooms dropped a room.answer from Link %s for places, grants or a Hermes that "
                    "aren't its own",
                    received.link_id,
                )
                return
            if installations:
                state["installations"].setdefault(received.link_id, next(iter(installations)))
            person.update(
                status="joined" if body["join"] else "declined", join=body["join"], answered_at=now
            )

    def _join_just_me(
        self, key: str, link_id: str, room_id: str, invite: dict[str, Any]
    ) -> dict[str, Any]:
        """Answers an invite with Just me (PERSON): no agents join, so nothing binds here."""
        ended = _ended(invite, int(self.clock()))
        if ended is not None:
            raise ended
        shown = self.link(link_id)
        if shown is None or shown.get("status") != "linked":
            raise RoomsError("not_linked", "This Hermes isn't linked with them any more", 404)
        if PERSON not in (shown.get("kinds") or ()):
            raise RoomsError(
                "home_too_old",
                "Their Conduit plugin can't take Just me yet: they need to update it",
                409,
            )
        if not _just_me_can_start(invite):
            raise RoomsError(
                "too_few",
                "A room needs two agents: with only one of theirs and nobody else invited, "
                "join with an agent of yours",
                409,
            )
        with self.store.update() as state:
            invite, now = state["invites"].get(key), int(self.clock())
            ended = _ended(invite, now)
            if ended is None:
                invite.update(status="joined", ended_at=None, joined=[], just_me=True)
                _queue(
                    state,
                    link_id,
                    PERSON,
                    room_id,
                    {"v": VERSION, "room_id": room_id, "in": True},
                    now,
                    parts=("in",),
                )
        if ended is not None:
            raise ended
        self.flush()
        return self._shown_invite(self.store.read()["invites"][key])

    def on_person(self, received: room_links.Received) -> None:
        """Just me over a Link (PERSON). On the home, a guest joining a waiting room with no agents, or leaving a
        started one; on the guest, the home saying the room it joined that way ended."""
        body = _person_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.person from Link %s that isn't one", received.link_id
            )
            return
        now, room_id = int(self.clock()), body["room_id"]
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            person = draft["links"].get(received.link_id) if draft is not None else None
            if person is not None and "reason" not in body:
                if body["in"]:
                    if (
                        person["status"] == "waiting"
                        and draft["status"] == "waiting"
                        and now < draft["expires_at"]
                    ):
                        person.update(status="joined", join=[], just_me=True, answered_at=now)
                elif person.get("just_me") is True and draft["status"] == "started":
                    person["just_me"] = "left"
                return
            invite = state["invites"].get(f"{received.link_id}/{room_id}")
            if (
                invite is not None
                and invite.get("just_me")
                and not body["in"]
                and "reason" in body
                and invite["status"] in ("joined", "started")
            ):
                invite.update(status="ended", reason=body["reason"], ended_at=now)

    def on_start(self, received: room_links.Received) -> None:
        """The home's word on a room this installation was invited to: started, with who's in it, or not.
        Agents that aren't in it are left (unbound, their grants revoked)."""
        body = _start_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.start from Link %s that isn't one", received.link_id
            )
            return
        key = f"{received.link_id}/{body['room_id']}"
        with self.store.update() as state:
            invite = state["invites"].get(key)
            if invite is None or invite["status"] not in ("waiting", "joined"):
                return  # not invited over this Link, sent again, or it ended first (R9)
            if body.get("cancelled"):
                leaving = invite["joined"]
                _cancel(invite, body["reason"], int(self.clock()))
            else:
                kept = {member["member_id"] for member in body["members"]}
                leaving = [agent for agent in invite["joined"] if agent["member_id"] not in kept]
                invite.update(
                    status="started",
                    started_at=body["started_at"],
                    members=body["members"],
                    joined=[agent for agent in invite["joined"] if agent["member_id"] in kept],
                )
                if "you" in body:
                    invite["you"] = body["you"]
        for agent in leaving:
            self._leave(received.link_id, agent)

    def on_grant(self, received: room_links.Received) -> None:
        """A member's fresh grant (R4), from its own Link for its own place while it's in the room: kept when it's
        newer than the home's, and put in its route on the rooms loop's next pass (into the join for a room that
        hasn't started, whose start registers it)."""
        body = _grant_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.grant from Link %s that isn't one", received.link_id
            )
            return
        room_id, member_id = body["room_id"], body["member_id"]
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            person = draft["links"].get(received.link_id) if draft is not None else None
            agent = (
                next((agent for agent in person["join"] if agent["member_id"] == member_id), None)
                if person is not None and person["status"] == "joined"
                else None
            )
            if agent is None or room_bridge.grant_scope(body["grant"]) != {
                "home_install_id": draft["home_install_id"],
                "room_id": room_id,
                "member_id": member_id,
                "target_profile": agent["profile"],
            }:
                logger.info(
                    "Linked Rooms dropped a room.grant from Link %s for a place that isn't its own",
                    received.link_id,
                )
                return
            member = next(
                (each for each in draft["members"] or () if each["member_id"] == member_id), None
            )
            if draft["status"] not in ("waiting", "starting", "started") or (
                draft["members"] is not None
                and (member is None or member.get("status", "in") != "in")
            ):
                return  # the room ended, or the agent is out of it
            issued, kept = (
                room_bridge.grant_issued_at(body["grant"]),
                room_bridge.grant_issued_at(agent["grant"]),
            )
            if issued is None or (kept is not None and issued <= kept):
                return  # sent again, or older than the one the home has
            agent["grant"] = body["grant"]
            if draft["status"] != "waiting":
                _todo(draft, member_id, "swap")

    def on_leave(self, received: room_links.Received) -> None:
        """A person took agents out of a room this installation hosts (R6): each is marked left, and its route cut
        off on the rooms loop's next pass."""
        body = _leave_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.leave from Link %s that isn't one", received.link_id
            )
            return
        with self.store.update() as state:
            draft = state["drafts"].get(body["room_id"])
            members = (
                {member["member_id"]: member for member in draft["members"] or ()}
                if draft is not None
                else {}
            )
            if any(
                members.get(member_id, {}).get("link") != received.link_id
                for member_id in body["member_ids"]
            ):
                logger.info(
                    "Linked Rooms dropped a room.leave from Link %s for agents that aren't its own",
                    received.link_id,
                )
                return
            if draft["status"] != "started":
                return  # the room ended: a leave comes only after the room.start its start sent
            for member_id in body["member_ids"]:
                if members[member_id].get("status", "in") == "in":
                    members[member_id]["status"] = "left"
                    _todo(draft, member_id, "cut_off")

    def on_ended(self, received: room_links.Received) -> None:
        """The home took this installation's agents out of a room, or Hermes disbanded it there (R9): those it
        names are out, undone here (unbound, their grants revoked), and the invite ends once none is in."""
        body = _ended_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.ended from Link %s that isn't one", received.link_id
            )
            return
        key = f"{received.link_id}/{body['room_id']}"
        with self.store.update() as state:
            invite = state["invites"].get(key)
            if invite is None or invite["status"] not in ("joined", "started"):
                return  # not invited over this Link, sent again, or it ended already
            leaving = [
                agent for agent in invite["joined"] if agent["member_id"] in body["member_ids"]
            ]
            if leaving:
                _gone(invite, body["member_ids"], body["reason"], int(self.clock()))
        for agent in leaving:
            self._leave(received.link_id, agent)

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

    def _agents(self, agents: Any, *, minimum: int) -> list[dict[str, Any]]:
        """This installation's agents for a room, each ``{profile, handle, display_name}`` and its ``choices``
        (None for the join card's)."""
        if not isinstance(agents, list) or not minimum <= len(agents) <= MAX_AGENTS - 1:
            raise RoomsError("bad_agents", f"Bring {minimum} to {MAX_AGENTS - 1} of your agents")
        own: list[dict[str, Any]] = []
        for agent in agents:
            if (
                not isinstance(agent, dict)
                or not {"profile", "handle", "display_name"} <= set(agent)
                or set(agent) - {"profile", "handle", "display_name", "choices"}
            ):
                raise RoomsError(
                    "bad_agents", "Each agent is {profile, handle, display_name}, with its choices"
                )
            profile, handle = agent["profile"], agent["handle"]
            if profile not in self._profiles():
                raise RoomsError("bad_agents", "One of those agents isn't a profile on this Hermes")
            if (
                not _handle(handle)
                or any(other["handle"].casefold() == handle.casefold() for other in own)
                or any(other["profile"] == profile for other in own)
            ):
                raise RoomsError(
                    "bad_agents",
                    "Each agent comes once, with a handle of its own (letters, digits, "
                    "and . _ : -, never all or everyone)",
                )
            label = _label(agent["display_name"])
            if label is None:
                raise RoomsError("bad_agents", f"An agent's name is 1 to {LABEL_MAX} characters")
            if "choices" in agent and agent["choices"] is not None:
                try:
                    room_choices.choices_from(agent["choices"])
                except room_choices.ChoicesError as exc:
                    raise RoomsError("bad_choices", str(exc)) from None
            own.append(
                {
                    "profile": profile,
                    "handle": handle,
                    "display_name": label,
                    "choices": agent.get("choices"),
                }
            )
        return own

    def _choose(self, profile: str, room_id: str, choices: Any, people: list[str]) -> None:
        store = room_choices.ChoicesStore(self.profile_home(profile), clock=self.clock)
        store.set(
            room_id,
            choices if choices is not None else self._filled(profile, room_id, people),
            people=people,
        )

    def _filled(self, profile: str, room_id: str, people: list[str]) -> room_choices.RoomChoices:
        store = room_choices.ChoicesStore(self.profile_home(profile), clock=self.clock)
        if store.saved(room_id):
            return store.get(room_id)
        last = store.last_with(people)
        return last if last is not None else store.defaults()

    def _profiles(self) -> list[str]:
        """This installation's profiles: the default, and each named one Hermes keeps (a folder under
        profiles/ with something that marks it one, hermes_constants.named_profile_has_identity)."""
        found = ["default"]
        try:
            entries = sorted((self.root / "profiles").iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if (
                entry.is_dir()
                and room_bridge.PROFILE.match(entry.name)
                and entry.name != "default"
                and any((entry / marker).exists() for marker in _PROFILE_MARKERS)
            ):
                found.append(entry.name)
        return found

    def _profile_home(self, profile: str) -> Path:
        # Where Hermes keeps a profile (hermes_cli.profiles.get_profile_dir).
        return self.root if profile == "default" else self.root / "profiles" / profile

    def _shown_invite(self, invite: dict[str, Any]) -> dict[str, Any]:
        people = people_key([invite["link"]], invite["people"])
        return {
            "room_id": invite["room_id"],
            "link": invite["link"],
            "from": invite["from"],
            "name": invite["name"],
            "people": list(invite["people"]),
            "agents": list(invite["agents"]),
            "slots": len(invite["slots"]),
            "expires_at": invite["expires_at"],
            "status": _invite_status(invite, int(self.clock())),
            "joined": [
                {name: agent[name] for name in ("profile", "handle", "display_name")}
                for agent in invite["joined"]
            ],
            "gone": [
                {name: agent[name] for name in ("profile", "handle", "display_name", "reason")}
                for agent in invite.get("gone", [])
            ],
            "profiles": [
                {
                    "profile": profile,
                    "choices": self._filled(profile, invite["room_id"], people).as_dict(),
                }
                for profile in self._profiles()
            ],
            "reason": invite["reason"],
            # Taken off Group Chats on every phone (remove_invite).
            "removed": bool(invite.get("removed")),
            # Joined with no agents, and whether the home's plugin takes that (PERSON).
            "just_me": bool(invite.get("just_me")),
            "just_me_offered": PERSON in ((self.link(invite["link"]) or {}).get("kinds") or ())
            and _just_me_can_start(invite),
        }

    @contextmanager
    def _answering(self) -> Generator[None]:
        """One answer at a time on this installation, so the same one twice joins once."""
        self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (
            _answer_lock,
            open(self.store.directory / ".answer.lock", "a+b") as handle,
            room_identity._exclusive(handle),
        ):
            yield

    def _shown_draft(self, room_id: str, draft: dict[str, Any]) -> dict[str, Any]:
        now = int(self.clock())
        status = (
            "ended"
            if draft["status"] == "waiting" and now >= draft["expires_at"]
            else draft["status"]
        )
        statuses = {
            member["member_id"]: member.get("status", "in") for member in draft["members"] or ()
        }
        return {
            "room_id": room_id,
            "name": draft["name"],
            "status": status,
            "created_at": draft["created_at"],
            "expires_at": draft["expires_at"],
            "started_at": draft["started_at"],
            "reason": "lapsed" if status != draft["status"] else draft["reason"],
            "agents": [
                {name: agent[name] for name in ("profile", "handle", "display_name")}
                for agent in draft["own"]
            ],
            # One in it with no agents who left is out of it, though their answer stays joined.
            "people": [
                {
                    "link": link_id,
                    "name": person["name"],
                    "status": "left" if person.get("just_me") == "left" else person["status"],
                    "just_me": person.get("just_me") is True,
                    "agents": [
                        {name: agent[name] for name in ("member_id", "handle", "display_name")}
                        for agent in person["join"]
                    ],
                }
                for link_id, person in draft["links"].items()
            ],
            # Members still in whose Hermes the room can't reach; then those that left, and those taken out.
            "cut_off": sorted(
                member_id
                for member_id, route in draft["routes"].items()
                if route != "live" and statuses.get(member_id, "in") == "in"
            ),
            "left": sorted(member_id for member_id, kept in statuses.items() if kept == "left"),
            "removed": sorted(
                member_id for member_id, kept in statuses.items() if kept == "removed"
            ),
            "members": None if draft["members"] is None else _members(draft),
        }


def drafts(root: Any) -> list[dict[str, Any]]:
    """The installation's drafts as ``GET /rooms/drafts`` shows them, with no grant."""
    return _viewer(root).drafts()["drafts"]


def invites(root: Any) -> list[dict[str, Any]]:
    """The invites to the installation as the join card shows them, with no grant."""
    return _viewer(root).invites()


def people(root: Any, room_id: Any, strict: bool = False) -> dict[str, Any] | None:
    """Who's who in a started room over Links that this installation hosts or has agents in (plan ruling 8):
    ``home``, the host's owner as this installation's Link names them (None when it's this one), and each
    member with its owner's name (None for this installation's own) and its ``status``: in, or left or removed
    (R10; on a member's Hermes, its own agents' from their invite and the others' as the home last told it,
    room_copies' room.out). A member's Hermes keeps answering for a room it
    left or that ended, whose hidden chats it keeps, with each member as it was when it ended (the invite says how
    it ended). On the home, ``posts``: the room's latest posts the plugin made for linked people (room_posts), each
    event id and seq with who it's ``by``; on a member's Hermes, ``you``: what the home calls this installation's
    owner, the name their posts carry there. None for any other room, and for any while rooms.json can't be
    read, unless ``strict``, when that raises RoomsError."""
    try:
        state = Store(root).read()
    except RoomsError:
        if strict:
            raise
        return None
    draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
    if draft is not None and draft["status"] == "started":
        names = {
            link_id: room_posts.poster(person["name"]) for link_id, person in draft["links"].items()
        }
        try:
            latest = room_posts.latest(root, room_id)
        except (sqlite3.Error, OSError) as exc:
            if strict:
                raise
            # Who's who still shows; whose each post was waits for posts.db.
            logger.warning(
                "Linked Rooms couldn't read who posted in room %s (%s)", room_id, type(exc).__name__
            )
            latest = []
        seated = {member["link"] for member in draft["members"] or () if member["link"] is not None}
        own = room_links.own_links(root)
        return {
            "room_id": room_id,
            "home": None,
            "members": _members(draft),
            "own_hermes": bool(own) and (seated | set(room_copies.just_me(draft))) <= own,
            "just_me": [draft["links"][link_id]["name"] for link_id in room_copies.just_me(draft)],
            "posts": [
                {
                    "event_id": each["event_id"],
                    "seq": each["seq"],
                    "by": names.get(each["link"], room_posts.GUEST),
                }
                for each in latest
            ],
        }
    # The invite the room is on now: a re-join over a new Link has its own, beside the old one's.
    invite = room_posts.current_invite(
        [
            invite
            for invite in state["invites"].values()
            if invite["status"] in ("started", "left", "ended")
        ],
        room_id,
    )
    if invite is not None:
        gone = {agent["member_id"]: agent["reason"] for agent in invite.get("gone", [])}
        mine = {agent["member_id"] for agent in invite["joined"]} | set(gone)
        # Theirs too, as the home last said (room_copies' room.out): it alone knows who else left.
        out = room_copies.out_of_invite(invite)
        # What the home calls this installation's owner: the name its posts carry there.
        you = next(
            (
                room_posts.poster(member["owner"])
                for member in invite["members"]
                if member["member_id"] in mine
            ),
            None,
        )
        if you is None and invite.get("you"):
            you = room_posts.poster(invite["you"])  # Just me: the name the home gave at the start
        from . import room_rules  # room_rules reads rooms.json through this module

        return {
            "room_id": room_id,
            "home": invite["from"],
            "you": you,
            "own_hermes": room_rules.own_guest_room(root, room_id),
            "members": [
                {
                    "member_id": member["member_id"],
                    "handle": member["handle"],
                    "display_name": member["display_name"],
                    "owner": None
                    if member["member_id"] in mine
                    else member["owner"] or invite["from"],
                    "status": out.get(member["member_id"], "in"),
                }
                for member in invite["members"]
            ],
        }
    return None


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


_PROFILE_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
