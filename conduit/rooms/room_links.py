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

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ... import sealing as sealing  # ty: ignore[import-not-found]
from . import (
    link_invites,
    link_mailbox,
    link_messages,
    link_outbox,
    link_receive,
    room_envelope,
    room_mailbox,
)
from .link_invites import AcceptKept as AcceptKept
from .link_locks import _try_lock as _try_lock
from .link_locks import _unlock as _unlock
from .link_mailbox import ENV_REGISTRATION as ENV_REGISTRATION
from .link_mailbox import ENV_URL as ENV_URL
from .link_messages import HELLO as HELLO
from .link_messages import HELLO_AGAIN_S as HELLO_AGAIN_S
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
    _clean_up,
    _forget,
    _outgoing,
    _queue_own,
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
HANDLERS: dict[str, Callable[[Received], None]] = {}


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
        return link_invites.invite(self, name, max_invites=MAX_INVITES, max_links=MAX_LINKS)

    def words(self) -> dict[str, Any]:
        return link_invites.words(self)

    def preview(self, url: Any) -> dict[str, Any]:
        return link_invites.preview(self, url)

    def accept(self, url: Any, name: Any) -> dict[str, Any]:
        return link_invites.accept(self, url, name, max_links=MAX_LINKS)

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
        return link_messages.send(self, link_id, kind, body, message_id)

    def _say_hello(self) -> None:
        link_messages._say_hello(self, _hello_body)

    mailbox = link_messages.mailbox
    flush = link_outbox.flush
    _drop_expired_cleanup = link_outbox._drop_expired_cleanup
    _sending = link_outbox._sending
    _send_accept = link_outbox._send_accept
    _send_outgoing = link_outbox._send_outgoing
    _flush_quietly = link_messages._flush_quietly

    _identity = link_mailbox._identity
    _configured_url = staticmethod(link_mailbox._configured_url)
    _mailbox_url = link_mailbox._mailbox_url
    _mailbox = link_mailbox._mailbox
    _registered = link_mailbox._registered
    _owner_call = link_mailbox._owner_call
    _mark_sender_up = link_mailbox._mark_sender_up
    _take_back = link_mailbox._take_back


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
