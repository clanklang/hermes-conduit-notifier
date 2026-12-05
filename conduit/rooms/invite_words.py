"""Names and limits shared across room invitation operations."""

from typing import Any

from . import room_links
from .invite_starts import peer_id

INVITE, ANSWER = "room.invite", "room.answer"
LEAVE, ENDED = "room.leave", "room.ended"
# A home that doesn't advertise this kind can't take a join without agents.
PERSON = "room.person"
MAX_DRAFTS = 20
MAX_INVITES = 50
PERSON_MAX = room_links.NAME_MAX


def slots(link_id: str, count: int) -> list[str]:
    """The member ids a Link's agents take in a room this Hermes hosts: never one of its profiles' (they start
    with ``l`` and a hex digest), and never another Link's."""
    return [f"{peer_id(link_id)}-{n}" for n in range(1, count + 1)]


def people_key(link_ids: Any = (), names: Any = ()) -> list[str]:
    """Who else is in a room, as the room choices remember it (decision 9): the Links, and the other people
    by name."""
    return sorted(
        {
            *(f"link:{link_id}" for link_id in link_ids),
            *(f"name:{name.casefold()}" for name in names),
        }
    )
