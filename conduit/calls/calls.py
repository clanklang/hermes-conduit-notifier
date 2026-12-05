"""Hermes calls you (#449): turning a watched job's end into a call request.

The turn-end hooks hand every top-level turn end here. A turn of a session
Conduit watches consumes the watch (calls_store) and, within the user's
limits, sends a ``call.requested`` event in place of the push the hook would
have sent. Delivery retries a transport or relay failure with the same event
id, which the relay dedupes; a rejection (an older relay, the relay's daily
ceiling), a relay that took the event but couldn't reach Apple, or a final
failure sends that ordinary push instead, so the user still hears about the
job.

A job that ends while its watch is held (the user's call is still going)
gets its ordinary push; the call waits. A waiter thread calls once the hold
runs out unreleased (the phone went away mid-call), and every turn end
sweeps for such calls too, so a gateway restart doesn't lose one.

Hermes asks for a call itself through the ``conduit_call_user`` tool (a watch
on the asking session, see ``tool_watch``). With alert calls on, an approval
or question left unanswered calls through the same waiter (``alert``), and a
failed turn calls in place of its push (``failed_turn``). An alert from a
turn the user is following on a screen (Hermes Desktop, the dashboard, a
terminal, or its chat open in Conduit) waits longer, and a failed one there
sends its push: they're likely reading it already (notifier #474).

A call the user declined or didn't answer comes back from Conduit (the
dashboard's outcome route), and the next turn of its chat tells Hermes so
(``outcome_note``): nothing rings again.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

from ... import (  # ty: ignore[import-not-found]
    chat_on_screen,
    client,
    location_profiles,
    reply_sources,
    turn_surface,
)
from ...calls_store import ALERT_DELAY_S, MAX_HOLD_S, CallStore  # ty: ignore[import-not-found]

# Bound at import, so a test that stands in for client still leaves the exit
# order on the real one.
from ...client import run_before_exit_drain, stop_running_before_exit_drain  # ty: ignore[import-not-found]
from ...location_store import LocationStore  # ty: ignore[import-not-found]
from .approval_follow import follow_approval as follow_approval
from .call_text import call_delivery as call_delivery
from .call_text import call_event as call_event
from .call_text import outcome_note as outcome_note
from .waiting_cards import answer_in_writing as answer_in_writing
from .waiting_cards import forget_waiting_card as forget_waiting_card
from .waiting_cards import has_call_answers as has_call_answers
from .waiting_cards import keep_waiting_card as keep_waiting_card
from .waiting_cards import note_waiting as note_waiting
from .waiting_cards import taken_answers as taken_answers

logger = logging.getLogger("hermes.plugins.conduit_push")

# A call's title names the bot that calls, as the ring does (issue 2540):
# "Cortana wants to talk", and "Hermes wants to talk" for a main bot nobody
# named. Conduit writes its own from the push's `profile_name`.
CALL_TITLE = "{name} wants to talk"
# Seconds to wait before each delivery attempt.
DELIVERY_DELAYS_S = (0.0, 2.0, 4.0)
# How long a turn's end waits for its call requests to reach the relay. A cron
# job's worker process exits right after its turn, taking a delivery thread
# with it mid-send (#388); the bound keeps a slow relay from holding the turn.
DELIVERY_WAIT_S = 3.0
# How long the process's exit waits for call requests still on their way
# (their retries, or the usual push they fall back to).
EXIT_WAIT_S = 10.0
# The relay's errors for an event it took but Apple didn't (relay/src/server.mjs).
APNS_FAILURES = frozenset({"apns_rejected", "apns_unreachable"})


def _spawn(work: Callable[[], None]) -> bool:
    """Starts ``work`` on a thread of its own; False when the plugin is unloaded."""
    if _stopped.is_set():
        return False
    # Under the profile that started the work (see client.enqueue).
    threading.Thread(
        target=contextvars.copy_context().run, args=(work,), name="conduit-call", daemon=True
    ).start()
    return True


# Deliveries still on their way, each with what's set once it ends, for the
# wait at exit.
_in_flight: set[threading.Event] = set()
_in_flight_lock = threading.Lock()


def _note_ring(event: dict[str, Any]) -> None:
    """Keeps the call for Conduit on a computer (GET /calls/rings), which rings
    for it beside the iPhone: only once the relay says the iPhone rang, so a
    call that fell back to a push, or rang nowhere ("Ring like a phone call"
    off), never rings a computer. With no iPhone paired, a computer asking
    for rings rings on its own (_ring_computer_only). Never stops the call
    itself."""
    try:
        _store(get_hermes_home()).add_ring(
            event.get("call"),
            name=event.get("profile_name", ""),
            title=event.get("title", ""),
            body=event.get("body", ""),
        )
    except Exception:
        logger.warning("Conduit could not keep a call for its computers", exc_info=True)


def _deadline() -> float:
    return time.monotonic() + DELIVERY_WAIT_S


def _deliver_waited(
    event: dict[str, Any], fallback: dict[str, Any] | None, deadline: float | None = None
) -> None:
    """Delivers ``event`` on its own thread, returning once it's done or at
    ``deadline`` (DELIVERY_WAIT_S from now), whichever comes first. Retries go
    on past it, and the process's exit waits for them (_wait_at_exit)."""
    if _stopped.is_set():
        return
    done = threading.Event()

    def work() -> None:
        try:
            deliver(event, fallback)
        finally:
            with _in_flight_lock:
                _in_flight.discard(done)
            done.set()

    with _in_flight_lock:
        _in_flight.add(done)
    try:
        started = _spawn(work)
    except BaseException:
        with _in_flight_lock:
            _in_flight.discard(done)
        raise
    if started is False:  # unloaded meanwhile
        with _in_flight_lock:
            _in_flight.discard(done)
        return
    done.wait(max(0.0, (_deadline() if deadline is None else deadline) - time.monotonic()))


def _wait_at_exit() -> None:
    """At interpreter exit: waits up to EXIT_WAIT_S for deliveries still on
    their way. Daemon threads still run while atexit does. Client's drain runs
    it first (client.run_before_exit_drain), so a fallback it queues still
    goes, whichever module started last (notifier 1272)."""
    if _stopped.is_set():
        return
    deadline = time.monotonic() + EXIT_WAIT_S
    with _in_flight_lock:
        pending = list(_in_flight)
    for done in pending:
        done.wait(max(0.0, deadline - time.monotonic()))
    left = sum(not done.is_set() for done in pending)
    if left:
        logger.info("Conduit left %d call request(s) unsent at exit", left)


run_before_exit_drain(_wait_at_exit)


# Homes with a waiter thread running, so a burst of held turn ends starts one,
# and what wakes each early.
_waiting: set[str] = set()
_wakes: dict[str, threading.Event] = {}
_waiting_lock = threading.Lock()
# Set while the plugin is unloaded (stop()): no call request goes out and the
# waiters end. A waiter from before a stop() ends even if start() ran
# meanwhile: it belongs to an older generation.
_stopped = threading.Event()
_generation = 0


def start() -> None:
    _stopped.clear()
    # Back before client's drain, where stop() took it off.
    run_before_exit_drain(_wait_at_exit)


def stop() -> None:
    """The plugin is being unloaded: held calls stay in the store (the next
    load's resume() waits on them again) but nothing here sends them."""
    global _generation
    # Off client's exit list, so it doesn't hold this load's modules (#1262).
    stop_running_before_exit_drain(_wait_at_exit)
    with _waiting_lock:
        _stopped.set()
        _generation += 1
        wakes = list(_wakes.values())
        _waiting.clear()
        _wakes.clear()
    for wake in wakes:
        wake.set()


def _sleep(seconds: float, wake: threading.Event | None = None) -> None:
    """Sleeps ``seconds``, or until ``wake`` is set."""
    if wake is None:
        time.sleep(seconds)
    else:
        wake.wait(seconds)


def _clock() -> float:
    return time.time()


def _store(home: Any) -> CallStore:
    return CallStore(
        home, clock=lambda: _clock(), place_blocked=lambda settings: _place_blocked(home, settings)
    )


def _place_blocked(home: Any, settings: dict[str, Any]) -> bool:
    """Whether the user is at a saved place they don't want calls at (or
    Conduit can't say where they are and they asked to count that too)."""
    # A profile reading another's shared location is held back by it too.
    store, _ = location_profiles.store_for(
        home, lambda path: LocationStore(path, clock=lambda: _clock())
    )
    place = store.latest_place()
    known = place is not None and place["trusted"] and not place["paused"]
    if not known:
        return bool(settings["avoid_unknown_place"])
    return place["place_id"] in settings["avoid_places"]


def turn_ended(
    session_id: str, outcome: str, *, profile: str, fallback: dict[str, Any] | None
) -> bool:
    """A top-level turn of ``session_id`` ended with ``outcome``.

    True when a call request now owns the user's notice: the caller must not
    send ``fallback`` itself (delivery sends it if the call can't go out).
    False when no watch covers the session or the call was held back by the
    user's settings or limits; the caller sends its usual push.
    """
    if not session_id:
        return False
    # A hook must never break the turn: every step below is guarded.
    try:
        home = get_hermes_home()
        store = _store(home)
    except Exception:
        logger.warning("Conduit could not open call watches for this turn", exc_info=True)
        return False
    # One wait for every call this turn end sends.
    deadline = _deadline()
    try:
        # Watches consumed here are sent even if this turn's own check fails.
        _send_due(store.fire_due(), profile, deadline)
    except Exception:
        logger.warning("Conduit could not sweep held calls", exc_info=True)
    try:
        result = store.fire(session_id, outcome)
    except Exception:
        logger.warning("Conduit could not check call watches for this turn", exc_info=True)
        return False
    if result is None:
        return False
    if result["status"] == "held":
        # The call waits for the user's call to end; this turn's own push
        # goes out as usual.
        try:
            _wait_for_holds(home, profile)
        except Exception:
            logger.warning("Conduit could not wait on a held call", exc_info=True)
        return False
    if result["status"] != "call":
        logger.info(
            "Conduit call for a finished job held back: %s",
            result.get("reason") or result["status"],
        )
        return False
    try:
        event = call_event(result["watch"], outcome, session_id=session_id, profile=profile)
        _deliver_waited(event, fallback, deadline)
    except Exception:
        logger.warning("Conduit could not send a call request", exc_info=True)
        return False
    return True


def _send_due(results: list[dict[str, Any]], profile: str, deadline: float | None = None) -> None:
    """Calls for jobs that ended during a hold that ran out. Their ordinary
    push went out when they ended, so there is nothing to fall back to. All
    of them wait together, until ``deadline`` (DELIVERY_WAIT_S from now)."""
    if deadline is None:
        deadline = _deadline()
    for result in results:
        if result["status"] != "call":
            logger.info(
                "Conduit call for a finished job held back: %s",
                result.get("reason") or result["status"],
            )
            continue
        # One that can't go out never stops the rest: they're consumed too.
        try:
            event = call_event(
                result["watch"], result["outcome"], session_id=result["session_id"], profile=profile
            )
            _deliver_waited(event, None, deadline)
        except Exception:
            logger.warning("Conduit could not send a held call", exc_info=True)


def resume(profile: str) -> None:
    """At start-up: a hold over an ended job that was waiting when the
    agent stopped gets its waiter back, so it doesn't wait for a turn."""
    try:
        home = get_hermes_home()
        if _store(home).next_due() is not None:
            _wait_for_holds(home, profile)
    except Exception:
        logger.warning("Conduit could not resume held calls", exc_info=True)


def _wait_for_holds(home: Any, profile: str) -> None:
    """Sleeps until each hold over an ended job runs out, then calls for it
    unless Conduit released or removed the watch meanwhile."""
    key = str(home)
    with _waiting_lock:
        if _stopped.is_set():
            return
        if key in _waiting:
            # It may now be due sooner than the waiter wakes (an alert's
            # minute beside a long hold): the waiter looks again.
            if key in _wakes:
                _wakes[key].set()
            return
        _waiting.add(key)
    try:
        _spawn(_waiter(home, profile, key, _generation))
    except BaseException:
        with _waiting_lock:
            _waiting.discard(key)
        raise


def _waiter(home: Any, profile: str, key: str, generation: int = 0) -> Callable[[], None]:
    def wait() -> None:
        try:
            # Inside the try: a store that can't open must still let go of
            # the key, or no later hold for this home starts a waiter.
            store = _store(home)
            while True:
                # Under the lock: a hold that starts now either shows up here
                # or wakes this waiter, or starts its own.
                with _waiting_lock:
                    if generation != _generation:  # stop() already let go of its key
                        return
                    due_at = store.next_due()
                    if due_at is None:
                        _waiting.discard(key)
                        _wakes.pop(key, None)
                        return
                    wake = _wakes.setdefault(key, threading.Event())
                    wake.clear()
                _sleep(max(0.0, due_at - store.clock()) + 1.0, wake)
                if generation != _generation:
                    return
                _send_due(store.fire_due(), profile)
        except Exception:
            logger.warning("Conduit stopped waiting on a held call", exc_info=True)
            with _waiting_lock:
                if generation == _generation:
                    _waiting.discard(key)
                    _wakes.pop(key, None)

    return wait


def settings() -> dict[str, Any]:
    return _store(get_hermes_home()).settings()


def tool_watch(session_id: str, reason: str, *, asked: bool) -> dict[str, Any]:
    """The conduit_call_user tool: call when this turn of ``session_id``
    ends. The store's answer; raises ValueError like ``add_tool_watch``."""
    return _store(get_hermes_home()).add_tool_watch(session_id, reason, asked)


def in_call() -> bool:
    """Whether the user is in a voice call with Hermes right now, so nothing
    rings. Never raises: an unreadable store reads as not in a call."""
    try:
        return _store(get_hermes_home()).in_call()
    except Exception:
        return False


def alert(
    session_id: str, kind: str, reason: str, *, profile: str, turn_session_id: str = ""
) -> None:
    """Hermes waits on the user's approval or answer: call if it stays
    unanswered (alert calls on). ``turn_session_id``: the id the turn hooks
    know the session by when ``session_id`` is the gateway's key, so the
    turn's end drops the alert and its outcome reaches the next turn. Never
    raises: a hook calls this."""
    ids = list(dict.fromkeys(value for value in (session_id, turn_session_id) if value))
    if not ids:
        return
    try:
        home = get_hermes_home()
        store = _store(home)
        delay = _screen_delay(kind) if _quiet_at_screen(store, home, ids) else ALERT_DELAY_S
        if store.add_alert(ids, kind, reason, delay_s=delay) is not None:
            _wait_for_holds(home, profile)
    except Exception:
        logger.warning("Conduit could not set up an alert call", exc_info=True)


def cancel_alerts(session_id: str, kind: str | None = None) -> None:
    """The user answered: no call for it, and nothing left for a call to
    answer. Never raises."""
    if not session_id:
        return
    try:
        store = _store(get_hermes_home())
        store.cancel_alerts(session_id, kind)
        store.forget_waiting(session_id, kind)
    except Exception:
        logger.warning("Conduit could not cancel an alert call", exc_info=True)


def failed_turn(
    session_id: str, *, profile: str, fallback: dict[str, Any] | None, turn_id: Any = None
) -> bool:
    """A turn no watch covers failed: with alert calls on, the call takes the
    place of ``fallback`` (True, like ``turn_ended``). ``turn_id`` keeps a
    replayed hook to the same call."""
    if not session_id:
        return False
    try:
        home = get_hermes_home()
        store = _store(home)
        seed = "" if turn_id is None else str(turn_id)
        # Seeded like a call, so a replay that can't tell where the turn came
        # from doesn't ring beside the push this one sends.
        result = store.alert_now(
            session_id,
            "failed",
            "",
            seed=seed,
            at_screen=_quiet_at_screen(store, home, [session_id]),
        )
    except Exception:
        logger.warning("Conduit could not check alert calls for a failed turn", exc_info=True)
        return False
    if result is None:
        return False
    if result["status"] != "call":
        logger.info(
            "Conduit call for a failed turn held back: %s", result.get("reason") or result["status"]
        )
        return False
    try:
        event = call_event(result["watch"], "failed", session_id=session_id, profile=profile)
        _deliver_waited(event, fallback)
    except Exception:
        logger.warning("Conduit could not send a call request", exc_info=True)
        return False
    return True


# Where a turn's message came from (reply_sources.turn_source) when the user
# sent it from a screen they're sitting at.
SCREEN_SOURCES = frozenset({"desktop", "terminal"})


# Hermes' own terminal app, whose turns have no app socket to tell by.
TERMINAL_PLATFORMS = frozenset({"cli", "tui"})


# How long an approval or question at a screen waits before it calls: long
# enough to read and answer there, short enough to reach a user who left.
# (add_alert takes no longer than a hold.)
SCREEN_ALERT_DELAY_S = min(600, MAX_HOLD_S)


# Hermes denies an approval nobody answers after approvals.timeout (300 s
# when it can't be read): an approval's call at a screen rings this long
# before then, so there's time to answer it.
APPROVAL_TIMEOUT_S = 300.0


# The same for a question (clarify) on a Hermes too old to say: its timeout
# (agent.clarify_timeout) was an hour then, and is 90 s from Hermes v0.23.
CLARIFY_TIMEOUT_S = 3600.0


# How long before Hermes gives up the call rings.
ANSWER_MARGIN_S = 90.0


def _screen_delay(kind: str) -> int:
    """How long an alert at a screen waits: SCREEN_ALERT_DELAY_S, but rung
    while Hermes still waits for the answer. Never less than an alert
    anywhere else waits."""
    timeout = _approval_timeout() if kind == "approval" else _clarify_timeout()
    if timeout <= 0 and kind != "approval":  # a question that never times out
        return SCREEN_ALERT_DELAY_S
    return int(max(ALERT_DELAY_S, min(SCREEN_ALERT_DELAY_S, timeout - ANSWER_MARGIN_S)))


def _approval_timeout() -> float:
    """Hermes' own approval timeout (approvals.timeout), else its default."""
    try:
        try:
            # Newer Hermes keeps it in tools.approval_context.
            from tools.approval_context import _get_approval_timeout  # ty: ignore[import-not-found]
        except ImportError:
            from tools.approval import _get_approval_timeout  # ty: ignore[import-not-found]
        return float(_get_approval_timeout())
    except Exception:
        return APPROVAL_TIMEOUT_S


def _clarify_timeout() -> float:
    """Hermes' clarify timeout (0: none), else its default."""
    try:
        from tools.clarify_gateway import get_clarify_timeout  # ty: ignore[import-not-found]

        return float(get_clarify_timeout())
    except Exception:
        return CLARIFY_TIMEOUT_S


def _quiet_at_screen(store: CallStore, home: Any, session_ids: list[str]) -> bool:
    """Whether an alert call about this turn should hold back: the user keeps
    "quiet at a screen" on and is following the turn on one. Called from the
    turn's own hooks, which is where Hermes binds its source."""
    settings = store.settings()
    return (
        settings["enabled"]
        and settings["alerts"]
        and settings["quiet_at_screen"]
        and _at_screen(home, session_ids)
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
        if not woken and reply_sources.turn_source(platform, transport) in SCREEN_SOURCES:
            return True
        # Hermes' terminal app: no app socket, and not a messaging platform.
        # A fanout is app clients (a chat open on several), never a terminal.
        if (
            not woken
            and not reply_sources._is_app_socket(transport)
            and reply_sources._fanout_peers(transport) is None
            and isinstance(platform, str)
            and platform.strip().lower() in TERMINAL_PLATFORMS
        ):
            return True
    except Exception:
        logger.debug("Conduit could not tell where this turn came from", exc_info=True)
    try:
        return any(chat_on_screen.on_screen(home, value) for value in session_ids)
    except Exception:
        logger.debug("Conduit's on-screen chats unreadable", exc_info=True)
        return False


def can_ring() -> bool:
    """Whether a call from Hermes can ring anywhere: an iPhone is paired, or
    Conduit on a computer asked for rings lately (a computer with no iPhone,
    which rings by itself). Never raises."""
    try:
        if client.load_state() is not None:
            return True
        return _store(get_hermes_home()).computer_known()
    except Exception:
        return False


def _ring_computer_only(event: dict[str, Any]) -> None:
    """No iPhone is paired: the call rings Conduit on a computer that's
    asking for rings, and goes nowhere else (no push has a phone to reach)."""
    try:
        listens = _store(get_hermes_home()).computer_listens()
    except Exception:
        listens = False
    if listens:
        logger.info("Conduit call request: rang Conduit on a computer (no iPhone is paired)")
        _note_ring(event)
    else:
        logger.info(
            "Conduit call request dropped: no iPhone is paired and no computer is asking for rings"
        )


def deliver(event: dict[str, Any], fallback: dict[str, Any] | None) -> None:
    if client.load_state() is None:
        if _stopped.is_set():
            logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        _ring_computer_only(event)
        return
    relay_failed = False
    for delay in DELIVERY_DELAYS_S:
        if delay:
            _sleep(delay)
        if _stopped.is_set():
            logger.info("Conduit call request dropped: the plugin was unloaded")
            return
        try:
            answer = client.send_now(event)
        except RuntimeError as error:
            if (
                getattr(error, "status", 0) >= 500
                and getattr(error, "detail", "") not in APNS_FAILURES
            ):
                # The relay (or a proxy in front of it) failed to handle it:
                # worth another try.
                logger.warning("Conduit call request delivery failed: %s", error)
                relay_failed = True
                continue
            # The relay refused it, the profile lost its pairing, or the
            # relay took it and Apple didn't. The relay gives the id back
            # after an Apple failure, so a retry would be sent again, but
            # Apple just refused or couldn't be reached: the usual push
            # goes instead, at once, rather than a ring that comes late.
            logger.warning("Conduit call request refused: %s", error)
            break
        except Exception as error:
            logger.warning("Conduit call request delivery failed: %s", error)
            continue
        # After a failure, a duplicate doesn't say the call went: an older
        # relay kept the id of an event it failed to send, and
        # answers the retry as a duplicate without sending it. Today's
        # relay gives a failed send's id back, so there a duplicate means an
        # earlier try did go, and the usual push below comes as a second
        # notice: one too many beats none.
        if not (relay_failed and isinstance(answer, dict) and answer.get("duplicate")):
            logger.info("Conduit call request: %s", call_delivery(answer))
            if (
                isinstance(answer, dict)
                and answer.get("rang") is True
                and answer.get("duplicate") is not True
            ):
                _note_ring(event)
            return
        logger.warning("Conduit call request was taken but never sent")
        break
    if fallback is not None and not client.enqueue(fallback):
        logger.warning("Conduit could not queue the usual push for a call that didn't go out")
