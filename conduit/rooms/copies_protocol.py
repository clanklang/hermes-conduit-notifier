"""Room replica envelope validation and membership state."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

VERSION = 1

PAGE, COPIED, OUT = "room.page", "room.copied", "room.out"

KINDS = (PAGE, COPIED, OUT)

# How a member is out of a room, as the home's draft says it.
OUT_REASONS = frozenset({"left", "removed"})

# On each member a copy keeps: how it's out, as the home last said, so the copy still knows once its invite is
# forgotten.
OUT_MARK = "out"

# What a room ended for, as the home says it.
ENDED = frozenset({"disbanded"})

# On each member a copy keeps: its profile when it's one of this installation's agents, as its invite had them (the
# home's own value for it is replaced), so the copy still knows its agents once the invite is forgotten.
YOURS = "yours"


def just_me(draft: dict[str, Any]) -> list[str]:
    """The Links of the people in a room on the home with no agents ("Just me", room_invites.PERSON), who
    haven't left it."""
    return sorted(
        link_id
        for link_id, person in draft["links"].items()
        if person.get("just_me") is True and person["status"] == "joined"
    )


def _receiving(draft: dict[str, Any]) -> list[str]:
    """The Links a started room's pages go to: each person with an agent still in it or in it with Just me, and
    in a room that ended (disbanded) each one until its copy has the end."""
    if (
        draft.get("started_at") is None
        or draft["status"] not in ("started", "ended")
        or not draft.get("members")
    ):
        return []
    if draft["status"] == "ended" and draft["reason"] not in ENDED:
        return []
    copies = draft.get("copies") or {}
    links = sorted(
        {
            link_id
            for link_id in [
                *(
                    member["link"]
                    for member in draft["members"]
                    if member["link"] is not None and member.get("status", "in") == "in"
                ),
                *just_me(draft),
            ]
            if not copies.get(link_id, {}).get("gone")
        }
    )
    if draft["status"] == "ended":
        links = [link_id for link_id in links if not copies.get(link_id, {}).get("done")]
    return links


def _copy_of(draft: dict[str, Any], link_id: str, *, keep: bool = False) -> dict[str, Any]:
    empty = {"acked": 0, "state": None, "sent": None}
    if not keep:
        return {**empty, **(draft.get("copies") or {}).get(link_id, {})}
    return draft.setdefault("copies", {}).setdefault(link_id, empty)


def _shown_members(draft: dict[str, Any]) -> list[dict[str, Any]]:
    """The members as room.start names them: their handle, name and owner."""
    return [
        {
            "member_id": member["member_id"],
            "handle": member["handle"],
            "display_name": member["display_name"],
            "owner": None if member["link"] is None else draft["links"][member["link"]]["name"],
        }
        for member in draft["members"]
    ]


def _out_of(draft: dict[str, Any]) -> dict[str, str]:
    """The members out of a started room, each with how: left or removed."""
    return {
        member["member_id"]: member["status"]
        for member in draft["members"] or ()
        if member.get("status", "in") in OUT_REASONS
    }


def out_of_invite(invite: dict[str, Any] | None) -> dict[str, str]:
    """Who's out of a room hosted elsewhere, as its invite knows: the home's room.out, then its own agents that
    left or were taken out (their own word wins)."""
    if invite is None:
        return {}
    out = {
        member_id: reason
        for member_id, reason in (invite.get("others_out") or {}).items()
        if reason in OUT_REASONS
    }
    out.update(
        {
            agent["member_id"]: agent["reason"]
            for agent in invite.get("gone", ())
            if agent.get("reason") in OUT_REASONS
        }
    )
    return out


def _pair(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("member_id"), str)
        and isinstance(value.get("status"), str)
    )


def _digest(state: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode("utf-8")).hexdigest()[:16]


_PAGE_FIELDS = frozenset({"v", "room_id", "name", "members", "page", "state"})

_STATE_FIELDS = frozenset({"ended", "working", "activity", "routes"})

_MEMBER_FIELDS = frozenset({"member_id", "handle", "display_name", "owner"})


def _page_from(body: Any) -> dict[str, Any] | None:
    """A room.page's body, or None when it isn't one. Hermes checks the page itself."""
    if not isinstance(body, dict) or set(body) - {"posts"} != _PAGE_FIELDS or body["v"] != VERSION:
        return None
    if "posts" in body and not (
        isinstance(body["posts"], list)
        and body["posts"]
        and all(
            isinstance(each, dict)
            and set(each) == {"event_id", "by"}
            and isinstance(each["event_id"], str)
            and (each["by"] is None or isinstance(each["by"], str))
            for each in body["posts"]
        )
    ):
        return None
    if (
        not isinstance(body["room_id"], str)
        or not body["room_id"]
        or not isinstance(body["name"], str)
    ):
        return None
    members, page, state = body["members"], body["page"], body["state"]
    if not isinstance(members, list) or not all(
        isinstance(member, dict)
        and set(member) == _MEMBER_FIELDS
        and all(isinstance(member[name], str) for name in ("member_id", "handle", "display_name"))
        and (member["owner"] is None or isinstance(member["owner"], str))
        for member in members
    ):
        return None
    if (
        not isinstance(page, dict)
        or not isinstance(page.get("events"), list)
        or not isinstance(page.get("authority"), dict)
    ):
        return None
    if (
        not isinstance(state, dict)
        or set(state) != _STATE_FIELDS
        or not isinstance(state["working"], bool)
        or (state["ended"] is not None and state["ended"] not in ENDED)
        or not all(
            isinstance(state[name], list)
            and all(_pair(each) and set(each) == {"member_id", "status"} for each in state[name])
            for name in ("activity", "routes")
        )
    ):
        return None
    return body
