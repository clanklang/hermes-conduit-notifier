"""Build and maintain invitations' persisted state."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from . import room_links
from .room_membership import RoomsError
from .room_state import _TODO_RANK

# A draft and its invites last as long as the mailbox holds an envelope.
LASTS_S = room_links.HOLD_S

KEPT_S = 30 * 86400


def _just_me_can_start(invite: dict[str, Any]) -> bool:
    """Whether a room can start with this person in it with no agents: a room needs two agents, so the home's
    one alone, with nobody else invited who might bring one, never starts (it would end too_few)."""
    return len(invite["agents"]) >= 2 or bool(invite["people"])


def _queue(
    state: dict[str, Any],
    link_id: str,
    kind: str,
    room_id: str,
    body: dict,
    now: int,
    parts: Any = (),
) -> None:
    """An envelope to go, with its message id: the same one queued again goes once. N5a's kinds go once per room
    and Link (``kind:room_id``); the others' ids name the room and ``parts``, what makes each one (R2), since a
    Link drops an id it's had in the last week."""
    message_id = (
        f"{kind}:{room_id}"
        if not parts
        else f"{kind}:{hashlib.sha256(json.dumps([room_id, *parts]).encode('utf-8')).hexdigest()[:32]}"
    )
    if all((item["id"], item["link"]) != (message_id, link_id) for item in state["outbox"]):
        state["outbox"].append(
            {"id": message_id, "link": link_id, "kind": kind, "body": body, "until": now + LASTS_S}
        )


def _joined(draft: dict[str, Any], member: dict[str, Any]) -> dict[str, Any]:
    """A linked member's join, with its grant and catalog."""
    return next(
        agent
        for agent in draft["links"][member["link"]]["join"]
        if agent["member_id"] == member["member_id"]
    )


def _members(draft: dict[str, Any]) -> list[dict[str, Any]]:
    """A started draft's members, each with its owner (None for this installation's own, else the name its Link
    has here) and whether it's in the room, left it or was taken out."""
    return [
        {
            "member_id": member["member_id"],
            "handle": member["handle"],
            "display_name": member["display_name"],
            "owner": None if member["link"] is None else draft["links"][member["link"]]["name"],
            "status": member.get("status", "in"),
        }
        for member in draft["members"]
    ]


def _member(draft: dict[str, Any], member: Any) -> dict[str, Any] | None:
    """A started draft's member by its member id, else by its handle (casefolded, as Hermes' are, with or without
    @)."""
    if not isinstance(member, str):
        return None
    members = draft["members"] or []
    handle = member.strip().removeprefix("@").casefold()
    return next((each for each in members if each["member_id"] == member), None) or next(
        (each for each in members if each["handle"].casefold() == handle), None
    )


def _todo(draft: dict[str, Any], member_id: str, do: str, *, unseen: bool = False) -> None:
    """A change to a member's route for the rooms loop to make: it takes the place of one waiting that does no
    more (R15), with tries of its own. An ``unseen`` swap is for a route the room's service may not have got
    (its room moved), which it gives again rather than taking as dropped; a swap in its place keeps that."""
    todos = draft.setdefault("route_todo", {})
    waiting = todos.get(member_id)
    if waiting is None or _TODO_RANK[do] >= _TODO_RANK[waiting["do"]]:
        todos[member_id] = {"do": do, "tries": 0}
        if do == "swap" and (unseen or (waiting is not None and waiting.get("unseen"))):
            todos[member_id]["unseen"] = True


def _gone(invite: dict[str, Any], member_ids: Any, reason: str, now: int) -> None:
    """Agents out of an invite's room, with why (left, removed, disbanded): from joined, with their grants, into
    gone. The invite ends once none is in: left, when the last one left."""
    ids = set(member_ids)
    invite.setdefault("gone", []).extend(
        {
            **{name: agent[name] for name in ("member_id", "profile", "handle", "display_name")},
            "reason": reason,
        }
        for agent in invite["joined"]
        if agent["member_id"] in ids
    )
    invite["joined"] = [agent for agent in invite["joined"] if agent["member_id"] not in ids]
    if not invite["joined"]:
        invite.update(status="left" if reason == "left" else "ended", reason=reason, ended_at=now)


def _ended(invite: dict[str, Any] | None, now: int) -> RoomsError | None:
    """Why an invite that hasn't been answered can't be any more, if it can't: the home's word on its room came
    (started without this installation, or not at all), or it ran out."""
    if invite is None or invite["status"] != "waiting":
        return RoomsError("ended", "This room isn't waiting for an answer any more", 409)
    if now >= invite["expires_at"]:
        return RoomsError("lapsed", "This invite ran out", 410)
    return None


def _cancel(invite: dict[str, Any], reason: str, now: int) -> None:
    """An invite whose room won't have this installation's agents: its grants go (each is revoked)."""
    invite.update(
        status="cancelled",
        reason=reason,
        ended_at=now,
        joined=[
            {name: value for name, value in agent.items() if name != "grant"}
            for agent in invite["joined"]
        ],
    )


def _forget_old(state: dict[str, Any], now: int) -> None:
    """Invites that ended (declined, cancelled, left, ended, or lapsed unanswered) a month ago."""
    for key, invite in list(state["invites"].items()):
        ended = (
            invite["ended_at"]
            if invite["status"] in ("declined", "cancelled", "left", "ended")
            else (invite["expires_at"] if invite["status"] == "waiting" else None)
        )
        if ended is not None and ended + KEPT_S < now:
            del state["invites"][key]


def _invite_status(invite: dict[str, Any], now: int) -> str:
    return (
        "lapsed"
        if invite["status"] == "waiting" and now >= invite["expires_at"]
        else invite["status"]
    )
