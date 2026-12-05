"""Build link views and update mailbox queues and ownership records."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import room_mailbox
from .link_protocol import Invite, _invite_sender, _key_of, _link_sender, _words
from .link_state import VERSION, _Store

logger = logging.getLogger(__name__)

# What the mailbox holds an envelope for. A Link still waiting a day past it
# was never answered: its accept or its confirm expired there.
HOLD_S = 7 * 86400

UNANSWERED_S = HOLD_S + 86400

ACCEPT, CONFIRM, REMOVE = "link.accept", "link.confirm", "link.remove"

# Your own Hermes on both ends (multi-instance plan, Rooms 1): each side says
# whether it marked the Link as its owner's own, with a number that only grows,
# so the later of two changes holds whatever order they arrive in. A Link is
# its owner's own only while both sides say so (``own_links``); a plugin
# before 0.169 drops it, and that side never says so. Sent again with each
# hello, and when the other side's plugin changes, for a side that restored
# an older links.json or was updated to take it.
OWN = "link.own"

UNHEARD_S = 7 * 24 * 3600


def _has_work(state: dict[str, Any]) -> bool:
    return bool(state["invites"] or state["links"] or state["outbox"] or state["cleanup"])


def _forget(state: dict[str, Any], link_id: str, now: int) -> None:
    """Drops a Link here, and its sender at this installation's inbox with
    whatever it left there."""
    state["links"].pop(link_id, None)
    state["outbox"] = [
        item
        for item in state["outbox"]
        if not (item["kind"] in (ACCEPT, CONFIRM) and item["link"] == link_id)
    ]
    _clean_up(state, _link_sender(link_id), now)


def _clean_up(state: dict[str, Any], sender: str, now: int) -> None:
    if all(item["sender"] != sender for item in state["cleanup"]):
        state["cleanup"].append({"sender": sender, "until": now + HOLD_S})


def _outgoing(
    kind: str, link_id: str, link: dict[str, Any], body: dict[str, Any], now: int
) -> dict[str, Any]:
    # Everything the envelope needs, so it can go after the Link is gone.
    return {
        "id": f"{kind.split('.')[-1]}.{link_id}",
        "kind": kind,
        "link": link_id,
        "mailbox": link["mailbox"],
        "inbox": link["inbox"],
        "sign": link["sign"],
        "seal": link["seal"],
        "token": link["send_token"],
        "body": body,
        "until": now + HOLD_S,
    }


def _knows(state: dict[str, Any], mailbox: room_mailbox.Mailbox) -> bool:
    known = state["mailbox"]
    return known.get("url") == mailbox.url and known.get("inbox") == mailbox.identity.inbox


def _senders(state: dict[str, Any], now: int) -> list[tuple[str, str]]:
    senders = [
        (_link_sender(link_id), link["my_token"]) for link_id, link in state["links"].items()
    ]
    senders += [
        (_invite_sender(invite_id), invite["token"])
        for invite_id, invite in state["invites"].items()
        if invite["expires_at"] > now
    ]
    return senders


def _shown(link_id: str, link: dict[str, Any], now: int) -> dict[str, Any]:
    peer = link.get("peer") if isinstance(link.get("peer"), dict) else None
    return {
        "id": link_id,
        "name": link["name"],
        "status": _status(link, now),
        "words": _words(_key_of(link, "sign"), _key_of(link, "seal")),
        "created_at": link["created_at"],
        "plugin": peer["plugin"] if peer else None,
        "kinds": list(peer["kinds"]) if peer else None,
        "behind": _behind(link, now),
        "own": link.get("own") is True,
        "their_own": _their_own(link),
        "own_link": _is_own(link),
    }


def _behind(link: dict[str, Any], now: int) -> str | None:
    """Whose plugin to update for this Link to carry everything: ``theirs``
    when the other side takes fewer kinds than this side said it takes (or
    never said, before plugin 0.167.4), ``yours`` when it sent a kind this side
    doesn't take, None when they match or the Link isn't linked yet. It reads
    what the store keeps, so any process answers it, not only the one whose
    loop registered the handlers."""
    if link["status"] != "linked":
        return None
    hello = link.get("hello")
    mine = (
        set(hello[1])
        if isinstance(hello, list) and len(hello) == 2 and isinstance(hello[1], list)
        else None
    )
    unheard = link.get("unheard")
    if (
        isinstance(unheard, dict)
        and (mine is None or unheard.get("kind") not in mine)
        and now - int(unheard.get("at") or 0) < UNHEARD_S
    ):
        return "yours"
    peer = link.get("peer")
    if not isinstance(peer, dict):
        # Its hello goes on the first pass after the Link is made: give it a few minutes.
        return "theirs" if now - link["created_at"] > 600 else None
    return "theirs" if mine is not None and mine - set(peer["kinds"]) else None


def _queue_own(state: dict[str, Any], link_id: str, link: dict[str, Any], now: int) -> None:
    """Queues what this side says of the Link being its owner's own, in place of one still waiting."""
    state["outbox"] = [
        item for item in state["outbox"] if not (item["kind"] == OWN and item["link"] == link_id)
    ]
    seq = int(link.get("own_seq") or 0)
    item = _outgoing(
        OWN, link_id, link, {"v": VERSION, "own": link.get("own") is True, "seq": seq}, now
    )
    item["id"] = f"own.{link_id}.{seq}.{now}"
    state["outbox"].append(item)


def _resend_own(state: dict[str, Any], link_id: str, link: dict[str, Any], now: int) -> None:
    """Says this side's mark again under a fresh seq: the other side takes only a
    later seq, and after an older links.json comes back the seq here may be
    behind the one it already holds (it says the same mark, so a fresh seq
    can't reorder anything)."""
    link["own_seq"] = _next_own_seq(link, now)
    _queue_own(state, link_id, link, now)


def _next_own_seq(link: dict[str, Any], now: int) -> int:
    """The seq for this side's next link.own: past the last one and past the
    clock's second, so a links.json restored from a backup gets ahead of what
    the other side already holds, even a seq it took this same second. A seq
    that isn't a positive int (a hand-edited file) counts as none."""
    last = link.get("own_seq")
    last = last if type(last) is int and last > 0 else 0
    return max(last, int(now)) + 1


def _their_own(link: dict[str, Any]) -> bool:
    peer_own = link.get("peer_own")
    return isinstance(peer_own, dict) and peer_own.get("own") is True


def _is_own(link: dict[str, Any]) -> bool:
    """Whether both sides marked this Link as their owner's own Hermes."""
    return (
        link.get("status") == "linked"
        and not link.get("leaving")
        and link.get("own") is True
        and _their_own(link)
    )


def own_links(root: Any) -> frozenset[str]:
    """The Links both sides marked as their owner's own Hermes. A links.json
    that can't be read has none: the owner's room rules hold rather than lapse."""
    try:
        state = _Store(Path(root)).read()
    except Exception:
        logger.debug("conduit_push: couldn't read links.json for own Links", exc_info=True)
        return frozenset()
    return frozenset(
        link_id
        for link_id, link in state.get("links", {}).items()
        if isinstance(link, dict) and _is_own(link)
    )


def _status(link: dict[str, Any], now: int) -> str:
    if link["status"] == "linked":
        return "linked"
    return "unanswered" if now - link["created_at"] > UNANSWERED_S else "waiting"


def _linked_with(state: dict[str, Any], sign: bytes, now: int) -> str | None:
    for link_id, link in state["links"].items():
        if (
            _key_of(link, "sign") == sign
            and _status(link, now) != "unanswered"
            and not link.get("leaving")
        ):
            return link_id
    return None


def _accept_went(state: dict[str, Any], link_id: str) -> bool:
    """Whether a waiting Link's accept may have reached the inviter: tried
    without an answer, or gone from the outbox, sent."""
    item = next((item for item in state["outbox"] if item["id"] == f"accept.{link_id}"), None)
    return item is None or bool(item.get("tried"))


def _accepted(state: dict[str, Any], invite: Invite, now: int) -> str | None:
    """The Link this Hermes made accepting ``invite``, while it waits."""
    for link_id, link in state["links"].items():
        if (
            link["role"] == "acceptor"
            and link.get("invite") == invite.id
            and _key_of(link, "sign") == invite.sign
            and _status(link, now) == "waiting"
        ):
            return link_id
    return None
