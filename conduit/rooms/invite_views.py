"""Validate room agents and render invitation cards."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    room_bridge,
    room_choices,
)
from .invite_state import (
    _invite_status,
    _just_me_can_start,
    _members,
)
from .invite_words import (
    PERSON,
    people_key,
)
from .room_membership import (
    LABEL_MAX,
    MAX_AGENTS,
    RoomsError,
    _handle,
    _label,
)

if TYPE_CHECKING:
    from .room_invites import Rooms


def _agents(rooms: Rooms, agents: Any, *, minimum: int) -> list[dict[str, Any]]:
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
        if profile not in _profiles(rooms):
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


def _choose(rooms: Rooms, profile: str, room_id: str, choices: Any, people: list[str]) -> None:
    store = room_choices.ChoicesStore(rooms.profile_home(profile), clock=rooms.clock)
    store.set(
        room_id,
        choices if choices is not None else _filled(rooms, profile, room_id, people),
        people=people,
    )


def _filled(
    rooms: Rooms, profile: str, room_id: str, people: list[str]
) -> room_choices.RoomChoices:
    store = room_choices.ChoicesStore(rooms.profile_home(profile), clock=rooms.clock)
    if store.saved(room_id):
        return store.get(room_id)
    last = store.last_with(people)
    return last if last is not None else store.defaults()


def _profiles(rooms: Rooms) -> list[str]:
    """This installation's profiles: the default, and each named one Hermes keeps (a folder under
    profiles/ with something that marks it one, hermes_constants.named_profile_has_identity)."""
    found = ["default"]
    try:
        entries = sorted((rooms.root / "profiles").iterdir())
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


def _profile_home(rooms: Rooms, profile: str) -> Path:
    # Where Hermes keeps a profile (hermes_cli.profiles.get_profile_dir).
    return rooms.root if profile == "default" else rooms.root / "profiles" / profile


def _shown_invite(rooms: Rooms, invite: dict[str, Any]) -> dict[str, Any]:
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
        "status": _invite_status(invite, int(rooms.clock())),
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
                "choices": _filled(rooms, profile, invite["room_id"], people).as_dict(),
            }
            for profile in _profiles(rooms)
        ],
        "reason": invite["reason"],
        # Taken off Group Chats on every phone (remove_invite).
        "removed": bool(invite.get("removed")),
        # Joined with no agents, and whether the home's plugin takes that (PERSON).
        "just_me": bool(invite.get("just_me")),
        "just_me_offered": PERSON in ((rooms.link(invite["link"]) or {}).get("kinds") or ())
        and _just_me_can_start(invite),
    }


def _shown_draft(rooms: Rooms, room_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    now = int(rooms.clock())
    status = (
        "ended" if draft["status"] == "waiting" and now >= draft["expires_at"] else draft["status"]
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
        "removed": sorted(member_id for member_id, kept in statuses.items() if kept == "removed"),
        "members": None if draft["members"] is None else _members(draft),
    }


_PROFILE_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
