"""Queue outgoing installation link envelopes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import room_envelope, room_identity, room_mailbox
from .link_protocol import (
    _key_of,
    _link_error,
)
from .link_records import (
    _outgoing,
    _resend_own,
)
from .link_state import LinkError, logger

if TYPE_CHECKING:
    from .room_links import Links


HELLO = "link.hello"
HELLO_AGAIN_S = 6 * 24 * 3600


def mailbox(links: Links) -> room_mailbox.Mailbox:
    """This installation's own inbox."""
    return links._mailbox(links._identity(), links._mailbox_url(links._store.read()))


# --- The mailbox calls the store says are waiting ---------------------------


def _flush_quietly(links: Links) -> None:
    try:
        links.flush()
    except (
        room_mailbox.MailboxError,
        room_envelope.EnvelopeError,
        room_identity.IdentityError,
        LinkError,
        OSError,
    ) as exc:
        logger.info(
            "Linked Rooms will finish with the mailbox later (%s)",
            getattr(exc, "code", type(exc).__name__),
        )


def send(links: Links, link_id: str, kind: str, body: dict, message_id: str | None = None) -> str:
    """Leaves an envelope of ``kind`` for the other side of a Link: its
    message id. The same message id again while the first waits stores no
    copy, and the other side handles it once."""
    state = links._store.read()
    link = state["links"].get(link_id) if isinstance(link_id, str) else None
    if link is None or link["status"] != "linked":
        raise LinkError("not_linked", "This Hermes isn't linked with that one", 404)
    if not isinstance(kind, str) or not room_envelope.KIND.match(kind) or kind.startswith("link."):
        raise LinkError("bad_kind", "That isn't a kind of envelope a Link carries")
    message_id = message_id or room_envelope.new_message_id()
    try:
        data = room_envelope.seal(
            links._identity(),
            link=link_id,
            recipient_sign=_key_of(link, "sign"),
            recipient_seal=_key_of(link, "seal"),
            message_id=message_id,
            kind=kind,
            body=body,
            clock=links.clock,
        )
        room_mailbox.send(
            link["mailbox"],
            link["inbox"],
            link["send_token"],
            data,
            idempotency_key=message_id,
            own=links._mailbox_url(state),
        )
    except (room_mailbox.MailboxError, room_envelope.EnvelopeError) as exc:
        raise _link_error(exc) from None
    return message_id


def _say_hello(links: Links, hello: Callable[[], dict[str, Any]]) -> None:
    """Queues a link.hello for each linked Link that hasn't had this plugin's version and kinds, or not for
    HELLO_AGAIN_S. Its message id names what it says, so the other side, which keeps the ids it has seen,
    takes a changed one."""

    body = hello()
    said = [body["plugin"], body["kinds"]]
    now = int(links.clock())
    digest = hashlib.sha256(json.dumps([*said, now // HELLO_AGAIN_S]).encode()).hexdigest()[:16]
    with links._store.update() as state:
        for link_id, link in state["links"].items():
            if link["status"] != "linked" or link.get("leaving"):
                continue
            if link.get("hello") == said and now - int(link.get("hello_at") or 0) < HELLO_AGAIN_S:
                continue
            state["outbox"] = [
                item
                for item in state["outbox"]
                if not (item["kind"] == HELLO and item["link"] == link_id)
            ]
            item = _outgoing(HELLO, link_id, link, body, now)
            item["id"] = f"hello.{link_id}.{digest}"
            state["outbox"].append(item)
            link.update(hello=said, hello_at=now)
            if link.get("own_seq"):
                _resend_own(state, link_id, link, now)
            # What it couldn't take before, this plugin may take now.
            if (
                isinstance(link.get("unheard"), dict)
                and link["unheard"].get("kind") in body["kinds"]
            ):
                link.pop("unheard")
