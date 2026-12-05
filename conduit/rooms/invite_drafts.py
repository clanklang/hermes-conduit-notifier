"""Create and manage rooms hosted by this installation."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from . import (
    invite_views,
    room_bridge,
    room_join,
    room_links,
    room_own_bots,
)
from .invite_starts import end
from .invite_state import (
    LASTS_S,
    _member,
    _queue,
    _todo,
)
from .invite_words import (
    ENDED,
    INVITE,
    MAX_DRAFTS,
    PERSON,
    people_key,
    slots,
)
from .room_membership import (
    MAX_AGENTS,
    MAX_LINKS,
    VERSION,
    RoomsError,
    _room_name,
    _where,
)

if TYPE_CHECKING:
    from .room_invites import Rooms


def draft(
    rooms: Rooms, name: Any, agents: Any, links: Any, *, where: Any, bring: Any = None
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
    own = invite_views._agents(rooms, agents, minimum=1)
    bring = _bring(rooms, bring, links)
    try:
        for agent in own:
            rooms.joiner.check(agent["profile"], joining=False)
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
        shown = rooms.link(link_id) if room_links._is_id(link_id) else None
        if shown is None or shown.get("status") != "linked":
            raise RoomsError("not_linked", "This Hermes isn't linked with one of them (yet)", 404)
        names[link_id] = shown["name"]
    supported = rooms.starter.supported() if rooms.starter is not None else "no starter"
    if supported is not None:
        raise RoomsError(
            "unsupported", "This Hermes can't host rooms with linked people; update Hermes", 501
        )
    installation = rooms.starter.installation()
    now = int(rooms.clock())
    room_id = f"conduit-{uuid.uuid4()}"
    people = people_key(links)
    for agent in own:
        invite_views._choose(rooms, agent["profile"], room_id, agent.pop("choices", None), people)
    with rooms.store.update() as state:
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
    rooms.flush()
    return invite_views._shown_draft(rooms, room_id, rooms.store.read()["drafts"][room_id])


def _bring(rooms: Rooms, bring: Any, links: Any) -> dict[str, list[str]]:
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
        if not rooms.own_bots.brings(link_id):
            raise RoomsError(
                "not_own",
                "Only bots of your own other Hermes can be brought, over a Link both "
                "sides marked as yours, with a plugin that takes it",
                409,
            )
        kept[link_id] = list(profiles)
    return kept


def drafts(rooms: Rooms) -> dict[str, Any]:
    """The drafts, newest first, with no grant, and whether this Hermes can start them: ``starts`` says
    why not (``unsupported`` on a Hermes without a room service the plugin can use)."""
    state = rooms.store.read()
    shown = [
        invite_views._shown_draft(rooms, room_id, draft)
        for room_id, draft in sorted(
            state["drafts"].items(), key=lambda item: (-item[1]["created_at"], item[0])
        )
    ]
    supported = rooms.starter.supported() if rooms.starter is not None else "no starter"
    return {
        "drafts": shown,
        "starts": {
            "available": supported is None,
            "reason": None if supported is None else "unsupported",
        },
    }


def start(rooms: Rooms, room_id: Any) -> dict[str, Any]:
    """Start now: the room starts with whoever has joined on the rooms loop's next pass, and the rest are
    told it started without them."""
    with rooms.store.update() as state:
        draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
        if draft is None:
            raise RoomsError("no_draft", "There's no room with that id waiting here", 404)
        if draft["status"] != "waiting" or int(rooms.clock()) >= draft["expires_at"]:
            raise RoomsError("not_waiting", "That room isn't waiting to start", 409)
        draft["start_now"] = True
    return invite_views._shown_draft(rooms, room_id, rooms.store.read()["drafts"][room_id])


def withdraw(rooms: Rooms, room_id: Any) -> dict[str, Any]:
    """Takes back a draft that's waiting: everyone invited who hasn't declined is told, and their Hermes
    undoes their joins (R14)."""
    with rooms.store.update() as state:
        draft = state["drafts"].get(room_id) if isinstance(room_id, str) else None
        if draft is None:
            raise RoomsError("no_draft", "There's no room with that id waiting here", 404)
        if draft["status"] != "waiting" or int(rooms.clock()) >= draft["expires_at"]:
            raise RoomsError("not_waiting", "That room isn't waiting to start", 409)
        end(state, room_id, "withdrawn", int(rooms.clock()))
    rooms.flush()
    return invite_views._shown_draft(rooms, room_id, rooms.store.read()["drafts"][room_id])


def remove(rooms: Rooms, room_id: Any, member: Any) -> dict[str, Any]:
    """Takes a linked person's agent out of the started room ``room_id`` (R7): ``member`` is its member id, or
    its handle with or without @. On the rooms loop's next pass its grant is revoked on its Hermes through the
    bridge, where that answers, and its route cut off; its Hermes is told (room.ended), which undoes its join.
    The same agent again is the first. Returns the draft as GET /rooms/drafts shows it."""
    with rooms.store.update() as state:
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
            member_id, now = found["member_id"], int(rooms.clock())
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
    rooms.flush()
    return invite_views._shown_draft(rooms, room_id, rooms.store.read()["drafts"][room_id])


def disbanded(rooms: Rooms, room_id: Any) -> None:
    """Hermes disbanded the room ``room_id`` here (room_cleanup's guard, R8): a room over Links that started
    here ends, and each person with agents still in it is told (room.ended), whose Hermes undoes their joins.
    Hermes' disband revoked the routes itself. What's queued goes on the rooms loop's next pass."""
    if not isinstance(room_id, str) or not rooms.store.path.exists():
        return
    with rooms.store.update() as state:
        draft = state["drafts"].get(room_id)
        if draft is None or draft["status"] not in ("starting", "started"):
            return
        now = int(rooms.clock())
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
