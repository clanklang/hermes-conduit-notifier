"""Resolve members and linked people in a started room."""

import logging
import sqlite3
from typing import Any

from . import room_copies, room_links, room_posts
from .invite_state import _members
from .room_membership import RoomsError
from .room_state import Store

logger = logging.getLogger(__name__)


def people(root: Any, room_id: Any, strict: bool, *, store: type[Store]) -> dict[str, Any] | None:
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
        state = store(root).read()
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
