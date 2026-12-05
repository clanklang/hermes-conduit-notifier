"""Read and dispatch mailbox envelopes."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING

from ... import sealing  # ty: ignore[import-not-found]
from . import room_envelope, room_identity, room_mailbox
from .link_protocol import (
    Received,
    _invite_sender,
    _is_token,
    _key_of,
    _link_sender,
    _own_from,
    _peer_from,
    _peer_mailbox,
)
from .link_records import (
    ACCEPT,
    CONFIRM,
    HOLD_S,
    OWN,
    REMOVE,
    _clean_up,
    _forget,
    _outgoing,
    _resend_own,
    _status,
)

if TYPE_CHECKING:
    from .room_links import LinkLoop

from .link_state import logger

MAX_SEEN = 512
MAX_PAGES = 20
HANDLER_TRIES = 3
MAILBOX_SKEW_S = room_mailbox.SIGNATURE_WINDOW_S


def _read(
    self: LinkLoop, identity: room_identity.Identity, mailbox: room_mailbox.Mailbox, wait: int
) -> bool:
    """Reads the inbox a page at a time: True once a read found it empty."""
    store = self.links._store
    after = store.read()["mailbox"].get("after", 0)
    for page_number in range(MAX_PAGES):
        try:
            page, _ = mailbox.fetch(after=after, wait=wait if page_number == 0 else 0)
        except room_mailbox.MailboxError as exc:
            if exc.code != "unauthorized":
                raise
            # The inbox is gone (90 idle days, or the mailbox was reset).
            self.links._registered(mailbox, force=True)
            after = 0
            page, _ = mailbox.fetch(after=after)
        if not page:
            return True
        last = after
        for delivered in page:
            if not _handle(self, identity, delivered):
                break
            last = delivered.seq
        if last != after:
            mailbox.ack(through=last)
            with store.update() as state:
                if state["mailbox"].get("inbox") == identity.inbox:
                    state["mailbox"]["after"] = last
            after = last
        if last != page[-1].seq:
            return False
    return False


def _handle(
    self: LinkLoop, identity: room_identity.Identity, delivered: room_mailbox.Delivered
) -> bool:
    """Handles one envelope: False to read it again on the next pass."""
    try:
        header = room_envelope.peek(delivered.body)
    except room_envelope.EnvelopeError as exc:
        logger.info(
            "Linked Rooms dropped something in its inbox that isn't an envelope (%s)", exc.code
        )
        return True
    try:
        if delivered.sender.startswith("i-"):
            _on_accept(self, identity, delivered, header)
            return True
        if delivered.sender == _link_sender(header.link):
            return _on_link(self, identity, delivered, header)
    except (ValueError, TypeError, LookupError, AttributeError) as exc:
        # Something in it this plugin didn't expect: it goes, rather than
        # hold up everything behind it. Only the error's type is logged,
        # as its message can quote the envelope.
        logger.warning(
            "Linked Rooms dropped a %s it couldn't handle (%s)", header.kind, type(exc).__name__
        )
        return True
    logger.info("Linked Rooms dropped an envelope whose Link isn't its sender's")
    return True


def _on_accept(
    self: LinkLoop,
    identity: room_identity.Identity,
    delivered: room_mailbox.Delivered,
    header: room_envelope.Header,
) -> None:
    invite_id = delivered.sender[2:]
    if header.kind != ACCEPT:
        logger.info("Linked Rooms dropped a %s sent with an invite", header.kind)
        return
    try:
        opened = room_envelope.open_envelope(identity, delivered.body)
    except room_envelope.EnvelopeError as exc:
        logger.info("Linked Rooms dropped an accept that didn't check (%s)", exc.code)
        return
    accept = self._accept(opened.body)
    if accept is None or accept["invite"] != invite_id:
        logger.info("Linked Rooms dropped an accept that isn't one")
        return
    now, link_id = int(self.clock()), header.link
    with self.links._store.update() as state:
        link = state["links"].get(link_id)
        if link is not None:
            # Read again after a crash: what it asked for is already done.
            if link.get("invite") != invite_id or _key_of(link, "sign") != accept["sign"]:
                logger.info("Linked Rooms dropped an accept for a Link id it already has")
            return
        invite = state["invites"].get(invite_id)
        if invite is None:
            logger.info(
                "Linked Rooms dropped an accept for an invite that's been used or taken back"
            )
            return
        if not hmac.compare_digest(
            accept["invite_token"].encode("utf-8"), invite["token"].encode("utf-8")
        ):
            logger.info("Linked Rooms dropped an accept without its invite's token")
            return
        # The mailbox's time, not this host's: an inviter whose Hermes was
        # off still answers an accept that came in time.
        if delivered.received_at > invite["expires_at"]:
            logger.info("Linked Rooms dropped an accept that came after its invite ran out")
            return
        mine = self.links._mailbox_url(state)
        mailbox_url = _peer_mailbox(accept["mailbox"], mine)
        if mailbox_url is None:
            logger.info(
                "Linked Rooms dropped an accept naming a mailbox on someone's own computer or network"
            )
            return
        # Someone already linked from that Hermes lost their side, or took
        # it back, and linked again: this Link replaces theirs. One this
        # Hermes waits on as the acceptor stays: their invite and this one
        # crossed, and their Hermes keeps both Links too.
        for other_id, other in list(state["links"].items()):
            if _key_of(other, "sign") == accept["sign"] and not (
                other["role"] == "acceptor" and _status(other, now) == "waiting"
            ):
                _forget(state, other_id, now)
        if len(state["links"]) >= self._max_links():
            logger.warning(
                "Linked Rooms dropped an accept: this Hermes has %d Links", self._max_links()
            )
            return
        my_token = room_mailbox.new_token()
        link = state["links"][link_id] = {
            "name": accept["name"],
            "sign": sealing.b64u(accept["sign"]),
            "seal": sealing.b64u(accept["seal"]),
            "inbox": room_identity.inbox_id(accept["sign"]),
            "mailbox": mailbox_url,
            "status": "waiting",
            "role": "inviter",
            "send_token": accept["token"],
            "my_token": my_token,
            "sender_up": False,
            "created_at": now,
            "invite": invite_id,
            "seen": {},
        }
        del state["invites"][invite_id]
        # The flush deletes the invite's sender, with anything else left
        # with it (this accept is acked by then), then puts the Link's
        # own and sends the confirm.
        # With this Hermes' mailbox: the invite's could have been changed on
        # its way, and the confirm is signed.
        state["outbox"].append(
            _outgoing(CONFIRM, link_id, link, {"token": my_token, "mailbox": mine}, now)
        )
        _clean_up(state, _invite_sender(invite_id), now)


def _on_link(
    self: LinkLoop,
    identity: room_identity.Identity,
    delivered: room_mailbox.Delivered,
    header: room_envelope.Header,
) -> bool:
    store, link_id = self.links._store, header.link
    link = store.read()["links"].get(link_id)
    if link is None:
        logger.info("Linked Rooms dropped an envelope for a Link this Hermes doesn't have")
        return True
    try:
        opened = room_envelope.open_envelope(
            identity, delivered.body, sender_sign=_key_of(link, "sign")
        )
    except room_envelope.EnvelopeError as exc:
        logger.info(
            "Linked Rooms dropped an envelope for Link %s that didn't check (%s)",
            link_id,
            exc.code,
        )
        return True
    now, kind = int(self.clock()), header.kind
    if kind == CONFIRM:
        token = opened.body.get("token")
        with store.update() as state:
            link = state["links"].get(link_id)
            if (
                link is not None
                and link["role"] == "acceptor"
                and link["status"] == "waiting"
                and _is_token(token)
            ):
                link.update(status="linked", send_token=token)
                # The inviter's Hermes names its own mailbox, which the
                # invite only said.
                mailbox_url = _peer_mailbox(
                    opened.body.get("mailbox"), self.links._mailbox_url(state)
                )
                if mailbox_url is not None:
                    link["mailbox"] = mailbox_url
                else:
                    logger.info(
                        "Linked Rooms kept the invite's mailbox for Link %s: its confirm named none "
                        "this Hermes calls",
                        link_id,
                    )
                # A copy of the accept still to go is answered.
                state["outbox"] = [
                    item for item in state["outbox"] if item["id"] != f"accept.{link_id}"
                ]
                if link.pop("leaving", False):
                    # Unlinked while it waited: the inviter's Hermes,
                    # which took it as linked, hears now.
                    _forget(state, link_id, now)
                    state["outbox"].append(_outgoing(REMOVE, link_id, link, {}, now))
        return True
    if kind == REMOVE:
        with store.update() as state:
            if link_id in state["links"]:
                _forget(state, link_id, now)
        return True
    if kind == "link.hello":
        peer = _peer_from(opened.body)
        if peer is None:
            logger.info("Linked Rooms dropped a link.hello from Link %s that isn't one", link_id)
            return True
        with store.update() as state:
            link = state["links"].get(link_id)
            if link is not None:
                before = link.get("peer") if isinstance(link.get("peer"), dict) else {}
                link["peer"] = {**peer, "at": now}
                if (
                    before.get("plugin") != peer["plugin"]
                    and link.get("own_seq")
                    and link["status"] == "linked"
                    and not link.get("leaving")
                ):
                    # Updated, it may take what its older plugin dropped.
                    _resend_own(state, link_id, link, now)
        return True
    if kind == OWN:
        said = _own_from(opened.body)
        if said is None:
            logger.info("Linked Rooms dropped a link.own from Link %s that isn't one", link_id)
            return True
        with store.update() as state:
            link = state["links"].get(link_id)
            if link is not None and link["status"] == "linked":
                known = link.get("peer_own") if isinstance(link.get("peer_own"), dict) else {}
                held = int(known.get("seq") or 0)
                # A later seq wins. The same seq twice comes only from a
                # links.json restored on the other side within a second:
                # then unmarked wins, so the room rules come back rather
                # than stay lifted.
                if said["seq"] > held or (
                    said["seq"] == held and not said["own"] and known.get("own") is True
                ):
                    link["peer_own"] = {**said, "at": now}
        return True
    handler = self._handlers().get(kind)
    if link["status"] != "linked":
        logger.info(
            "Linked Rooms dropped a %s envelope for Link %s, which isn't confirmed",
            kind,
            link_id,
        )
        return True
    if handler is None:
        logger.info(
            "Linked Rooms dropped a %s envelope: nothing on this Hermes handles that kind", kind
        )
        if not kind.startswith("link."):
            # A newer plugin's kind: the Link says to update this one (_behind).
            with store.update() as state:
                known = state["links"].get(link_id)
                if known is not None:
                    known["unheard"] = {"kind": kind, "at": now}
        return True
    if header.id in link.get("seen", {}):
        return True
    key = f"{link_id}/{header.id}"
    try:
        handler(
            Received(
                link_id=link_id,
                kind=kind,
                message_id=header.id,
                at=header.at,
                body=opened.body,
                age=delivered.age,
                root=self.root,
            )
        )
    except Exception:
        tries = self._failures.get(key, 0) + 1
        if tries < HANDLER_TRIES:
            self._failures[key] = tries
            logger.warning(
                "Linked Rooms' handler for %s failed; it tries again on the next pass",
                kind,
                exc_info=True,
            )
            return False
        logger.warning(
            "Linked Rooms' handler for %s failed %d times; the envelope is dropped",
            kind,
            tries,
            exc_info=True,
        )
    self._failures.pop(key, None)
    with store.update() as state:
        link = state["links"].get(link_id)
        if link is not None:
            seen = {
                message_id: at
                for message_id, at in link.get("seen", {}).items()
                if at > now - HOLD_S
            }
            seen[header.id] = now
            link["seen"] = dict(sorted(seen.items(), key=lambda item: item[1])[-MAX_SEEN:])
    return True


def _run_out(self: LinkLoop, read_at: int) -> bool:
    # Only once a read found the inbox empty, and only what had run out
    # when it began: an accept still waiting there, or one that came in
    # time while the pass made its mailbox calls, would go with its
    # invite's sender, and a confirm with the sender of the Link it's for.
    now = int(self.clock())
    with self.links._store.update() as state:
        expired = [
            invite_id
            for invite_id, invite in state["invites"].items()
            if invite["expires_at"] + MAILBOX_SKEW_S < read_at
        ]
        for invite_id in expired:
            del state["invites"][invite_id]
            _clean_up(state, _invite_sender(invite_id), now)
        # Unlinked while they waited, and no confirm came while one could.
        unanswered = [
            link_id
            for link_id, link in state["links"].items()
            if link.get("leaving") and _status(link, read_at) == "unanswered"
        ]
        for link_id in unanswered:
            _forget(state, link_id, now)
    return bool(expired or unanswered)
