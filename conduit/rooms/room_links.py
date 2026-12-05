"""Links between installations, for Linked Rooms (designs/cross-owner-agents, layer 1).

A Link is two Hermes installations that know each other's keys and can leave
envelopes in each other's inbox at the rooms mailbox (room_mailbox.py). One
person makes an invite (``Links.invite``): a ``conduit://link/`` URL, also the
QR code's payload, with the inviter's name, keys and mailbox and a token good
for one accept within 24 hours. The other person's Conduit shows the name and
the fingerprint words from it (``preview``), and accepting it (``accept``)
leaves a sealed link.accept in the inviter's inbox with a send token for the
acceptor's own. The inviter's Hermes answers with a link.confirm carrying a
send token for its inbox, and both sides are linked. Either side can unlink,
and the other side's Hermes drops it when its link.remove arrives: an acceptor
that unlinks while it waits sends it in answer to the confirm, if one comes.

One loop an installation reads the inbox (``LinkLoop``): whichever process
holds ``conduit-rooms/.lease``. Everything a Link needs is in
``conduit-rooms/links.json`` beside the identity, owner only; its tokens never
leave it. No mailbox call happens under its lock: what's to be done is
recorded first and the mailbox calls follow, each safe to make again and made
by one process at a time, so a crash between them only means they're made on
the next pass. Envelopes of other kinds go to the handlers registered with
``handles``; one of a kind nothing here handles is dropped.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ... import sealing  # ty: ignore[import-not-found]
from . import link_outbox, link_receive, room_envelope, room_identity, room_mailbox
from .link_locks import _try_lock as _try_lock
from .link_locks import _unlock as _unlock
from .link_outbox import SEND_LOCK_NAME as SEND_LOCK_NAME
from .link_protocol import INVITE_TTL_S as INVITE_TTL_S
from .link_protocol import LONGEST_INVITE_S as LONGEST_INVITE_S
from .link_protocol import MAX_HELLO_KINDS as MAX_HELLO_KINDS
from .link_protocol import NAME_MAX as NAME_MAX
from .link_protocol import URL_PREFIX as URL_PREFIX
from .link_protocol import Invite as Invite
from .link_protocol import Received as Received
from .link_protocol import _accept_fields as _accept_fields
from .link_protocol import _canonical_mailbox as _canonical_mailbox
from .link_protocol import _checked_name as _checked_name
from .link_protocol import _invite_sender as _invite_sender
from .link_protocol import _is_id as _is_id
from .link_protocol import _key_of, _link_error, _name, _new_id, _peer_mailbox
from .link_protocol import _link_sender as _link_sender
from .link_protocol import _own_from as _own_from
from .link_protocol import _peer_from as _peer_from
from .link_protocol import _words as _words
from .link_protocol import parse_invite as parse_invite
from .link_receive import HANDLER_TRIES as HANDLER_TRIES
from .link_receive import MAILBOX_SKEW_S as MAILBOX_SKEW_S
from .link_receive import MAX_PAGES as MAX_PAGES
from .link_receive import MAX_SEEN as MAX_SEEN
from .link_records import ACCEPT as ACCEPT
from .link_records import CONFIRM as CONFIRM
from .link_records import HOLD_S as HOLD_S
from .link_records import OWN as OWN
from .link_records import REMOVE as REMOVE
from .link_records import UNANSWERED_S as UNANSWERED_S
from .link_records import UNHEARD_S as UNHEARD_S
from .link_records import (
    _accept_went,
    _accepted,
    _clean_up,
    _forget,
    _knows,
    _linked_with,
    _outgoing,
    _queue_own,
    _resend_own,
    _senders,
    _shown,
    _status,
)
from .link_records import _has_work as _has_work
from .link_records import _next_own_seq as _next_own_seq
from .link_records import own_links as own_links
from .link_state import DIRECTORY as DIRECTORY
from .link_state import FILE_NAME as FILE_NAME
from .link_state import VERSION, _Store
from .link_state import LinkError as LinkError
from .link_state import _empty as _empty
from .link_state import logger as logger

LEASE_NAME = ".lease"

ENV_URL = "CONDUIT_ROOMS_MAILBOX_URL"

ENV_REGISTRATION = "CONDUIT_ROOMS_MAILBOX_REGISTRATION"

# The mailbox takes 64 senders an inbox: one a Link, one a waiting invite.
MAX_INVITES = 10

MAX_LINKS = 50

# While nothing is waiting, how often the loop looks at links.json, so it
# soon sees an invite the CLI made; and the longest it waits after a failed
# pass.
IDLE_S = 2

MAX_BACKOFF_S = 300

# What each side's plugin is and the kinds it takes, so a Link whose plugins
# differ says which one to update instead of dropping envelopes unseen. Sent
# again when the plugin or its kinds change, and every HELLO_AGAIN_S, inside
# the mailbox's hold, for a side that restored an older links.json.
HELLO = "link.hello"

HELLO_AGAIN_S = 6 * 24 * 3600

_warned_url: set[tuple[str, str]] = set()

HANDLERS: dict[str, Callable[[Received], None]] = {}


class AcceptKept(LinkError):
    """An accept the mailbox didn't take yet: its Link waits, and the loop
    tries it again while the invite lasts."""


def handles(kind: str) -> Callable[[Callable[[Received], None]], Callable[[Received], None]]:
    """Registers a handler for envelopes of ``kind``. Handling one twice must
    be harmless: an envelope can come again after a crash."""
    if not isinstance(kind, str) or not room_envelope.KIND.match(kind) or kind.startswith("link."):
        raise ValueError(f"{kind!r} isn't a kind a handler can take")

    def register(handler: Callable[[Received], None]) -> Callable[[Received], None]:
        HANDLERS[kind] = handler
        return handler

    return register


class Links:
    """This installation's Links, kept in ``<root>/conduit-rooms/links.json``.
    ``clock`` dates invites and Links; the mailbox's requests carry the real
    time, which its signatures need."""

    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self._store = _Store(self.root)

    # --- What the routes and the CLI call --------------------------------------

    def invite(self, name: Any) -> dict[str, Any]:
        """A new invite: ``{url, invite: {id, name, expires_at}, words}``,
        ``words`` this Hermes' own. ``name`` is who the other person sees
        it's from."""
        name = _name(name)
        identity = self._identity()
        # First, so a plugin install that can't show them makes no invite.
        words = _words(identity.signing_public, identity.sealing_public)
        now = int(self.clock())
        invite_id, token = _new_id(9), room_mailbox.new_token()
        with self._store.update() as state:
            if _waiting_invites(state, now) >= MAX_INVITES:
                raise LinkError(
                    "too_many_invites",
                    f"{MAX_INVITES} invites are already waiting; cancel one, or "
                    "wait for one to be used or run out",
                    409,
                )
            if _places_held(state) >= MAX_LINKS:
                raise _too_many_links(state, now)
            url = self._mailbox_url(state)
            state["invites"][invite_id] = {
                "name": name,
                "token": token,
                "created_at": now,
                "expires_at": now + INVITE_TTL_S,
            }
        called = False
        try:
            mailbox = self._mailbox(identity, url)
            with self._sending():
                called = (
                    True  # a new inbox gets every sender this Hermes gave out, this invite's too
                )
                self._registered(mailbox)
                # Not once it's cancelled: the cancel's delete may have gone.
                if invite_id in self._store.read()["invites"]:
                    self._owner_call(
                        mailbox, lambda: mailbox.put_sender(_invite_sender(invite_id), token)
                    )
        except (room_mailbox.MailboxError, LinkError, OSError) as exc:
            with self._store.update() as state:
                state["invites"].pop(invite_id, None)
                if called:
                    # The mailbox may have put its sender without answering.
                    _clean_up(state, _invite_sender(invite_id), int(self.clock()))
            if isinstance(exc, room_mailbox.MailboxError) and not exc.retryable:
                # It answered, so the senders still to go go now, as after a
                # refused accept: an inbox with as many as the mailbox keeps
                # takes this one when it's asked again.
                self._flush_quietly()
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

    def words(self) -> dict[str, Any]:
        """This installation's fingerprint words, or None before its first
        invite or accept makes its keys."""
        try:
            identity = room_identity.load(self.root)
        except room_identity.IdentityError as exc:
            raise _link_error(exc) from None
        return {
            "words": None
            if identity is None
            else _words(identity.signing_public, identity.sealing_public),
            "crypto": sealing.crypto_available(),
        }

    def preview(self, url: Any) -> dict[str, Any]:
        """What an invite says, before it's accepted: who it's from and their
        fingerprint words, the host of the mailbox it names, whether it ran
        out, whether it's this Hermes' own, and the Link this Hermes already
        has with them, if any. An invite whose mailbox this Hermes won't
        call is refused, as accepting it would be."""
        now = int(self.clock())
        invite = parse_invite(url, now)
        try:
            identity = room_identity.load(self.root)
        except room_identity.IdentityError as exc:
            raise _link_error(exc) from None
        state = self._store.read()
        if _peer_mailbox(invite.mailbox, self._mailbox_url(state)) is None:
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

    def accept(self, url: Any, name: Any) -> dict[str, Any]:
        """Accepts an invite, as ``name``: ``{link}``, waiting until the
        inviter's Hermes confirms it. The same invite again, while that Link
        waits, is the same accept, sent now if it hasn't gone. An accept the
        mailbox didn't answer, or couldn't take yet, stays with its Link, and
        goes on a later pass while the invite lasts."""
        now = int(self.clock())
        invite = parse_invite(url, now)
        name = _name(name)
        identity = self._identity()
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
        with self._store.update() as state:
            url_mine = self._mailbox_url(state)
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
                if _places_held(state) >= MAX_LINKS:
                    raise _too_many_links(state, now)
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
            mailbox = self._mailbox(identity, url_mine)
            self._registered(mailbox)
            self._send_accept(identity, mailbox, link_id)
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
            if used or (not waits and not _accept_went(self._store.read(), link_id)):
                self._take_back(link_id)
            elif waits:
                error = _link_error(exc)
                raise AcceptKept(
                    error.code,
                    f"{error}. This Hermes keeps the accept and tries it again while the "
                    "invite lasts",
                    503,
                ) from None
            raise _link_error(exc) from None
        shown = self.get(link_id)
        if shown is None:  # a pass found the invite used while this waited
            raise link_outbox._invite_used()
        return {"link": shown}

    def view(self) -> dict[str, Any]:
        """The Links and the invites still waiting, with no token or key."""
        state = self._store.read()
        now = int(self.clock())
        links = sorted(
            (
                _shown(link_id, link, now)
                for link_id, link in state["links"].items()
                if not link.get("leaving")
            ),
            key=lambda link: (link["name"].casefold(), link["id"]),
        )
        invites = sorted(
            (
                {"id": invite_id, "name": invite["name"], "expires_at": invite["expires_at"]}
                for invite_id, invite in state["invites"].items()
                if invite["expires_at"] > now
            ),
            key=lambda invite: (invite["expires_at"], invite["id"]),
        )
        try:
            url = self._mailbox_url(state)
        except LinkError:  # a setting that isn't a mailbox's URL, shown as it is
            url = self._configured_url()
        return {
            "links": links,
            "invites": invites,
            "mailbox": {"url": url, "reading": reading(self.root)},
        }

    def get(self, link_id: Any) -> dict[str, Any] | None:
        """One Link as ``view`` shows it, or None."""
        link = self._store.read()["links"].get(link_id) if isinstance(link_id, str) else None
        return (
            None
            if link is None or link.get("leaving")
            else _shown(link_id, link, int(self.clock()))
        )

    def remove(self, link_id: Any) -> dict[str, bool]:
        """Unlinks: the Link goes here at once, and the other side's Hermes
        drops it when the link.remove arrives (sent later if it can't go now).
        One still waiting for its confirm, whose accept may have reached the
        inviter, goes from sight at once: its confirm, if it comes, is
        answered with the link.remove."""
        if not isinstance(link_id, str):
            return {"removed": False}
        now = int(self.clock())
        with self._store.update() as state:
            link = state["links"].get(link_id)
            if link is None or link.get("leaving"):
                return {"removed": False}
            if link["send_token"]:
                _forget(state, link_id, now)
                state["outbox"].append(_outgoing(REMOVE, link_id, link, {}, now))
            elif _status(link, now) == "waiting" and _accept_went(state, link_id):
                # Until then this Hermes has no token for the inviter's inbox.
                # Its sender stays for the confirm, which the inviter's Hermes
                # takes as linked once the mailbox has it.
                link["leaving"] = True
            else:
                _forget(state, link_id, now)
        self._flush_quietly()
        return {"removed": True}

    def cancel(self, invite_id: Any) -> dict[str, bool]:
        """Takes an invite back before it's used."""
        if not isinstance(invite_id, str):
            return {"cancelled": False}
        with self._store.update() as state:
            if state["invites"].pop(invite_id, None) is None:
                return {"cancelled": False}
            _clean_up(state, _invite_sender(invite_id), int(self.clock()))
        self._flush_quietly()
        return {"cancelled": True}

    def set_own(self, link_id: Any, own: Any) -> dict[str, Any] | None:
        """Marks a linked Link as this owner's own Hermes, or not, and tells
        the other side: the Link as ``view`` shows it, None when there's no
        such Link. Only a Link both sides marked is an own Link."""
        if not isinstance(link_id, str) or type(own) is not bool:
            return None
        now = int(self.clock())
        with self._store.update() as state:
            link = state["links"].get(link_id)
            if link is None or link.get("leaving"):
                return None
            if link["status"] != "linked":
                raise LinkError("not_linked", "This Hermes isn't linked with that one yet", 409)
            if bool(link.get("own")) != own or not link.get("own_seq"):
                link["own"] = own
                link["own_seq"] = _next_own_seq(link, now)
                _queue_own(state, link_id, link, now)
        self._flush_quietly()
        return self.get(link_id)

    def send(self, link_id: str, kind: str, body: dict, message_id: str | None = None) -> str:
        """Leaves an envelope of ``kind`` for the other side of a Link: its
        message id. The same message id again while the first waits stores no
        copy, and the other side handles it once."""
        state = self._store.read()
        link = state["links"].get(link_id) if isinstance(link_id, str) else None
        if link is None or link["status"] != "linked":
            raise LinkError("not_linked", "This Hermes isn't linked with that one", 404)
        if (
            not isinstance(kind, str)
            or not room_envelope.KIND.match(kind)
            or kind.startswith("link.")
        ):
            raise LinkError("bad_kind", "That isn't a kind of envelope a Link carries")
        message_id = message_id or room_envelope.new_message_id()
        try:
            data = room_envelope.seal(
                self._identity(),
                link=link_id,
                recipient_sign=_key_of(link, "sign"),
                recipient_seal=_key_of(link, "seal"),
                message_id=message_id,
                kind=kind,
                body=body,
                clock=self.clock,
            )
            room_mailbox.send(
                link["mailbox"],
                link["inbox"],
                link["send_token"],
                data,
                idempotency_key=message_id,
                own=self._mailbox_url(state),
            )
        except (room_mailbox.MailboxError, room_envelope.EnvelopeError) as exc:
            raise _link_error(exc) from None
        return message_id

    def _say_hello(self) -> None:
        """Queues a link.hello for each linked Link that hasn't had this plugin's version and kinds, or not for
        HELLO_AGAIN_S. Its message id names what it says, so the other side, which keeps the ids it has seen,
        takes a changed one."""
        body = _hello_body()
        said = [body["plugin"], body["kinds"]]
        now = int(self.clock())
        digest = hashlib.sha256(json.dumps([*said, now // HELLO_AGAIN_S]).encode()).hexdigest()[:16]
        with self._store.update() as state:
            for link_id, link in state["links"].items():
                if link["status"] != "linked" or link.get("leaving"):
                    continue
                if (
                    link.get("hello") == said
                    and now - int(link.get("hello_at") or 0) < HELLO_AGAIN_S
                ):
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

    def mailbox(self) -> room_mailbox.Mailbox:
        """This installation's own inbox."""
        return self._mailbox(self._identity(), self._mailbox_url(self._store.read()))

    # --- The mailbox calls the store says are waiting ---------------------------

    def flush(self) -> None:
        link_outbox.flush(self)

    def _drop_expired_cleanup(self, code: str) -> None:
        link_outbox._drop_expired_cleanup(self, code)

    def _sending(self) -> AbstractContextManager[None]:
        return link_outbox._sending(self)

    def _send_accept(
        self, identity: room_identity.Identity, mailbox: room_mailbox.Mailbox, link_id: str
    ) -> None:
        link_outbox._send_accept(self, identity, mailbox, link_id)

    def _send_outgoing(
        self, identity: room_identity.Identity, item: dict[str, Any], own: str
    ) -> None:
        link_outbox._send_outgoing(self, identity, item, own)

    def _flush_quietly(self) -> None:
        try:
            self.flush()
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

    # --- Helpers ----------------------------------------------------------------

    def _identity(self) -> room_identity.Identity:
        try:
            return room_identity.load_or_create(self.root)
        except room_identity.IdentityError as exc:
            raise _link_error(exc) from None

    def _configured_url(self) -> str:
        return (os.environ.get(ENV_URL) or "").strip() or room_mailbox.DEFAULT_URL

    def _mailbox_url(self, state: dict[str, Any]) -> str:
        # Every Link and invite names this installation's mailbox, and the
        # senders still to delete are there, so while any is left the mailbox
        # they were made with stays.
        stored = state["mailbox"].get("url")
        configured = self._configured_url()
        if stored and (state["links"] or state["invites"] or state["cleanup"]):
            if configured != stored and (str(self.root), configured) not in _warned_url:
                _warned_url.add((str(self.root), configured))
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

    def _mailbox(self, identity: room_identity.Identity, url: str) -> room_mailbox.Mailbox:
        try:
            return room_mailbox.Mailbox(
                url,
                identity,
                registration_token=(os.environ.get(ENV_REGISTRATION) or "").strip() or None,
            )
        except room_mailbox.MailboxError as exc:
            raise _link_error(exc) from None

    def _registered(self, mailbox: room_mailbox.Mailbox, *, force: bool = False) -> None:
        """Makes this installation's inbox, or confirms it, the first time
        the store doesn't know it, and again after one went (90 idle days, a
        reset): then every sender this Hermes gave out goes back in, and the
        inbox is read from the start."""
        if not force and _knows(self._store.read(), mailbox):
            return
        with self._sending():
            # Read with the lock held, so none of these is a sender a cancel
            # or an unlink has deleted: one that comes now deletes it after.
            state = self._store.read()
            if not force and _knows(state, mailbox):
                return
            mailbox.register()
            senders = _senders(state, int(self.clock()))
            for sender, token in senders:
                mailbox.put_sender(sender, token)
            put = {sender for sender, _ in senders}
            with self._store.update() as state:
                state["mailbox"] = {"url": mailbox.url, "inbox": mailbox.identity.inbox, "after": 0}
                for link_id, link in state["links"].items():
                    if _link_sender(link_id) in put:
                        link["sender_up"] = True

    def _owner_call(self, mailbox: room_mailbox.Mailbox, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except room_mailbox.MailboxError as exc:
            if exc.code != "unauthorized":
                raise
        # The inbox isn't there any more: made again, with its senders.
        self._registered(mailbox, force=True)
        return call()

    def _mark_sender_up(self, link_id: str) -> None:
        with self._store.update() as state:
            link = state["links"].get(link_id)
            if link is not None:
                link["sender_up"] = True

    def _take_back(self, link_id: str) -> None:
        with self._store.update() as state:
            if link_id in state["links"]:
                _forget(state, link_id, int(self.clock()))
        self._flush_quietly()


class LinkLoop:
    """Reads this installation's inbox and makes the mailbox calls waiting in
    links.json. Only the process holding the lease reads; ``start`` runs it
    in a daemon thread, the tests call ``poll_once``."""

    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self.links = Links(self.root, clock=clock)
        self._lock = threading.Lock()
        self._lease: Any = None
        self._stopped = threading.Event()
        self._woken = threading.Event()
        self._thread: threading.Thread | None = None
        self._failures: dict[str, int] = {}
        self._looked: tuple[int, int] | None = None
        self._idle = True

    def lease(self) -> bool:
        """Takes the installation's lease, or keeps it: False while another
        loop, in this process or another, has it. A process whose dashboard
        isn't the gateway's lets it go, and doesn't take it, while the
        gateway's rooms loop runs: that's where the rooms are (Hermes moves a
        separate dashboard's rooms into the gateway's store), so what comes
        over the Links is taken there."""
        with self._lock:
            if _gateway_runs_rooms(self.root):
                if self._lease is not None:
                    # The bridge goes first, so the gateway's takes the port the rooms' routes point at: this
                    # process stops saying it holds the lease (holds_lease), so its watch won't serve again, and
                    # lets the lock go once the port is free.
                    handle, self._lease = self._lease, None
                    _close_bridge(self.root)
                    _unlock(handle)
                    handle.close()
                    logger.info("Linked Rooms' mailbox goes to the gateway, where the rooms are")
                return False
            if self._lease is not None:
                return True
            directory = self.root / DIRECTORY
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = open(directory / LEASE_NAME, "a+b")  # noqa: SIM115 - the lock must outlive this call
            if not _try_lock(handle):
                handle.close()
                return False
            self._lease = handle
            return True

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stopped.is_set()

    def wake(self) -> None:
        """Looks at links.json now rather than after its rest: a route that
        made an invite or a Link calls it."""
        self._woken.set()

    def stop(self) -> None:
        # Only tests stop a loop: in Hermes it ends with its process. A pass
        # still running may finish after the lease goes, alongside another
        # loop's, which handlers allow (an envelope can come again).
        self._stopped.set()
        self._woken.set()
        with self._lock:
            if self._lease is not None:
                _unlock(self._lease)
                self._lease.close()
                self._lease = None

    def start(self) -> LinkLoop:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stopped.clear()
                self._thread = threading.Thread(
                    target=self._run, name="conduit-room-links", daemon=True
                )
                self._thread.start()
        return self

    def poll_once(self, wait: int = 0) -> bool:
        """One pass: reads what's in the inbox, oldest first, then makes the
        mailbox calls waiting in the store. False when another loop holds the
        lease."""
        if not self.lease():
            return False
        links = self.links
        state = links._store.read()
        if not _has_work(state):
            return True
        identity = links._identity()
        mailbox = links._mailbox(identity, links._mailbox_url(state))
        read_at = int(self.clock())
        try:
            links._registered(mailbox)
            drained = link_receive._read(self, identity, mailbox, wait)
        except room_mailbox.MailboxError as exc:
            # A refusal flush would keep retrying leaves the pass unable to finish for
            # as long as it lasts, as an unreachable mailbox does.
            if link_outbox._goes_later(exc):
                links._drop_expired_cleanup(exc.code)
            raise
        links._say_hello()
        links.flush()
        if drained and link_receive._run_out(self, read_at):
            links.flush()
        return True

    def _run(self) -> None:
        backoff = 0
        while not self._stopped.is_set():
            try:
                if self._nothing_waiting() or not self.lease():
                    self._rest(IDLE_S)
                    continue
                self.poll_once(wait=room_mailbox.MAX_WAIT_S)
                backoff = 0
            except Exception as exc:
                backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
                logger.warning(
                    "Linked Rooms couldn't finish reading the mailbox (%s); trying again in %d s",
                    getattr(exc, "code", type(exc).__name__),
                    backoff,
                )
                self._rest(backoff)

    def _rest(self, seconds: float) -> None:
        # Cleared only when it woke it: a wake as the rest times out holds
        # for the next one.
        if self._woken.wait(seconds):
            self._woken.clear()

    def _nothing_waiting(self) -> bool:
        # Only links.json's size and time are read while it says nothing waits.
        try:
            stat = self.links._store.path.stat()
        except FileNotFoundError:
            return True
        looked = (stat.st_mtime_ns, stat.st_size)
        if looked != self._looked:
            self._looked, self._idle = looked, not _has_work(self.links._store.read())
        return self._idle

    @staticmethod
    def _max_links() -> int:
        return MAX_LINKS

    @staticmethod
    def _accept(body: dict) -> dict[str, Any] | None:
        return _accept_fields(body)

    @staticmethod
    def _handlers() -> dict[str, Callable[[Received], None]]:
        return HANDLERS


_loops: dict[str, LinkLoop] = {}

_loops_lock = threading.Lock()


def start(root: Any) -> LinkLoop:
    """This process's loop for the installation at ``root``, started."""
    key = str(Path(root))
    with _loops_lock:
        loop = _loops.get(key)
        if loop is None:
            loop = _loops[key] = LinkLoop(root)
    return loop.start()


def reading(root: Any) -> bool:
    """Whether a loop reads this installation's inbox: one running in this
    process, or whichever holds the lease in another."""
    loop = _loops.get(str(Path(root)))
    return (loop is not None and loop.running) or lease_held(root)


def _gateway_runs_rooms(root: Path) -> bool:
    """Whether the gateway's rooms loop runs in another process (room_start's GATEWAY_LOCK)."""
    from . import room_start

    try:
        return room_start._held_elsewhere(root)
    except Exception:
        return False


def _close_bridge(root: Path) -> None:
    """Stops this process's room bridge for the installation (room_bridge_home), which runs with the lease."""
    from . import room_bridge_home

    home = room_bridge_home._homes.get(str(Path(root)))
    if home is None:
        return
    try:
        home.close()
    except Exception:
        logger.debug(
            "Linked Rooms couldn't stop its bridge before letting the mailbox go", exc_info=True
        )


def holds_lease(root: Any) -> bool:
    """Whether this process's loop for the installation (this copy of the
    module's) holds its lease: what goes with reading the inbox, like the
    bridge's watching of runs, runs only there."""
    loop = _loops.get(str(Path(root)))
    return loop is not None and loop._lease is not None


def lease_held(root: Any) -> bool:
    """Whether a loop, in any process, reads this installation's inbox now."""
    try:
        handle = open(Path(root) / DIRECTORY / LEASE_NAME, "rb")  # noqa: SIM115 - a missing lock is handled before entering it
    except OSError:
        return False
    with handle:
        if not _try_lock(handle):
            return True
        _unlock(handle)
    return False


def _hello_body() -> dict[str, Any]:
    from ..notifications import events

    return {
        "v": VERSION,
        "plugin": events.PLUGIN_VERSION,
        "kinds": sorted({*HANDLERS, OWN})[:MAX_HELLO_KINDS],
    }


def _mailbox_refused() -> LinkError:
    return LinkError(
        "bad_invite",
        "That invite names a mailbox on someone's own computer or network, which this "
        "Hermes doesn't call for an invite",
    )


def _too_many_links(state: dict[str, Any], now: int) -> LinkError:
    message = (
        f"This Hermes keeps up to {MAX_LINKS} Links, each invite still waiting holding a place for one, and "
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
