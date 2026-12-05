"""How the agents and people of a room over Links look, for Linked Rooms (designs/cross-owner-agents, N8).

Each person's Conduit draws their own bots with their picture and the glow color Bots Home gives them, and
draws the person with the picture they chose for rooms. None of that lives where another Hermes can read it,
so each Conduit gives its own Hermes how its bots and its person look (``PUT /rooms/looks``): a small picture
and a color for each profile, and for the person. In each started room over Links, each installation sends
the others how its own agents in the room and its person look (room.looks), and the room's home passes on to
each person how everyone else in the room looks, so every Conduit draws every agent and person as their
owner's does.

A room.looks goes again only when what it says changed. What came over each Link is kept per room, owner only,
in ``conduit-rooms/looks.json`` beside rooms.json, with what this installation's Conduit gave it, and a room
nobody's Hermes keeps any more is forgotten. A look is only a picture (a JPEG or PNG of at most
MAX_PICTURE_BYTES) and a color (``#RRGGBB``); one from another Hermes is taken only for that Hermes' own agents
and person, or, from a room's home, for the room's members and people.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from . import room_links, room_posts
from .looks_store import FILE_NAME as FILE_NAME
from .looks_store import MAX_AGENTS as MAX_AGENTS
from .looks_store import MAX_PICTURE_BYTES as MAX_PICTURE_BYTES
from .looks_store import VERSION
from .looks_store import LooksError as LooksError
from .looks_store import Store as Store
from .looks_store import look_from as look_from
from .looks_store import own as own
from .looks_store import put_own as put_own
from .looks_store import you as you

logger = logging.getLogger(__name__)

LOOKS = "room.looks"

KINDS = (LOOKS,)

# A room.looks' body: as a room page's (room_copies.PAGE_BYTES), so it fits an envelope sealed.
BODY_BYTES = 160_000

# What ``sent`` keeps for a Link that ended, so it isn't tried again.
_GONE = "gone"


class Looks:
    """The looks of the rooms over Links of ``rooms`` (room_invites.Rooms): what its loop sends and its Links
    bring."""

    def __init__(self, rooms: Any) -> None:
        self.rooms = rooms
        self.store = Store(rooms.root)

    def send_looks(self) -> None:
        """What the rooms loop does each pass: to each Link in a started room, how the room looks from here,
        when that changed since it last went."""
        state = self.rooms.store.read()
        try:
            looks = self.store.read()
        except LooksError as exc:
            logger.info("Linked Rooms sends no looks this pass (%s)", exc.code)
            return
        wanted: dict[tuple[str, str], dict[str, Any]] = {}
        for room_id, draft in sorted(state["drafts"].items()):
            for link_id in _receiving(draft):
                wanted[(room_id, link_id)] = _from_home(room_id, draft, link_id, looks)
        for invite in state["invites"].values():
            if invite["status"] == "started" and invite["joined"] and invite["members"] is not None:
                wanted[(invite["room_id"], invite["link"])] = _from_member(invite, looks)
        sent = looks["sent"]
        for (room_id, link_id), body in sorted(wanted.items()):
            body = _fitted(body)
            digest = _digest(body)
            before = sent.get(room_id, {}).get(link_id)
            if before in (digest, _GONE):
                continue
            # The one before it in the id too: looks that change back go again.
            message_id = (
                f"{LOOKS}:"
                + hashlib.sha256(json.dumps([room_id, before, digest]).encode()).hexdigest()[:32]
            )
            try:
                self.rooms.send(link_id, LOOKS, body, message_id=message_id)
            except room_links.LinkError as exc:
                if exc.code != "not_linked":
                    logger.info(
                        "Linked Rooms will send room %s's looks over Link %s later (%s)",
                        room_id,
                        link_id,
                        exc.code,
                    )
                    continue
                # An ended Link doesn't come back (a new one has a new id): it isn't tried again.
                logger.info(
                    "Linked Rooms stopped sending room %s's looks: Link %s ended", room_id, link_id
                )
                digest = _GONE
            with self.store.update() as kept:
                kept["sent"].setdefault(room_id, {})[link_id] = digest
        rooms = set(state["drafts"]) | {invite["room_id"] for invite in state["invites"].values()}
        if not set(looks["rooms"]) <= rooms or not set(looks["sent"]) <= rooms:
            with self.store.update() as kept:
                kept["rooms"] = {
                    room_id: room for room_id, room in kept["rooms"].items() if room_id in rooms
                }
                kept["sent"] = {
                    room_id: links for room_id, links in kept["sent"].items() if room_id in rooms
                }

    def on_looks(self, received: room_links.Received) -> None:
        """A room.looks from a Link: the home takes how that person's agents and they look; a member's Hermes,
        how the room looks from its home."""
        body = _looks_from(received.body)
        if body is None:
            logger.info(
                "Linked Rooms dropped a room.looks from Link %s that isn't one", received.link_id
            )
            return
        room_id = body["room_id"]
        state = self.rooms.store.read()
        draft = state["drafts"].get(room_id)
        home = (
            draft is not None and bool(draft.get("members")) and received.link_id in draft["links"]
        )
        if home:
            # The home: only the sender's own agents and person.
            theirs = {
                member["member_id"]
                for member in draft["members"]
                if member["link"] == received.link_id
            }
            kept = {
                "members": {
                    member_id: look
                    for member_id, look in body["members"].items()
                    if member_id in theirs
                },
                "people": [],
                "person": body["person"],
            }
        else:
            invite = room_posts.current_invite(
                [
                    invite
                    for invite in state["invites"].values()
                    if invite["link"] == received.link_id
                    and invite["status"] in ("started", "left", "ended")
                ],
                room_id,
            )
            if invite is None:
                logger.info(
                    "Linked Rooms dropped room %s's looks from Link %s: it isn't in that room",
                    room_id,
                    received.link_id,
                )
                return
            mine = {agent["member_id"] for agent in invite["joined"]} | {
                agent["member_id"] for agent in invite.get("gone", [])
            }
            seated = {member["member_id"] for member in invite["members"]} - mine
            kept = {
                "members": {
                    member_id: look
                    for member_id, look in body["members"].items()
                    if member_id in seated
                },
                "people": body["people"],
                "person": body["person"],
            }
        with self.store.update() as stored:
            stored["rooms"].setdefault(room_id, {})[received.link_id] = kept
            if home:
                # A member's looks say its Hermes takes them now (one that had no room.looks yet, or dropped
                # the home's): the home's go to it again, under an id of their own. Only the home does this,
                # so the two never answer each other's.
                links = stored["sent"].setdefault(room_id, {})
                if links.get(received.link_id) != _GONE:
                    links[received.link_id] = f"asked:{received.message_id}"


def shown(root: Any, room_id: Any) -> dict[str, Any]:
    """How a room over Links looks from here, for Conduit: ``members``, member id to look, for the agents of
    other installations; ``people``, each other person but the home's, as ``{name, poster, look}`` (``name`` as
    the room's home's Link names them, ``poster`` the name their posts carry); and ``home``, the home's person's look when it
    isn't you. Empty for a room this Hermes has no looks for."""
    from . import room_invites

    if not isinstance(room_id, str):
        raise LooksError("no_room", "There's no room over Links with that id here", 404)
    state = room_invites.Store(root).read()
    looks = Store(root).read()["rooms"].get(room_id, {})
    draft = state["drafts"].get(room_id)
    members: dict[str, Any] = {}
    people: list[dict[str, Any]] = []
    home = None
    if draft is not None:
        for link_id, person in sorted(draft["links"].items()):
            kept = looks.get(link_id)
            if kept is None:
                continue
            members.update(kept["members"])
            if kept["person"] is not None:
                people.append(
                    {
                        "name": person["name"],
                        "poster": room_posts.poster(person["name"]),
                        "look": kept["person"],
                    }
                )
    else:
        invite = room_posts.current_invite(
            [
                invite
                for invite in state["invites"].values()
                if invite["status"] in ("started", "left", "ended")
            ],
            room_id,
        )
        kept = looks.get(invite["link"]) if invite is not None else None
        if kept is not None:
            members, people, home = kept["members"], kept["people"], kept["person"]
    return {"room_id": room_id, "members": members, "people": people, "home": home}


def _receiving(draft: dict[str, Any]) -> list[str]:
    """The Links of a started room's people with an agent still in it."""
    if draft.get("status") != "started" or not draft.get("members"):
        return []
    return sorted(
        {
            member["link"]
            for member in draft["members"]
            if member["link"] is not None and member.get("status", "in") == "in"
        }
    )


def _from_home(
    room_id: str, draft: dict[str, Any], link_id: str, looks: dict[str, Any]
) -> dict[str, Any]:
    """How a room this installation hosts looks to the person of ``link_id``: the home's agents and person as its
    Conduit gave them, and everyone else's as their Links brought them."""
    received = looks["rooms"].get(room_id, {})
    members: dict[str, Any] = {}
    for member in draft["members"]:
        if member.get("status", "in") != "in" or member["link"] == link_id:
            continue
        if member["link"] is None:
            look = looks["own"]["agents"].get(member["profile"])
        else:
            look = received.get(member["link"], {}).get("members", {}).get(member["member_id"])
        if look is not None:
            members[member["member_id"]] = look
    people = []
    for other in _receiving(draft):
        person = received.get(other, {}).get("person")
        if other != link_id and person is not None:
            name = draft["links"][other]["name"]
            people.append({"name": name, "poster": room_posts.poster(name), "look": person})
    return {
        "v": VERSION,
        "room_id": room_id,
        "members": members,
        "people": people,
        "person": looks["own"]["person"],
    }


def _from_member(invite: dict[str, Any], looks: dict[str, Any]) -> dict[str, Any]:
    """How this installation's agents in a room elsewhere and its person look, for the room's home."""
    agents = looks["own"]["agents"]
    return {
        "v": VERSION,
        "room_id": invite["room_id"],
        "members": {
            agent["member_id"]: agents[agent["profile"]]
            for agent in invite["joined"]
            if agent["profile"] in agents
        },
        "people": [],
        "person": looks["own"]["person"],
    }


def _fitted(body: dict[str, Any]) -> dict[str, Any]:
    """The body, its people's pictures and then its members' left out until it fits an envelope (colors stay)."""

    def size(value: dict[str, Any]) -> int:
        return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))

    if size(body) <= BODY_BYTES:
        return body
    body = json.loads(json.dumps(body))
    for person in body["people"]:
        person["look"] = {**person["look"], "picture": None}
    for member_id in sorted(body["members"]):
        if size(body) <= BODY_BYTES:
            break
        body["members"][member_id] = {**body["members"][member_id], "picture": None}
    body["people"] = [person for person in body["people"] if person["look"]["color"] is not None]
    body["members"] = {
        member_id: look
        for member_id, look in body["members"].items()
        if look["picture"] is not None or look["color"] is not None
    }
    return body


def _digest(body: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


_BODY_FIELDS = frozenset({"v", "room_id", "members", "people", "person"})


def _looks_from(body: Any) -> dict[str, Any] | None:
    """A room.looks' body with its looks checked, or None when it isn't one. A look that isn't well formed is
    left out, never the rest."""
    if (
        not isinstance(body, dict)
        or set(body) != _BODY_FIELDS
        or type(body["v"]) is not int
        or body["v"] != VERSION
        or not isinstance(body["room_id"], str)
        or not body["room_id"]
        or len(body["room_id"]) > 200
        or not isinstance(body["members"], dict)
        or not isinstance(body["people"], list)
        or len(body["people"]) > 8
    ):
        return None
    members = {}
    for member_id, value in body["members"].items():
        look = look_from(value)
        if isinstance(member_id, str) and 0 < len(member_id) <= 200 and look is not None:
            members[member_id] = look
    people = []
    for person in body["people"]:
        if not isinstance(person, dict) or set(person) != {"name", "poster", "look"}:
            continue
        look = look_from(person["look"])
        if not isinstance(person["name"], str):
            continue
        name = room_links._checked_name(person["name"])
        if (
            look is not None
            and name is not None
            and name == person["name"]
            and person["poster"] == room_posts.poster(name)
        ):
            people.append({"name": name, "poster": person["poster"], "look": look})
    person = look_from(body["person"]) if body["person"] is not None else None
    return {"room_id": body["room_id"], "members": members, "people": people, "person": person}
