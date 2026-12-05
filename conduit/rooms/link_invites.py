"""Create, inspect and accept installation link invitations."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ... import sealing  # ty: ignore[import-not-found]
from . import link_outbox, room_envelope, room_identity, room_mailbox
from .link_protocol import (
    INVITE_TTL_S,
    URL_PREFIX,
    _invite_sender,
    _key_of,
    _link_error,
    _name,
    _new_id,
    _peer_mailbox,
    _words,
    parse_invite,
)
from .link_records import (
    ACCEPT,
    _accept_went,
    _accepted,
    _clean_up,
    _forget,
    _linked_with,
    _outgoing,
    _status,
)
from .link_state import VERSION, LinkError

if TYPE_CHECKING:
    from .room_links import Links


class AcceptKept(LinkError):
    """The link waits while the loop retries an accept."""


def invite(links: Links, name: Any, *, max_invites: int, max_links: int) -> dict[str, Any]:
    """A new invite: ``{url, invite: {id, name, expires_at}, words}``,
    ``words`` this Hermes' own. ``name`` is who the other person sees
    it's from."""
    name = _name(name)
    identity = links._identity()
    # First, so a plugin install that can't show them makes no invite.
    words = _words(identity.signing_public, identity.sealing_public)
    now = int(links.clock())
    invite_id, token = _new_id(9), room_mailbox.new_token()
    with links._store.update() as state:
        if _waiting_invites(state, now) >= max_invites:
            raise LinkError(
                "too_many_invites",
                f"{max_invites} invites are already waiting; cancel one, or "
                "wait for one to be used or run out",
                409,
            )
        if _places_held(state) >= max_links:
            raise _too_many_links(state, now, max_links)
        url = links._mailbox_url(state)
        state["invites"][invite_id] = {
            "name": name,
            "token": token,
            "created_at": now,
            "expires_at": now + INVITE_TTL_S,
        }
    called = False
    try:
        mailbox = links._mailbox(identity, url)
        with links._sending():
            called = True  # a new inbox gets every sender this Hermes gave out, this invite's too
            links._registered(mailbox)
            # Not once it's cancelled: the cancel's delete may have gone.
            if invite_id in links._store.read()["invites"]:
                links._owner_call(
                    mailbox, lambda: mailbox.put_sender(_invite_sender(invite_id), token)
                )
    except (room_mailbox.MailboxError, LinkError, OSError) as exc:
        with links._store.update() as state:
            state["invites"].pop(invite_id, None)
            if called:
                # The mailbox may have put its sender without answering.
                _clean_up(state, _invite_sender(invite_id), int(links.clock()))
        if isinstance(exc, room_mailbox.MailboxError) and not exc.retryable:
            # It answered, so the senders still to go go now, as after a
            # refused accept: an inbox with as many as the mailbox keeps
            # takes this one when it's asked again.
            links._flush_quietly()
        raise _link_error(exc) from None
    expires_at = now + INVITE_TTL_S
    payload = {
        "v": VERSION,
        "name": name,
        "sign": sealing.b64u(identity.signing_public),
        "seal": sealing.b64u(identity.sealing_public),
        "mailbox": mailbox.url,
        "invite": invite_id,
        "token": token,
        "exp": expires_at,
    }
    encoded = sealing.b64u(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    return {
        "url": URL_PREFIX + encoded,
        "invite": {"id": invite_id, "name": name, "expires_at": expires_at},
        "words": words,
    }


def words(links: Links) -> dict[str, Any]:
    """This installation's fingerprint words, or None before its first
    invite or accept makes its keys."""
    try:
        identity = room_identity.load(links.root)
    except room_identity.IdentityError as exc:
        raise _link_error(exc) from None
    return {
        "words": None
        if identity is None
        else _words(identity.signing_public, identity.sealing_public),
        "crypto": sealing.crypto_available(),
    }


def preview(links: Links, url: Any) -> dict[str, Any]:
    """What an invite says, before it's accepted: who it's from and their
    fingerprint words, the host of the mailbox it names, whether it ran
    out, whether it's this Hermes' own, and the Link this Hermes already
    has with them, if any. An invite whose mailbox this Hermes won't
    call is refused, as accepting it would be."""
    now = int(links.clock())
    invite = parse_invite(url, now)
    try:
        identity = room_identity.load(links.root)
    except room_identity.IdentityError as exc:
        raise _link_error(exc) from None
    state = links._store.read()
    if _peer_mailbox(invite.mailbox, links._mailbox_url(state)) is None:
        raise _mailbox_refused()
    return {
        "name": invite.name,
        "words": _words(invite.sign, invite.seal),
        "mailbox": room_mailbox.url_host(invite.mailbox),
        "expires_at": invite.expires_at,
        "expired": invite.expires_at <= now,
        "own": identity is not None and identity.signing_public == invite.sign,
        "linked_as": _linked_with(state, invite.sign, now),
    }


def accept(links: Links, url: Any, name: Any, *, max_links: int) -> dict[str, Any]:
    """Accepts an invite, as ``name``: ``{link}``, waiting until the
    inviter's Hermes confirms it. The same invite again, while that Link
    waits, is the same accept, sent now if it hasn't gone. An accept the
    mailbox didn't answer, or couldn't take yet, stays with its Link, and
    goes on a later pass while the invite lasts."""
    now = int(links.clock())
    invite = parse_invite(url, now)
    name = _name(name)
    identity = links._identity()
    # First, so a plugin install that can't show the Link makes no accept.
    _words(invite.sign, invite.seal)
    if identity.signing_public == invite.sign:
        raise LinkError(
            "own_invite",
            "That invite is from this Hermes: it's for the person you're linking with",
        )
    if invite.expires_at <= now:
        raise LinkError("expired", "That invite has run out; ask for a new one", 410)
    link_id, my_token = _new_id(12), room_mailbox.new_token()
    with links._store.update() as state:
        url_mine = links._mailbox_url(state)
        if _peer_mailbox(invite.mailbox, url_mine) is None:
            raise _mailbox_refused()
        again = _accepted(state, invite, now)
        if again is not None:
            link_id = again
            # Unlinked while it waited: accepted again, it waits again.
            state["links"][again].pop("leaving", None)
        else:
            for other_id, other in list(state["links"].items()):
                if _key_of(other, "sign") == invite.sign and not other.get("leaving"):
                    if _status(other, now) != "unanswered":
                        raise LinkError(
                            "already_linked",
                            f"This Hermes is already linked with {other['name']}; "
                            "unlink first to link again",
                            409,
                        )
                    _forget(state, other_id, now)
            if _places_held(state) >= max_links:
                raise _too_many_links(state, now, max_links)
            link = state["links"][link_id] = {
                "name": invite.name,
                "sign": sealing.b64u(invite.sign),
                "seal": sealing.b64u(invite.seal),
                "inbox": room_identity.inbox_id(invite.sign),
                "mailbox": invite.mailbox,
                "status": "waiting",
                "role": "acceptor",
                "send_token": "",
                "my_token": my_token,
                "sender_up": False,
                "created_at": now,
                "invite": invite.id,
                "seen": {},
            }
            # Recorded with the Link, so an accept cut off on its way goes
            # on the loop's next pass. It goes with the invite's token, and
            # not once the invite has run out.
            body = {
                "sign": sealing.b64u(identity.signing_public),
                "seal": sealing.b64u(identity.sealing_public),
                "name": name,
                "mailbox": url_mine,
                "token": my_token,
                "invite": invite.id,
                "invite_token": invite.token,
            }
            state["outbox"].append(
                dict(
                    _outgoing(ACCEPT, link_id, link, body, now),
                    token=invite.token,
                    until=invite.expires_at,
                )
            )
    try:
        mailbox = links._mailbox(identity, url_mine)
        links._registered(mailbox)
        links._send_accept(identity, mailbox, link_id)
    except (room_mailbox.MailboxError, room_envelope.EnvelopeError, LinkError, OSError) as exc:
        # A refusal takes back an accept that can't have reached the
        # inviter: never sent, or refused each time. One the mailbox
        # didn't answer may have, and one it couldn't take yet may go
        # later, as on the loop's pass, so those stay for the loop, unless
        # the invite is used. So does one held up by the send lock: the
        # pass that holds it may be sending it.
        used = getattr(exc, "code", "") == "invite_used"
        waits = isinstance(exc, OSError) or (
            isinstance(exc, room_mailbox.MailboxError) and link_outbox._goes_later(exc)
        )
        if used or (not waits and not _accept_went(links._store.read(), link_id)):
            links._take_back(link_id)
        elif waits:
            error = _link_error(exc)
            raise AcceptKept(
                error.code,
                f"{error}. This Hermes keeps the accept and tries it again while the invite lasts",
                503,
            ) from None
        raise _link_error(exc) from None
    shown = links.get(link_id)
    if shown is None:  # a pass found the invite used while this waited
        raise link_outbox._invite_used()
    return {"link": shown}


def _mailbox_refused() -> LinkError:
    return LinkError(
        "bad_invite",
        "That invite names a mailbox on someone's own computer or network, which this "
        "Hermes doesn't call for an invite",
    )


def _too_many_links(state: dict[str, Any], now: int, max_links: int) -> LinkError:
    message = (
        f"This Hermes keeps up to {max_links} Links, each invite still waiting holding a place for one, and "
        "has none left; unlink one or cancel an invite first"
    )
    # Kept, and not listed, until the loop has read what came for them.
    unlisted = (
        sum(1 for link in state["links"].values() if link.get("leaving"))
        + len(state["invites"])
        - _waiting_invites(state, now)
    )
    if unlisted == 1:
        message += (
            ". One place is held by an invite that ran out or a Link unlinked while it waited, which the "
            "list doesn't show, until Hermes' dashboard has read the mailbox for it"
        )
    elif unlisted:
        message += (
            f". {unlisted} places are held by invites that ran out or Links unlinked while they waited, "
            "which the list doesn't show, until Hermes' dashboard has read the mailbox for them"
        )
    return LinkError("too_many_links", message, 409)


def _waiting_invites(state: dict[str, Any], now: int) -> int:
    return sum(1 for invite in state["invites"].values() if invite["expires_at"] > now)


def _places_held(state: dict[str, Any]) -> int:
    # Each invite kept holds a place for its Link, so an accept for one always
    # finds room: one that ran out is kept until the loop has read what came
    # for it in time.
    return len(state["links"]) + len(state["invites"])
