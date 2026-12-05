"""Answer and manage invitations sent to this installation."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import (
    invite_views,
    room_identity,
    room_join,
)
from .invite_locks import _answer_lock
from .invite_renewals import RENEW_S
from .invite_state import (
    _ended,
    _gone,
    _invite_status,
    _just_me_can_start,
    _queue,
)
from .invite_words import (
    ANSWER,
    LEAVE,
    PERSON,
    people_key,
)
from .room_membership import (
    VERSION,
    RoomsError,
)

if TYPE_CHECKING:
    from .room_invites import Rooms


def invites(rooms: Rooms) -> list[dict[str, Any]]:
    """The rooms this installation's people are invited to, newest first: the join card, with each of its
    profiles' choices for the room filled in from its last room with the same people."""
    state = rooms.store.read()
    return [
        invite_views._shown_invite(rooms, invite)
        for _, invite in sorted(
            state["invites"].items(), key=lambda item: (-item[1]["received_at"], item[0])
        )
    ]


def answer(
    rooms: Rooms, link_id: Any, room_id: Any, agents: Any, just_me: Any = False
) -> dict[str, Any]:
    """Joins the room ``room_id`` the Link ``link_id`` invited this installation to with ``agents``, each
    ``{profile, handle, display_name}`` with its ``choices`` for the room if they aren't the join card's, or
    declines it with none. The same answer again is the first; another is refused (``answered``). A join
    that the home's word on the room or the invite's end crosses is undone (``ended``, ``lapsed``). Returns
    the invite as the join card shows it. ``just_me`` joins with no agents ("Just me", PERSON): to read the
    room and post in it, where the home's plugin takes that."""
    key = f"{link_id}/{room_id}"
    with _answering(rooms):
        invite = (
            rooms.store.read()["invites"].get(key)
            if isinstance(link_id, str) and isinstance(room_id, str)
            else None
        )
        if invite is None:
            raise RoomsError(
                "no_invite", "This Hermes wasn't invited to that room over that Link", 404
            )
        if not isinstance(just_me, bool):
            raise RoomsError("bad_agents", "just_me is true or false")
        agents = invite_views._agents(rooms, agents, minimum=0)
        if just_me and agents:
            raise RoomsError("bad_agents", "Just me brings no agents")
        if invite["status"] in ("joined", "declined"):
            if [
                [agent[name] for name in ("profile", "handle", "display_name")] for agent in agents
            ] == [
                [agent[name] for name in ("profile", "handle", "display_name")]
                for agent in invite["joined"]
            ] and just_me == bool(invite.get("just_me")):
                return invite_views._shown_invite(rooms, invite)
            raise RoomsError("answered", "This invite has been answered", 409)
        if just_me:
            return _join_just_me(rooms, key, link_id, room_id, invite)
        ended = _ended(invite, int(rooms.clock()))
        if ended is not None:
            raise ended
        shown = rooms.link(link_id)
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
                rooms.joiner.check(agent["profile"])
        except room_join.JoinError as exc:
            raise RoomsError(exc.code, str(exc), exc.status) from None
        people = people_key([link_id], invite["people"])
        for agent in agents:
            invite_views._choose(rooms, agent["profile"], room_id, agent.pop("choices"), people)
        joined: list[dict[str, Any]] = []
        try:
            for agent, member_id in zip(agents, invite["slots"], strict=False):
                joined.append(
                    {
                        **agent,
                        "member_id": member_id,
                        **rooms.joiner.join(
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
                rooms.joiner.leave(link_id, done["grant"])
            if isinstance(exc, room_join.JoinError):
                raise RoomsError(exc.code, str(exc), exc.status) from None
            raise
        with rooms.store.update() as state:
            invite, now = state["invites"].get(key), int(rooms.clock())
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
                rooms._leave(link_id, done)
            raise ended
    rooms.flush()
    return invite_views._shown_invite(rooms, rooms.store.read()["invites"][key])


def remove_invite(rooms: Rooms, link_id: Any, room_id: Any) -> dict[str, Any]:
    """Takes the invite to ``room_id`` over the Link ``link_id`` off Group Chats on every phone of this
    installation: one that started, ran out, or was cancelled or ended. It stays kept (a started room's copy and
    its agents' grants are as they were) and shows with ``removed`` true until it's forgotten. One still waiting
    on an answer or on its room stays (``not_finished``). Returns the invite as the join card shows it."""
    key = f"{link_id}/{room_id}"
    with _answering(rooms):
        invite = (
            rooms.store.read()["invites"].get(key)
            if isinstance(link_id, str) and isinstance(room_id, str)
            else None
        )
        if invite is None:
            raise RoomsError(
                "no_invite", "This Hermes wasn't invited to that room over that Link", 404
            )
        if _invite_status(invite, int(rooms.clock())) in ("waiting", "joined"):
            raise RoomsError(
                "not_finished",
                "An invite waiting on an answer or on its room can't be removed",
                409,
            )
        if not invite.get("removed"):
            with rooms.store.update() as state:
                invite = state["invites"].get(key)
                if invite is not None:
                    invite["removed"] = True
        invite = rooms.store.read()["invites"].get(key)
        if invite is None:
            raise RoomsError(
                "no_invite", "This Hermes wasn't invited to that room over that Link", 404
            )
        return invite_views._shown_invite(rooms, invite)


def leave(rooms: Rooms, link_id: Any, room_id: Any, profiles: Any = None) -> dict[str, Any]:
    """Takes this installation's agents out of the started room ``room_id`` the Link ``link_id`` invited it to
    (R6): those of ``profiles``, or every one still in (None). Each is undone here (unbound, its grant's scope
    revoked) and the home is told (room.leave), which cuts off its route. Their hidden chats for the room stay
    (rooms forget deletes one). A room that hasn't started is declined, not left (R21). Returns the invite as
    the join card shows it."""
    key = f"{link_id}/{room_id}"
    with _answering(rooms):
        invite = (
            rooms.store.read()["invites"].get(key)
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
        status = _invite_status(invite, int(rooms.clock()))
        if status == "waiting":
            raise RoomsError("not_started", "That room hasn't started yet: decline it instead", 409)
        if status == "joined":
            raise RoomsError(
                "not_started",
                "That room hasn't started yet: you can leave it once it does",
                409,
            )
        if invite.get("just_me") and profiles is None:
            if status != "started":
                raise RoomsError("not_in", "You aren't in that room", 409)
            with rooms.store.update() as state:
                invite, now = state["invites"][key], int(rooms.clock())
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
            rooms.flush()
            return invite_views._shown_invite(rooms, rooms.store.read()["invites"][key])
        in_room = (
            {agent["profile"]: agent for agent in invite["joined"]} if status == "started" else {}
        )
        wanted = list(in_room) if profiles is None else profiles
        if not wanted or any(profile not in in_room for profile in wanted):
            raise RoomsError("not_in", "Those agents aren't in that room", 409)
        leaving = [in_room[profile] for profile in wanted]
        for agent in leaving:
            rooms._leave(link_id, agent)
        with rooms.store.update() as state:
            invite, now = state["invites"][key], int(rooms.clock())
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
    rooms.flush()
    return invite_views._shown_invite(rooms, rooms.store.read()["invites"][key])


def _join_just_me(
    rooms: Rooms, key: str, link_id: str, room_id: str, invite: dict[str, Any]
) -> dict[str, Any]:
    """Answers an invite with Just me (PERSON): no agents join, so nothing binds here."""
    ended = _ended(invite, int(rooms.clock()))
    if ended is not None:
        raise ended
    shown = rooms.link(link_id)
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
    with rooms.store.update() as state:
        invite, now = state["invites"].get(key), int(rooms.clock())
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
    rooms.flush()
    return invite_views._shown_invite(rooms, rooms.store.read()["invites"][key])


@contextmanager
def _answering(rooms: Rooms) -> Generator[None]:
    """One answer at a time on this installation, so the same one twice joins once."""
    rooms.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _answer_lock,
        open(rooms.store.directory / ".answer.lock", "a+b") as handle,
        room_identity._exclusive(handle),
    ):
        yield
