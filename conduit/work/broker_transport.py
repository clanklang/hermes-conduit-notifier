"""Adapt Hermes session calls to the broker's request and response flow."""

from __future__ import annotations

import contextvars
import sys
import threading
import uuid
from collections.abc import Callable
from typing import Any

CALL_TIMEOUT_S = 45.0
# Hermes answers a submit another surface refused with this code, and says
# why in data.reason: SESSION_NOT_OWNED (another window holds the chat),
# SESSION_OWNER_BUSY (the window that holds it is mid-turn and sent nothing;
# send it again when the turn ends) or SESSION_OWNER_UNCONFIRMED (it may
# already be queued there, so it's never sent again). Issue 2522.
NOT_OWNED = 4090
OWNER_BUSY = "SESSION_OWNER_BUSY"
OWNER_UNCONFIRMED = "SESSION_OWNER_UNCONFIRMED"


class BrokerError(Exception):
    def __init__(
        self, message: str, code: Any = None, timed_out: bool = False, reason: str = ""
    ) -> None:
        super().__init__(message)
        self.code = code
        # The call gave up waiting while its thread ran on: what it asked
        # Hermes for may still happen.
        self.timed_out = timed_out
        # Hermes' data.reason, the refusal's machine-readable word.
        self.reason = reason
        # Raised while sending the words themselves (Broker.send), not while
        # reopening the session before them.
        self.submitted = False

    @property
    def not_owned(self) -> bool:
        """Another window holds the session. A 4090 with another reason
        isn't: Hermes words several refusals with that code."""
        if self.reason:
            return self.reason == "SESSION_NOT_OWNED"
        return self.code == NOT_OWNED or "SESSION_NOT_OWNED" in str(self)

    @property
    def owner_busy(self) -> bool:
        """The window that holds the session is mid-turn: nothing was sent."""
        return self.reason == OWNER_BUSY

    @property
    def uncertain(self) -> bool:
        """What was asked may still happen (a call that gave up waiting, or
        a send Hermes couldn't confirm), so it's never sent again."""
        return self.timed_out or self.reason == OWNER_UNCONFIRMED

    @property
    def unsupported(self) -> bool:
        message = str(self).lower()
        return self.code == -32601 or "method not found" in message or "unknown method" in message


def _authority_api() -> Any:
    """The session API over this process's gateway authority (gateway_chats.py), or None."""
    try:
        from ..chats import gateway_chats
    except ImportError:
        return None
    return gateway_chats.session_api()


def _gateway_runs_here() -> bool:
    return getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None) is not None


def on_authority(api: Any) -> bool:
    return getattr(api, "serves_authority", False) is True


def server() -> Any:
    """Hermes' session API when this process hosts the chats, else None: the
    gateway's session authority where its listener runs here, else the
    dashboard's TUI gateway module."""
    authority = _authority_api()
    if authority is not None:
        return authority
    if _gateway_runs_here():
        # Never the listener's TUI registry, even when the authority can't be
        # reached: nobody else sees its chats, and it would hold them.
        return None
    module = sys.modules.get("tui_gateway.server")
    if module is None or not callable(getattr(module, "dispatch", None)):
        return None
    sessions = getattr(module, "_sessions", None)
    methods = getattr(module, "_methods", None)
    if (
        sessions is None
        or not callable(getattr(sessions, "get", None))
        or not isinstance(methods, dict)
    ):
        return None
    return module


class _Transport:
    """The broker's end of the sessions it runs. Hermes writes their events
    here as it would to a socket; responses to the broker's own calls are
    picked out, the rest is dropped (the registry follows a session through
    the plugin's hooks, which see it whoever holds it). ``_closed`` is what
    Hermes' session reaper reads."""

    # Turns the broker sends are Conduit's (reply_sources.py), from no screen.
    conduit_client = "conduit"
    conduit_surface = "work"

    def __init__(self) -> None:
        self._closed = False
        self._lock = threading.Lock()
        self._waiters: dict[str, tuple[threading.Event, list]] = {}

    def write(self, obj: dict) -> bool:
        if self._closed:
            return False
        if isinstance(obj, dict) and "method" not in obj and isinstance(obj.get("id"), str):
            with self._lock:
                waiter = self._waiters.get(obj["id"])
            if waiter is not None:
                waiter[1].append(obj)
                waiter[0].set()
        return True

    def close(self) -> None:
        self._closed = True

    def expect(self, rid: str) -> tuple[threading.Event, list]:
        waiter = (threading.Event(), [])
        with self._lock:
            self._waiters[rid] = waiter
        return waiter

    def forget(self, rid: str) -> None:
        with self._lock:
            self._waiters.pop(rid, None)


_transport = _Transport()


def _on_own_thread(work: Callable[[], Any], timeout: float = CALL_TIMEOUT_S) -> Any:
    """Runs ``work`` on a new thread with no transport bound, and returns
    what it returned (or raises what it raised)."""
    out: list = []
    failed: list = []

    def run() -> None:
        try:
            transport_module = sys.modules.get("tui_gateway.transport")
            if transport_module is not None and hasattr(transport_module, "bind_transport"):
                transport_module.bind_transport(None)
            out.append(work())
        except BaseException as error:
            failed.append(error)

    thread = threading.Thread(
        target=contextvars.Context().run, args=(run,), name="conduit-work-broker", daemon=True
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise BrokerError("Hermes didn't answer in time", timed_out=True)
    if failed:
        raise failed[0]
    return out[0] if out else None


def _answer(response: Any, method: str) -> dict:
    if not isinstance(response, dict):
        raise BrokerError(f"{method} gave no answer")
    error = response.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else str(error)
        code = error.get("code") if isinstance(error, dict) else None
        data = error.get("data") if isinstance(error, dict) else None
        reason = data.get("reason") if isinstance(data, dict) else ""
        reason = reason if isinstance(reason, str) else ""
        # gateway_chats answers a call that ran out of time this way: it may
        # still have reached Hermes, as a timed-out TUI call may.
        timed_out = isinstance(message, str) and message.endswith(
            "timed out; it may still have started"
        )
        raise BrokerError(
            f"{message or method + ' failed'}{f' ({reason})' if reason else ''}"[:300],
            code=code,
            timed_out=timed_out,
            reason=reason,
        )
    result = response.get("result")
    return result if isinstance(result, dict) else {}


def dispatch(api: Any, profile: str, method: str, params: dict, timeout: float) -> dict:
    if on_authority(api):
        # Its sibling profile's chat is found only by the profile the request names.
        params = {**params, "profile": profile}

        def ask() -> Any:
            return api.dispatch(
                {
                    "jsonrpc": "2.0",
                    "id": f"conduit-work-{uuid.uuid4().hex[:12]}",
                    "method": method,
                    "params": params,
                },
                _transport,
                timeout,
            )

        return _answer(_on_own_thread(ask, timeout + 5), method)

    def call() -> Any:
        rid = f"conduit-work-{uuid.uuid4().hex[:12]}"
        done, box = _transport.expect(rid)
        try:
            response = api.dispatch(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, _transport
            )
            if response is None:
                # A slow method answers from Hermes' worker pool.
                if not done.wait(timeout):
                    raise BrokerError(f"{method} timed out", timed_out=True)
                response = box[0]
            return response
        finally:
            _transport.forget(rid)

    return _answer(_on_own_thread(call, timeout + 5), method)
