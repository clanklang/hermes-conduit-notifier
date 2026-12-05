"""Deliver queued link messages and remove obsolete senders."""

from __future__ import annotations

import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import room_envelope, room_identity, room_mailbox
from .link_protocol import (
    _key_of,
    _link_sender,
)
from .link_records import (
    ACCEPT,
    CONFIRM,
    _forget,
)
from .link_state import DIRECTORY, LinkError, logger

if TYPE_CHECKING:
    from .room_links import Links

SEND_LOCK_NAME = ".send.lock"
_send_lock = threading.Lock()
_holding = threading.local()


def flush(self: Links) -> None:
    """Makes the mailbox calls the store has waiting: senders to delete,
    senders to put for new Links, envelopes to send. What fails stays for
    the next time, up to the mailbox's 7-day hold (an accept, until its
    invite runs out), unless the mailbox refused it as it is."""
    state = self._store.read()
    if not (
        any(not link.get("sender_up") for link in state["links"].values())
        or state["outbox"]
        or state["cleanup"]
    ):
        return
    identity = self._identity()
    mailbox = self._mailbox(identity, self._mailbox_url(state))
    with self._sending():
        state = self._store.read()  # what's left now no other pass can be sending it
        # A mailbox that doesn't answer gets no more calls this pass: each
        # waits out its timeout, with the send lock held.
        down: set[str] = set()
        # Old senders go first: an inbox with as many as the mailbox keeps
        # takes a new one once they have.
        for item in state["cleanup"]:
            if mailbox.url in down:
                break
            try:
                mailbox.delete_sender(item["sender"])
            except room_mailbox.MailboxError as exc:
                if exc.code == "unreachable":
                    down.add(mailbox.url)
                # Unauthorized: the inbox is gone, and its senders with it.
                if _goes_later(exc) and int(self.clock()) < item["until"]:
                    logger.info(
                        "Linked Rooms will remove a sender from its inbox later (%s)", exc.code
                    )
                    continue
            with self._store.update() as current:
                current["cleanup"] = [
                    other for other in current["cleanup"] if other["sender"] != item["sender"]
                ]
        for link_id, link in state["links"].items():
            if not link.get("sender_up") and mailbox.url not in down:
                self._owner_call(
                    mailbox,
                    lambda link_id=link_id, link=link: mailbox.put_sender(
                        _link_sender(link_id), link["my_token"]
                    ),
                )
                self._mark_sender_up(link_id)
        for item in state["outbox"]:
            if item["mailbox"] not in down:
                _deliver(self, identity, item, down, mailbox.url)


def _drop_expired_cleanup(self: Links, code: str) -> None:
    """Forgets the senders to delete whose hold has passed, for a pass
    that the mailbox's refusal ``code`` (unreachable, rate_limited, a
    server error...) kept from finishing: `flush` makes its one attempt
    when the mailbox answers normally, and the mailbox doesn't expire a
    sender on its own, so only a mailbox that keeps refusing keeps them
    (and its URL) for ever."""
    now = int(self.clock())
    if not any(item["until"] <= now for item in self._store.read()["cleanup"]):
        return
    with self._store.update() as current:
        for item in current["cleanup"]:
            if item["until"] <= now:
                logger.info(
                    "Linked Rooms gave up removing sender %s from a mailbox that keeps refusing (%s): %d s past its hold",
                    item["sender"],
                    code,
                    now - item["until"],
                )
        current["cleanup"] = [item for item in current["cleanup"] if item["until"] > now]


@contextmanager
def _sending(self: Links) -> Generator[None]:
    """Held while what the store has waiting is sent, and while senders
    are put: one thread of one process at a time, so an accept and the
    loop's pass never both send the same envelope, and no sender is put
    after a cancel or an unlink has deleted it. A thread that holds it
    has it already when it takes it again (an inbox made again while it
    sends)."""
    holding = _holding.__dict__.setdefault("roots", set())
    if self.root in holding:
        yield
        return
    directory = self.root / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _send_lock,
        open(directory / SEND_LOCK_NAME, "a+b") as handle,
        room_identity._exclusive(handle),
    ):
        holding.add(self.root)
        try:
            yield
        finally:
            holding.discard(self.root)


def _send_accept(
    self: Links, identity: room_identity.Identity, mailbox: room_mailbox.Mailbox, link_id: str
) -> None:
    """Puts a new Link's sender and sends its accept, unless a pass did
    while this waited. Raises LinkError("invite_used") when the
    inviter's mailbox refuses its first try."""
    with self._sending():
        state = self._store.read()
        link = state["links"].get(link_id)
        item = next((item for item in state["outbox"] if item["id"] == f"accept.{link_id}"), None)
        if link is None or item is None:
            return
        if not link.get("sender_up"):
            # Up before the accept goes, so the confirm has somewhere to land.
            self._owner_call(
                mailbox,
                lambda link_id=link_id, link=link: mailbox.put_sender(
                    _link_sender(link_id), link["my_token"]
                ),
            )
            self._mark_sender_up(link_id)
        earlier = bool(item.get("tried"))
        try:
            self._send_outgoing(identity, item, mailbox.url)
        except room_mailbox.MailboxError as exc:
            if exc.code != "unauthorized":
                raise
            if not earlier:
                raise _invite_used() from None
            # An earlier try may have reached the inviter, whose Hermes
            # then used the invite answering it: the Link waits for that.
            _give_up(self, item, int(self.clock()), exc.code, keep_link=True)
            return
        _drop_outgoing(self, item)


def _deliver(
    self: Links, identity: room_identity.Identity, item: dict[str, Any], down: set[str], own: str
) -> None:
    now = int(self.clock())
    # An accept tried before without an answer may have reached the
    # inviter, whose Hermes then used the invite answering it, so its Link
    # waits for the confirm (and reads unanswered after 8 days without
    # one). Never sent, or refused each time it went, it can't have.
    earlier = bool(item.get("tried"))
    if item["kind"] in (ACCEPT, CONFIRM):
        link = self._store.read()["links"].get(item["link"])
        if link is None:
            _drop_outgoing(self, item)
            return
        if not link.get("sender_up"):
            return  # it hands out a token for a sender that isn't up yet
        if item["kind"] == ACCEPT and now >= item["until"]:
            _give_up(self, item, now, "its invite ran out", keep_link=earlier)
            return
    try:
        self._send_outgoing(identity, item, own)
    except (LinkError, room_envelope.EnvelopeError) as exc:
        # What's stored for it can't make an envelope (links.json edited
        # by hand), and never will. The rest still go.
        _give_up(self, item, now, exc.code, keep_link=item["kind"] == ACCEPT and earlier)
        return
    except room_mailbox.MailboxError as exc:
        if exc.code == "unreachable":
            down.add(item["mailbox"])
        # Unauthorized: the other side took its sender back, or lost its
        # inbox. One the mailbox lost (not_found) is made again by its
        # Hermes, with the senders it gave out.
        if _goes_later(exc) and now < item["until"]:
            logger.info(
                "Linked Rooms will send a %s for Link %s later (%s)",
                item["kind"],
                item["link"],
                exc.code,
            )
            return
        _give_up(self, item, now, exc.code, keep_link=item["kind"] == ACCEPT and earlier)
        return
    with self._store.update() as state:
        state["outbox"] = [other for other in state["outbox"] if other["id"] != item["id"]]
        link = state["links"].get(item["link"])
        if item["kind"] == CONFIRM and link is not None:
            link["status"] = "linked"


def _send_outgoing(
    self: Links, identity: room_identity.Identity, item: dict[str, Any], own: str
) -> None:
    data = room_envelope.seal(
        identity,
        link=item["link"],
        recipient_sign=_key_of(item, "sign"),
        recipient_seal=_key_of(item, "seal"),
        message_id=item["id"],
        kind=item["kind"],
        body=item["body"],
        clock=self.clock,
    )
    first = item["kind"] == ACCEPT and not item.get("tried")
    if first:
        # From here it may reach the inviter's mailbox. Unlinked before
        # it was tried, it's gone, and it never goes.
        with self._store.update() as state:
            queued = next(
                (queued for queued in state["outbox"] if queued["id"] == item["id"]), None
            )
            if queued is None:
                return
            queued["tried"] = True
    try:
        room_mailbox.send(
            item["mailbox"],
            item["inbox"],
            item["token"],
            data,
            idempotency_key=item["id"],
            own=own,
        )
    except room_mailbox.MailboxError as exc:
        if first and _refused(exc):
            # The mailbox said it didn't take it, so it's still untried:
            # the inviter can't have it.
            with self._store.update() as state:
                for queued in state["outbox"]:
                    if queued["id"] == item["id"]:
                        queued.pop("tried", None)
        raise


def _give_up(
    self: Links, item: dict[str, Any], now: int, why: str, *, keep_link: bool = False
) -> None:
    with self._store.update() as state:
        state["outbox"] = [other for other in state["outbox"] if other["id"] != item["id"]]
        if item["kind"] in (ACCEPT, CONFIRM) and item["link"] in state["links"] and not keep_link:
            # Refused: the acceptor took its side back before this Hermes
            # answered, or the invite was used or ran out. Or it never
            # could be sent.
            _forget(state, item["link"], now)
    logger.info("Linked Rooms dropped a %s for Link %s (%s)", item["kind"], item["link"], why)


def _drop_outgoing(self: Links, item: dict[str, Any]) -> None:
    with self._store.update() as state:
        state["outbox"] = [other for other in state["outbox"] if other["id"] != item["id"]]


def _refused(exc: room_mailbox.MailboxError) -> bool:
    """Whether a send refused with ``exc`` didn't reach the mailbox's store:
    not when it didn't answer, or answered with a server error, which can
    come after it kept what was sent."""
    return exc.status < 500 and exc.code not in ("unreachable", "bad_answer")


def _goes_later(exc: room_mailbox.MailboxError) -> bool:
    """Whether a mailbox call refused with ``exc`` may go through later as it
    is: not once its token is refused, nor what the mailbox never takes."""
    return exc.code not in (
        "unauthorized",
        "bad_request",
        "bad_url",
        "envelope_too_large",
        "payload_too_large",
    )


def _invite_used() -> LinkError:
    return LinkError(
        "invite_used", "That invite has been used or cancelled; ask for a new one", 410
    )
