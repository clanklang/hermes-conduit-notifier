"""Deliver a prepared call and handle device and screen availability."""

from __future__ import annotations

from typing import Any

from ... import (  # ty: ignore[import-not-found]
    chat_on_screen,
    reply_sources,
    turn_surface,
)
from . import calls as _runtime
from .call_text import call_delivery
from .calls_store import ALERT_DELAY_S, CallStore


def _screen_delay(kind: str) -> int:
    """How long an alert at a screen waits: SCREEN_ALERT_DELAY_S, but rung
    while Hermes still waits for the answer. Never less than an alert
    anywhere else waits."""
    timeout = _runtime._approval_timeout() if kind == "approval" else _runtime._clarify_timeout()
    if timeout <= 0 and kind != "approval":  # a question that never times out
        return _runtime.SCREEN_ALERT_DELAY_S
    return int(
        max(ALERT_DELAY_S, min(_runtime.SCREEN_ALERT_DELAY_S, timeout - _runtime.ANSWER_MARGIN_S))
    )


def _approval_timeout() -> float:
    """Hermes' own approval timeout (approvals.timeout), else its default."""
    try:
        try:
            from tools.approval_context import _get_approval_timeout  # ty: ignore[import-not-found]
        except ImportError:
            from tools.approval import _get_approval_timeout  # ty: ignore[import-not-found]
        return float(_get_approval_timeout())
    except Exception:
        return _runtime.APPROVAL_TIMEOUT_S


def _clarify_timeout() -> float:
    """Hermes' clarify timeout (0: none), else its default."""
    try:
        from tools.clarify_gateway import get_clarify_timeout  # ty: ignore[import-not-found]

        return float(get_clarify_timeout())
    except Exception:
        return _runtime.CLARIFY_TIMEOUT_S


def _quiet_at_screen(store: CallStore, home: Any, session_ids: list[str]) -> bool:
    """Whether an alert call about this turn should hold back: the user keeps
    "quiet at a screen" on and is following the turn on one. Called from the
    turn's own hooks, which is where Hermes binds its source."""
    settings = store.settings()
    return (
        settings["enabled"]
        and settings["alerts"]
        and settings["quiet_at_screen"]
        and _runtime._at_screen(home, session_ids)
    )


def _at_screen(home: Any, session_ids: list[str]) -> bool:
    """Whether this turn's message came from Hermes Desktop, the dashboard or
    a terminal, or Conduit has its chat on screen. Unknown counts as not, so
    a fault here can only let a call through."""
    try:
        platform = reply_sources.current_platform()
        transport = reply_sources.current_transport()
        # The plugin's own work update was sent from no screen, whichever
        # client has the chat open; Conduit's on-screen chats still count.
        woken = any(turn_surface.woken(value) for value in session_ids)
        if not woken and reply_sources.turn_source(platform, transport) in _runtime.SCREEN_SOURCES:
            return True
        # Hermes' terminal app: no app socket, and not a messaging platform.
        # A fanout is app clients (a chat open on several), never a terminal.
        if (
            not woken
            and not reply_sources._is_app_socket(transport)
            and reply_sources._fanout_peers(transport) is None
            and isinstance(platform, str)
            and platform.strip().lower() in _runtime.TERMINAL_PLATFORMS
        ):
            return True
    except Exception:
        _runtime.logger.debug("Conduit could not tell where this turn came from", exc_info=True)
    try:
        return any(chat_on_screen.on_screen(home, value) for value in session_ids)
    except Exception:
        _runtime.logger.debug("Conduit's on-screen chats unreadable", exc_info=True)
        return False


def can_ring() -> bool:
    """Whether a call from Hermes can ring anywhere: an iPhone is paired, or
    Conduit on a computer asked for rings lately (a computer with no iPhone,
    which rings by itself). Never raises."""
    try:
        if _runtime.client.load_state() is not None:
            return True
        return _runtime._store(_runtime.get_hermes_home()).computer_known()
    except Exception:
        return False


def _ring_computer_only(event: dict[str, Any]) -> None:
    """No iPhone is paired: the call rings Conduit on a computer that's
    asking for rings, and goes nowhere else (no push has a phone to reach)."""
    try:
        listens = _runtime._store(_runtime.get_hermes_home()).computer_listens()
    except Exception:
        listens = False
    if listens:
        _runtime.logger.info(
            "Conduit call request: rang Conduit on a computer (no iPhone is paired)"
        )
        _runtime._note_ring(event)
    else:
        _runtime.logger.info(
            "Conduit call request dropped: no iPhone is paired and no computer is asking for rings"
        )


def deliver(event: dict[str, Any], fallback: dict[str, Any] | None) -> None:
    if _runtime.client.load_state() is None:
        if _runtime._stopped.is_set():
            _runtime.logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        _ring_computer_only(event)
        return
    relay_failed = False
    for delay in _runtime.DELIVERY_DELAYS_S:
        if delay:
            _runtime._sleep(delay)
        if _runtime._stopped.is_set():
            _runtime.logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        try:
            answer = _runtime.client.send_now(event)
        except RuntimeError as error:
            if (
                getattr(error, "status", 0) >= 500
                and getattr(error, "detail", "") not in _runtime.APNS_FAILURES
            ):
                # The relay (or a proxy in front of it) failed to handle it:
                # worth another try.
                _runtime.logger.warning("Conduit call request delivery failed: %s", error)
                relay_failed = True
                continue
            # The relay refused it, the profile lost its pairing, or the
            # relay took it and Apple didn't. The relay gives the id back
            # after an Apple failure, so a retry would be sent again, but
            # Apple just refused or couldn't be reached: the usual push
            # goes instead, at once, rather than a ring that comes late.
            _runtime.logger.warning("Conduit call request refused: %s", error)
            break
        except Exception as error:
            _runtime.logger.warning("Conduit call request delivery failed: %s", error)
            continue
        # After a failure, a duplicate doesn't say the call went: an older
        # relay kept the id of an event it failed to send, and
        # answers the retry as a duplicate without sending it. Today's
        # relay gives a failed send's id back, so there a duplicate means an
        # earlier try did go, and the usual push below comes as a second
        # notice: one too many beats none.
        if not (relay_failed and isinstance(answer, dict) and answer.get("duplicate")):
            _runtime.logger.info("Conduit call request: %s", call_delivery(answer))
            if (
                isinstance(answer, dict)
                and answer.get("rang") is True
                and answer.get("duplicate") is not True
            ):
                _runtime._note_ring(event)
            return
        _runtime.logger.warning("Conduit call request was taken but never sent")
        break
    if fallback is not None and not _runtime.client.enqueue(fallback):
        _runtime.logger.warning(
            "Conduit could not queue the usual push for a call that didn't go out"
        )
