"""Membership fields and validation for linked-room envelopes."""

from __future__ import annotations

import json
import re
from typing import Any

from . import room_bridge, room_links

VERSION = 1


MAX_AGENTS = 6


MAX_LINKS = 5


NAME_MAX = 200


LABEL_MAX = 200


ENDED_REASONS = frozenset({"removed", "disbanded"})


HANDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


RESERVED = frozenset({"all", "everyone", "user"})


CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class RoomsError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _agent(agent: Any) -> bool:
    return isinstance(agent, dict) and all(
        isinstance(agent.get(name), str) for name in ("profile", "handle", "display_name")
    )


_INVITE_FIELDS = frozenset(
    {
        "v",
        "room_id",
        "name",
        "home_install_id",
        "authority_gateway_id",
        "authority_epoch",
        "people",
        "agents",
        "slots",
        "expires_at",
    }
)


def _invite_from(body: Any) -> dict[str, Any] | None:
    """A room.invite's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or set(body) != _INVITE_FIELDS
        or type(body["v"]) is not int
        or body["v"] != VERSION
    ):
        return None
    room_id, name = body["room_id"], _room_label(body["name"])
    if (
        not _identifier(room_id)
        or name is None
        or not _identifier(body["home_install_id"])
        or not _identifier(body["authority_gateway_id"])
    ):
        return None
    if (
        type(body["authority_epoch"]) is not int
        or body["authority_epoch"] < 1
        or type(body["expires_at"]) is not int
    ):
        return None
    people, agents, places = body["people"], body["agents"], body["slots"]
    if (
        not isinstance(people, list)
        or len(people) > MAX_LINKS - 1
        or not all(room_links._checked_name(person) == person for person in people)
    ):
        return None
    if (
        not isinstance(agents, list)
        or not 1 <= len(agents) <= MAX_AGENTS - 1
        or not all(
            isinstance(agent, dict)
            and set(agent) == {"handle", "display_name"}
            and _handle(agent["handle"])
            and _label(agent["display_name"]) == agent["display_name"]
            for agent in agents
        )
    ):
        return None
    if (
        not isinstance(places, list)
        or not 1 <= len(places) <= MAX_AGENTS - 1
        or not all(_identifier(place) for place in places)
        or len(set(places)) != len(places)
    ):
        return None
    return {
        "room_id": room_id,
        "name": name,
        "home_install_id": body["home_install_id"],
        "authority_gateway_id": body["authority_gateway_id"],
        "authority_epoch": body["authority_epoch"],
        "people": people,
        "agents": agents,
        "slots": places,
        "expires_at": body["expires_at"],
    }


_JOIN_FIELDS = frozenset({"member_id", "profile", "handle", "display_name", "grant", "catalog"})


_DIGEST = re.compile(r"[0-9a-f]{64}")


MAX_CATALOG_BYTES = 16 * 1024


def _answer_from(body: Any) -> dict[str, Any] | None:
    """A room.answer's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "room_id", "join"}
        or type(body["v"]) is not int
        or body["v"] != VERSION
        or not _identifier(body["room_id"])
    ):
        return None
    join = body["join"]
    if not isinstance(join, list) or len(join) > MAX_AGENTS - 1:
        return None
    for agent in join:
        if (
            not isinstance(agent, dict)
            or set(agent) != _JOIN_FIELDS
            or not _identifier(agent["member_id"])
            or not (
                isinstance(agent["profile"], str) and room_bridge.PROFILE.match(agent["profile"])
            )
            or not _handle(agent["handle"])
            or _label(agent["display_name"]) != agent["display_name"]
            or not isinstance(agent["grant"], str)
            or room_bridge.grant_scope(agent["grant"]) is None
            or not _catalog(agent["catalog"])
        ):
            return None
    if (
        len({agent["member_id"] for agent in join}) != len(join)
        or len({agent["handle"].casefold() for agent in join}) != len(join)
        or len({agent["profile"] for agent in join}) != len(join)
    ):
        return None
    return {"room_id": body["room_id"], "join": join}


_MEMBER_FIELDS = frozenset({"member_id", "handle", "display_name", "owner"})


def _start_from(body: Any) -> dict[str, Any] | None:
    """A room.start's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or type(body.get("v")) is not int
        or body["v"] != VERSION
        or not _identifier(body.get("room_id"))
    ):
        return None
    if set(body) == {"v", "room_id", "cancelled", "reason"}:
        return (
            dict(body)
            if body["cancelled"] is True
            and isinstance(body["reason"], str)
            and CODE.fullmatch(body["reason"])
            else None
        )
    # A Just me guest is told what the home calls them ("you"), since no member of theirs says.
    if (
        set(body) - {"you"} != {"v", "room_id", "started_at", "members"}
        or type(body["started_at"]) is not int
        or ("you" in body and room_links._checked_name(body["you"]) != body["you"])
    ):
        return None
    members = body["members"]
    if (
        not isinstance(members, list)
        or not 2 <= len(members) <= MAX_AGENTS
        or not all(
            isinstance(member, dict)
            and set(member) == _MEMBER_FIELDS
            and _identifier(member["member_id"])
            and _handle(member["handle"])
            and _label(member["display_name"]) == member["display_name"]
            and (
                member["owner"] is None
                or room_links._checked_name(member["owner"]) == member["owner"]
            )
            for member in members
        )
    ):
        return None
    # Each member once, by its id and its handle (R12).
    if len({member["member_id"] for member in members}) != len(members) or len(
        {member["handle"].casefold() for member in members}
    ) != len(members):
        return None
    return dict(body)


def _grant_from(body: Any) -> dict[str, Any] | None:
    """A room.grant's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "room_id", "member_id", "grant"}
        or type(body["v"]) is not int
        or body["v"] != VERSION
        or not _identifier(body["room_id"])
        or not _identifier(body["member_id"])
        or not isinstance(body["grant"], str)
        or room_bridge.grant_scope(body["grant"]) is None
    ):
        return None
    return dict(body)


def _leave_from(body: Any) -> dict[str, Any] | None:
    """A room.leave's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "room_id", "member_ids"}
        or type(body["v"]) is not int
        or body["v"] != VERSION
        or not _identifier(body["room_id"])
        or not _member_ids(body["member_ids"])
    ):
        return None
    return dict(body)


def _person_from(body: Any) -> dict[str, Any] | None:
    """A room.person's body, or None when it isn't one: {v, room_id, in}, with a reason only on the home's
    {in: false}."""
    if (
        not isinstance(body, dict)
        or type(body.get("v")) is not int
        or body["v"] != VERSION
        or not _identifier(body.get("room_id"))
        or not isinstance(body.get("in"), bool)
    ):
        return None
    if set(body) == {"v", "room_id", "in"}:
        return dict(body)
    if (
        set(body) == {"v", "room_id", "in", "reason"}
        and body["in"] is False
        and isinstance(body["reason"], str)
        and CODE.fullmatch(body["reason"])
    ):
        return dict(body)
    return None


def _ended_from(body: Any) -> dict[str, Any] | None:
    """A room.ended's body, or None when it isn't one."""
    if (
        not isinstance(body, dict)
        or set(body) != {"v", "room_id", "reason", "member_ids"}
        or type(body["v"]) is not int
        or body["v"] != VERSION
        or not _identifier(body["room_id"])
        or not isinstance(body["reason"], str)
        or body["reason"] not in ENDED_REASONS
        or not _member_ids(body["member_ids"])
    ):
        return None
    return dict(body)


def _member_ids(value: Any) -> bool:
    """One to five member ids, each once: a person's agents in a room."""
    return (
        isinstance(value, list)
        and 1 <= len(value) <= MAX_AGENTS - 1
        and all(_identifier(member_id) for member_id in value)
        and len(set(value)) == len(value)
    )


def _catalog(value: Any) -> bool:
    """A catalog a room over a Link can use: RoomLink direct, text, its digests sha256 (plan ruling 6)."""
    if not isinstance(value, dict):
        return False
    try:
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > MAX_CATALOG_BYTES:
            return False
    except (TypeError, ValueError, RecursionError):
        return False
    policy = value.get("execution_policy")
    return (
        _identifier(value.get("installation_id"))
        and isinstance(value.get("link_modes"), list)
        and "direct" in value["link_modes"]
        and value.get("text") is True
        and isinstance(value.get("catalog_digest"), str)
        and bool(_DIGEST.fullmatch(value["catalog_digest"]))
        and isinstance(policy, dict)
        and isinstance(policy.get("policy_digest"), str)
        and bool(_DIGEST.fullmatch(policy["policy_digest"]))
    )


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(room_bridge.IDENTIFIER.match(value))


def _handle(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(HANDLE.fullmatch(value))
        and value.casefold() not in RESERVED
    )


def _label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    label = value.strip()
    return label if 1 <= len(label) <= LABEL_MAX and label.isprintable() else None


def _room_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name if 1 <= len(name) <= NAME_MAX and name.isprintable() else None


def _room_name(value: Any) -> str:
    name = _room_label(value)
    if name is None:
        raise RoomsError("bad_name", f"A room's name is 1 to {NAME_MAX} characters, on one line")
    return name


def _where(value: Any) -> dict[str, Any]:
    """Where a draft starts: ``{"kind": "legacy"}``, ``{"kind": "canonical", "home", "subject"}`` or
    ``{"kind": "any"}`` (room_start.py)."""
    if (
        isinstance(value, dict)
        and value.get("kind") in ("legacy", "any")
        and set(value) == {"kind"}
    ):
        return dict(value)
    if (
        isinstance(value, dict)
        and value.get("kind") == "canonical"
        and set(value) == {"kind", "home", "subject"}
        and isinstance(value["home"], str)
        and value["home"]
        and isinstance(value["subject"], str)
        and value["subject"]
    ):
        return dict(value)
    raise RoomsError("bad_service", "That isn't a room service this plugin starts rooms in", 500)
