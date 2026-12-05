"""Configure and register the mailbox for an installation."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import room_identity, room_mailbox
from .link_protocol import (
    _link_error,
    _link_sender,
)
from .link_records import (
    _forget,
    _knows,
    _senders,
)
from .link_state import LinkError, logger

if TYPE_CHECKING:
    from .room_links import Links


ENV_URL = "CONDUIT_ROOMS_MAILBOX_URL"
ENV_REGISTRATION = "CONDUIT_ROOMS_MAILBOX_REGISTRATION"
_warned_url: set[tuple[str, str]] = set()


def _identity(links: Links) -> room_identity.Identity:
    try:
        return room_identity.load_or_create(links.root)
    except room_identity.IdentityError as exc:
        raise _link_error(exc) from None


def _configured_url() -> str:
    return (os.environ.get(ENV_URL) or "").strip() or room_mailbox.DEFAULT_URL


def _mailbox_url(links: Links, state: dict[str, Any]) -> str:
    # Every Link and invite names this installation's mailbox, and the
    # senders still to delete are there, so while any is left the mailbox
    # they were made with stays.
    stored = state["mailbox"].get("url")
    configured = _configured_url()
    if stored and (state["links"] or state["invites"] or state["cleanup"]):
        if configured != stored and (str(links.root), configured) not in _warned_url:
            _warned_url.add((str(links.root), configured))
            logger.warning(
                "Linked Rooms keeps the mailbox at %s, which this installation's Links name; %s "
                "takes effect only with no Links or invites",
                stored,
                ENV_URL,
            )
        return stored
    try:
        return room_mailbox.base_url(configured)
    except room_mailbox.MailboxError:
        raise LinkError(
            "bad_mailbox",
            f"{ENV_URL} isn't a mailbox's URL (https://, with nothing after its host name)",
            500,
        ) from None


def _mailbox(links: Links, identity: room_identity.Identity, url: str) -> room_mailbox.Mailbox:
    try:
        return room_mailbox.Mailbox(
            url,
            identity,
            registration_token=(os.environ.get(ENV_REGISTRATION) or "").strip() or None,
        )
    except room_mailbox.MailboxError as exc:
        raise _link_error(exc) from None


def _registered(links: Links, mailbox: room_mailbox.Mailbox, *, force: bool = False) -> None:
    """Makes this installation's inbox, or confirms it, the first time
    the store doesn't know it, and again after one went (90 idle days, a
    reset): then every sender this Hermes gave out goes back in, and the
    inbox is read from the start."""
    if not force and _knows(links._store.read(), mailbox):
        return
    with links._sending():
        # Read with the lock held, so none of these is a sender a cancel
        # or an unlink has deleted: one that comes now deletes it after.
        state = links._store.read()
        if not force and _knows(state, mailbox):
            return
        mailbox.register()
        senders = _senders(state, int(links.clock()))
        for sender, token in senders:
            mailbox.put_sender(sender, token)
        put = {sender for sender, _ in senders}
        with links._store.update() as state:
            state["mailbox"] = {"url": mailbox.url, "inbox": mailbox.identity.inbox, "after": 0}
            for link_id, link in state["links"].items():
                if _link_sender(link_id) in put:
                    link["sender_up"] = True


def _owner_call(links: Links, mailbox: room_mailbox.Mailbox, call: Callable[[], Any]) -> Any:
    try:
        return call()
    except room_mailbox.MailboxError as exc:
        if exc.code != "unauthorized":
            raise
    # The inbox isn't there any more: made again, with its senders.
    links._registered(mailbox, force=True)
    return call()


def _mark_sender_up(links: Links, link_id: str) -> None:
    with links._store.update() as state:
        link = state["links"].get(link_id)
        if link is not None:
            link["sender_up"] = True


def _take_back(links: Links, link_id: str) -> None:
    with links._store.update() as state:
        if link_id in state["links"]:
            _forget(state, link_id, int(links.clock()))
    links._flush_quietly()
