"""Use the active Hermes gateway authority for the plugin's own chats."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import sys
import threading
import weakref
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from . import turn_surface
from .gateway_link import AUTHORITY_RPC_TIMEOUT_S, _AuthorityLink
from .gateway_link import AUTHORITY_TITLE_CHARS as AUTHORITY_TITLE_CHARS
from .gateway_link import OWN_SUBMISSION_PREFIX as OWN_SUBMISSION_PREFIX
from .gateway_link import SEEN_APPROVALS_MAX_AGE_S as SEEN_APPROVALS_MAX_AGE_S
from .gateway_link import SETTLED_KEPT_S as SETTLED_KEPT_S
from .gateway_link import TITLE_TAG_CHARS as TITLE_TAG_CHARS
from .gateway_link import own_title as own_title

logger = logging.getLogger(__name__)


# Use the same host owner as Conduit's Webapp socket.
AUTHORITY_IDENTITY = {
    "user_id": "conduit-plugin",
    "provider": "server-internal",
    "profile_scope": "host",
}


def runner() -> Any:
    """The gateway serving this process's listener, or None (``hermes dashboard``)."""
    return getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None)


def _authorities(gateway: Any) -> list:
    lister = getattr(sys.modules.get("gateway.session_authorities"), "all_authorities", None)
    try:
        found = (
            lister(gateway) if callable(lister) else [getattr(gateway, "session_authority", None)]
        )
    except Exception:
        logger.warning("Conduit: couldn't list the gateway's session authorities", exc_info=True)
        return []
    return [authority for authority in found if authority is not None]


def authority_session(session_id: Any) -> tuple | None:
    """``(runner, authority, live session)`` for a chat a session authority in
    this process has open, else None."""
    gateway = runner()
    if gateway is None or not isinstance(session_id, str) or not session_id:
        return None
    for authority in _authorities(gateway):
        sessions: Any = getattr(authority, "sessions", None)
        try:
            live = sessions.get(session_id) if callable(getattr(sessions, "get", None)) else None
        except Exception:
            logger.warning(
                "Conduit: couldn't read a chat from the gateway's session authority", exc_info=True
            )
            live = None
        if live is not None:
            return gateway, authority, live
    return None


def authority_for_home(home: Any) -> Any:
    """The session authority in this process serving the Hermes home ``home``
    (a gateway serving several profiles has one per profile), else None."""
    gateway = runner()
    if gateway is None:
        return None
    try:
        wanted = Path(home).resolve()
    except (OSError, TypeError, ValueError):
        return None
    for authority in _authorities(gateway):
        try:
            if Path(str(authority.profile_id)).resolve() == wanted:
                return authority
        except (OSError, TypeError, ValueError, AttributeError):
            continue
    return None


def authority_session_ids(home: Any) -> set | None:
    """The chats the session authority serving ``home`` has open, or None when
    no authority in this process serves it."""
    authority = authority_for_home(home)
    if authority is None:
        return None
    sessions: Any = getattr(authority, "sessions", None)
    try:
        return {sid for sid in list(sessions.keys()) if isinstance(sid, str)}
    except Exception:
        logger.warning(
            "Conduit: couldn't list the chats a session authority has open", exc_info=True
        )
        return None


def authority_scope(authority: Any) -> Any:
    """The scope of the profile that owns ``authority`` (its config and
    secrets), as the authority's own handlers read them; none without one."""
    scope = getattr(sys.modules.get("gateway.session_authorities"), "owner_scope", None)
    if not callable(scope):
        # A Hermes without per-profile scopes reads one profile's settings.
        return nullcontext()
    # A scope that fails raises: reading the gateway's default profile instead
    # would answer with another profile's model and secrets.
    return scope(authority)


def authority_agent(session_id: Any) -> tuple | None:
    """``(authority, agent)`` for a chat the authority has open whose agent the
    gateway holds (running a turn or cached since its last), else None."""
    found = authority_session(session_id)
    if found is None:
        return None
    gateway, authority, live = found
    # A scope or lookup that fails raises to the caller: it isn't a missing
    # agent, and saying the agent isn't loaded would tell the user the wrong
    # thing.
    with authority_scope(authority):
        try:
            agent = gateway._resident_agent_for(gateway._session_key_for_source(live.source))
        except Exception as exc:
            logger.warning("Conduit: couldn't read the gateway's agent for a chat", exc_info=True)
            raise AgentLookupError("Conduit couldn't read the chat's agent on this Hermes") from exc
    return (authority, agent) if agent is not None else None


def _viewing(home: Any, sid: str, subscription: str) -> bool:
    """Whether the authority serving ``home`` still sends ``subscription``
    the chat's events: a view it retired (its backlog overflowed, or the chat
    was closed and opened again) hears nothing more."""
    authority = authority_for_home(home)
    try:
        live = getattr(authority, "sessions", {}).get(sid) if authority is not None else None
        return subscription in getattr(live, "subscribers", {})
    except Exception:
        logger.debug("Conduit: couldn't read a chat's viewers", exc_info=True)
        return False


class AgentLookupError(RuntimeError):
    """The gateway's agent for a chat couldn't be read (not: it has none)."""


class _AuthorityChats:
    """Hermes' session API in the TUI gateway's shapes (``dispatch(frame,
    transport)`` and ``_sessions.get``), over the gateway's session authority:
    what the plugin's own chats (Watch jobs, a Watch call's Local Live chat,
    Pulse's turns) use. The calls block; run them off the gateway's loop."""

    # What work_broker tells this API from the TUI gateway's module by.
    serves_authority = True

    def __init__(self, runner: Any) -> None:
        self.runner = runner
        self._sessions = self
        self.lock = threading.Lock()
        self.links: weakref.WeakSet[_AuthorityLink] = weakref.WeakSet()

    def link(self, transport: Any) -> _AuthorityLink:
        with self.lock:
            link = getattr(transport, "_conduit_authority_link", None)
            if link is None or link.closed or link.chats is not self:
                if link is not None and not link.closed:
                    # The gateway's runner was replaced: the old link's view ends.
                    link.close()
                link = _AuthorityLink(self, transport)
                transport._conduit_authority_link = link
                self.links.add(link)
            return link

    # Callers with their own budget pass it to dispatch (the TUI registry's takes none).
    takes_timeout = True

    def dispatch(
        self, frame: dict, transport: Any, timeout: float = AUTHORITY_RPC_TIMEOUT_S
    ) -> dict:
        return self.link(transport).call(frame, timeout)

    def seen_approvals(self, transport: Any, home: Any, session_id: str) -> list | None:
        """The approvals a chat waits on as ``transport``'s view of it heard
        them, without asking the authority; None when it has no such view,
        and the caller reads the chat."""
        link = getattr(transport, "_conduit_authority_link", None)
        if link is None or link.closed or link.chats is not self:
            return None
        return link.seen_approvals(
            session_id, lambda subscription: _viewing(home, session_id, subscription)
        )

    def get(self, session_id: Any, default: Any = None) -> Any:
        """As the TUI gateway's chat record, only which transport views the
        chat; known only for a chat one of the plugin's own transports opened."""
        with self.lock:
            links = list(self.links)
        for link in links:
            if not link.closed and session_id in link.subscriptions:
                return {"transport": link.transport}
        return default

    def connect(self, link: _AuthorityLink) -> Any:
        """A connection for ``link`` (run on the gateway's loop)."""
        from gateway.session_controls import AuthorityConnection  # ty: ignore[import-not-found]

        authority = getattr(self.runner, "session_authority", None)
        if authority is None:
            raise RuntimeError("This gateway has no session authority")
        identity = {
            **AUTHORITY_IDENTITY,
            "instance_id": authority.instance_id,
            "profile_id": authority.profile_id,
        }
        return AuthorityConnection(authority, link, identity)

    def run(self, coroutine: Any, timeout: float = AUTHORITY_RPC_TIMEOUT_S) -> Any:
        loop = getattr(self.runner, "_gateway_loop", None)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop.is_closed():
            coroutine.close()
            raise RuntimeError("The gateway's loop isn't running")
        if running is loop:
            coroutine.close()
            raise RuntimeError("Called on the gateway's own loop")
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            if future.done():
                raise  # the call's own error, not this wait's
            # Nobody waits for it now; a call already in the authority's hands
            # may still have taken effect, which the caller's error says.
            future.cancel()
            raise TimeoutError(f"no answer within {timeout:g} s") from None

    def release(self, transport: Any) -> None:
        release(transport)

    @staticmethod
    def drop_surface(session_id: Any, text: Any) -> None:
        """Forgets the surface noted for a turn the authority didn't take."""
        if not isinstance(session_id, str) or not session_id or not isinstance(text, str):
            return
        try:
            turn_surface.discard_for_authority(session_id, text)
        except Exception:
            logger.debug("Conduit: a refused turn's surface couldn't be dropped", exc_info=True)

    @staticmethod
    def note_surface(transport: Any, session_id: Any, text: Any) -> None:
        """A turn the plugin's Watch transports submit names its surface, as
        Conduit's own reports do (turn_surface.py): the authority runs the
        turn without the transport."""
        surface = getattr(transport, "conduit_surface", None)
        if not session_id or not isinstance(text, str) or not surface:
            return
        try:
            if surface not in turn_surface.SURFACES:
                # The work broker's turns are from no screen: a report no
                # turn would take would only crowd out real ones.
                return
            turn_surface.record_for_authority(
                turn_surface.Report(
                    session_id,
                    turn_surface.text_sha256(text),
                    surface,
                    getattr(transport, "conduit_input", None),
                )
            )
        except Exception:
            logger.debug("Conduit: a Watch turn's surface couldn't be kept", exc_info=True)


_authority_chats: _AuthorityChats | None = None
_chats_lock = threading.Lock()


def session_api() -> _AuthorityChats | None:
    """The session API over this process's gateway authority, or None."""
    global _authority_chats
    gateway = runner()
    if gateway is None or getattr(gateway, "session_authority", None) is None:
        return None
    with _chats_lock:
        chats = _authority_chats
        if chats is None or chats.runner is not gateway:
            chats = _authority_chats = _AuthorityChats(gateway)
    return chats


def release(transport: Any) -> None:
    """Ends ``transport``'s connection to the authority, if it has one."""
    link = getattr(transport, "_conduit_authority_link", None)
    close = getattr(link, "close", None)
    if callable(close):
        close()
