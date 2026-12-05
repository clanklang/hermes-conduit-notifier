"""Apply room invitation envelopes."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import (
    room_bridge,
    room_links,
)
from .invite_state import (
    LASTS_S,
    _cancel,
    _forget_old,
    _gone,
    _todo,
)
from .invite_words import (
    MAX_INVITES,
)
from .room_membership import (
    _answer_from,
    _ended_from,
    _grant_from,
    _invite_from,
    _leave_from,
    _person_from,
    _start_from,
)

if TYPE_CHECKING:
    from .room_invites import Rooms

logger = logging.getLogger(__name__)


def on_invite(rooms: Rooms, received: room_links.Received) -> None:
    body = _invite_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.invite from Link %s that isn't one", received.link_id
        )
        return
    now = int(rooms.clock())
    if body["expires_at"] <= now or body["expires_at"] > now + LASTS_S + 86400:
        logger.info(
            "Linked Rooms dropped a room.invite from Link %s that ran out or says it lasts longer "
            "than invites do",
            received.link_id,
        )
        return
    shown = rooms.link(received.link_id)
    key = f"{received.link_id}/{body['room_id']}"
    with rooms.store.update() as state:
        if key in state["invites"]:
            return  # sent again: the first is the invite
        _forget_old(state, now)
        if len(state["invites"]) >= MAX_INVITES:
            logger.warning("Linked Rooms dropped a room.invite: this Hermes keeps %d", MAX_INVITES)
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
        held = rooms.own_bots.holds(received.link_id, told)
        if held:
            rooms.own_bots.hold(key)
    except Exception:
        logger.warning(
            "Linked Rooms couldn't hold room %s's invite push for its bots; pushing it",
            body["room_id"],
            exc_info=True,
        )
        held = False
    if not held:
        rooms.notify(told)


def on_answer(rooms: Rooms, received: room_links.Received) -> None:
    """A person's answer to a draft: taken only from the Link invited, for its own places, while the draft
    waits, with the installation the Link's answers first came from (R11)."""
    body = _answer_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.answer from Link %s that isn't one", received.link_id
        )
        return
    now = int(rooms.clock())
    room_id = body["room_id"]
    with rooms.store.update() as state:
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


def on_person(rooms: Rooms, received: room_links.Received) -> None:
    """Just me over a Link (PERSON). On the home, a guest joining a waiting room with no agents, or leaving a
    started one; on the guest, the home saying the room it joined that way ended."""
    body = _person_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.person from Link %s that isn't one", received.link_id
        )
        return
    now, room_id = int(rooms.clock()), body["room_id"]
    with rooms.store.update() as state:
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


def on_start(rooms: Rooms, received: room_links.Received) -> None:
    """The home's word on a room this installation was invited to: started, with who's in it, or not.
    Agents that aren't in it are left (unbound, their grants revoked)."""
    body = _start_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.start from Link %s that isn't one", received.link_id
        )
        return
    key = f"{received.link_id}/{body['room_id']}"
    with rooms.store.update() as state:
        invite = state["invites"].get(key)
        if invite is None or invite["status"] not in ("waiting", "joined"):
            return  # not invited over this Link, sent again, or it ended first (R9)
        if body.get("cancelled"):
            leaving = invite["joined"]
            _cancel(invite, body["reason"], int(rooms.clock()))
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
        rooms._leave(received.link_id, agent)


def on_grant(rooms: Rooms, received: room_links.Received) -> None:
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
    with rooms.store.update() as state:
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
            draft["members"] is not None and (member is None or member.get("status", "in") != "in")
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


def on_leave(rooms: Rooms, received: room_links.Received) -> None:
    """A person took agents out of a room this installation hosts (R6): each is marked left, and its route cut
    off on the rooms loop's next pass."""
    body = _leave_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.leave from Link %s that isn't one", received.link_id
        )
        return
    with rooms.store.update() as state:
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


def on_ended(rooms: Rooms, received: room_links.Received) -> None:
    """The home took this installation's agents out of a room, or Hermes disbanded it there (R9): those it
    names are out, undone here (unbound, their grants revoked), and the invite ends once none is in."""
    body = _ended_from(received.body)
    if body is None:
        logger.info(
            "Linked Rooms dropped a room.ended from Link %s that isn't one", received.link_id
        )
        return
    key = f"{received.link_id}/{body['room_id']}"
    with rooms.store.update() as state:
        invite = state["invites"].get(key)
        if invite is None or invite["status"] not in ("joined", "started"):
            return  # not invited over this Link, sent again, or it ended already
        leaving = [agent for agent in invite["joined"] if agent["member_id"] in body["member_ids"]]
        if leaving:
            _gone(invite, body["member_ids"], body["reason"], int(rooms.clock()))
    for agent in leaving:
        rooms._leave(received.link_id, agent)
