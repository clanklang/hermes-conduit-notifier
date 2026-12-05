"""Identify members and rooms reached through the owner's own Links."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Hermes' rule for a room member's handle (hosted_rooms_common.IDENTIFIER_RE).
_HANDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


def _own_inputs(home: Path) -> tuple:
    """links.json's and rooms.json's size and time: a write to either changes them."""
    from . import room_identity, room_invites, room_links

    root = room_identity.root_home(home)

    def stamp(path: Path) -> tuple:
        try:
            info = path.stat()
        except OSError:
            return (None, None)
        return (info.st_mtime_ns, info.st_size)

    return (
        stamp(root / room_links.DIRECTORY / room_links.FILE_NAME),
        stamp(root / room_invites.DIRECTORY / room_invites.FILE_NAME),
    )


def own_guest_room(root: Any, room_id: str, link_id: str | None = None) -> bool:
    """Whether a room another Hermes hosts, which this one's agents are in, is
    only the owner's own Hermes: the room's bridge (room_bridge_member) then
    runs their turns there as at home, with no turns a day and no sitting out.
    ``link_id``, when given, must be the Link the room came over. Anything
    that can't be read says no."""
    from . import room_links

    try:
        own = room_links.own_links(Path(root))
        if link_id is not None and link_id not in own:
            return False
        return bool(own) and _own_guest_room(Path(root), room_id, own)
    except Exception:
        logger.debug(
            "conduit_push: couldn't tell whether room %s is only the owner's own Hermes",
            room_id,
            exc_info=True,
        )
        return False


def _own_guest_room(root: Path, room_id: str, own: frozenset[str]) -> bool:
    """A member's Hermes knows the room by the invite it joined it from: its home's Link, and the other people
    invited, by name. Only a room with no one else invited is the owner's own; one with a third Hermes, even
    another of the owner's, keeps the rules here (its names say nothing of whose it is)."""
    from . import room_invites

    invites = [
        invite
        for key, invite in room_invites.Store(root).read()["invites"].items()
        if isinstance(invite, dict) and key.rsplit("/", 1)[-1] == room_id
    ]
    return bool(invites) and all(
        invite.get("link") in own and invite.get("people") == [] for invite in invites
    )


def _just_me_links(room_id: str, home: Path) -> tuple[str, ...] | None:
    """The Links of the people in a started room this Hermes hosts with no agents ("Just me"); None when
    rooms.json can't be read, which counts as someone being there, so the owner's rules hold rather than lapse."""
    from . import (  # room_invites imports far more than the rules need
        room_copies,
        room_identity,
        room_invites,
    )

    try:
        draft = room_invites.Store(room_identity.root_home(home)).read()["drafts"].get(room_id)
    except Exception:
        logger.debug("conduit_push: couldn't read rooms.json for room %s", room_id, exc_info=True)
        return None
    if draft is None or draft.get("status") != "started":
        return ()
    return tuple(room_copies.just_me(draft))


def _just_me_in(room_id: str, home: Path) -> bool:
    """Whether a started room this Hermes hosts has someone in it with no agents ("Just me"). A rooms.json that
    can't be read counts as someone being there, so the owner's rules hold rather than lapse."""
    from . import (  # room_invites imports far more than the rules need
        room_copies,
        room_identity,
        room_invites,
    )

    try:
        draft = room_invites.Store(room_identity.root_home(home)).read()["drafts"].get(room_id)
    except Exception:
        logger.debug("conduit_push: couldn't read rooms.json for room %s", room_id, exc_info=True)
        return True
    return (
        draft is not None and draft.get("status") == "started" and bool(room_copies.just_me(draft))
    )


def _peer_ids(members: list[Any] | None) -> tuple[str, ...]:
    """The peer id of each member another installation runs, in ``_others``' order ("" for one without)."""
    peers: list[str] = []
    for member in members or ():
        target = member.get("target") if isinstance(member, dict) else None
        if isinstance(target, dict) and target.get("kind") == "peer":
            peers.append(str(target.get("peer_id") or ""))
    return tuple(peers)


def _others(members: list[Any] | None) -> tuple[str, ...]:
    """The handles of the members another installation runs. A handle is
    the other host's text, so one not shaped like Hermes' handles is never
    shown to the model."""
    handles: list[str] = []
    for member in members or ():
        target = member.get("target") if isinstance(member, dict) else None
        if isinstance(target, dict) and target.get("kind") == "peer":
            handle = str(member.get("handle") or member.get("member_id") or "").strip().lstrip("@")
            handles.append(handle if _HANDLE.fullmatch(handle) else "another agent")
    return tuple(handles)
