"""Run a Pulse tick and choose which work can start."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import home_chat as _home_chat
from . import pulse as _runtime
from . import pulse_ahead as ahead
from . import pulse_brief as brief
from . import pulse_candidates as candidates
from . import pulse_claims as claims
from . import pulse_delivery as delivery
from . import pulse_followup as followup
from . import pulse_host as host
from . import pulse_learning as learning
from . import pulse_memory as memory
from . import pulse_places as places
from . import pulse_prefs as prefs
from . import pulse_proposals as proposals
from . import pulse_quiet as quiet
from . import pulse_report as report
from . import pulse_spots as spots
from . import pulse_store as store
from . import report_run as _report_run
from .delivery_cards import _turn_cards
from .model_access import turn_model
from .pulse_brief import BRIEF


def _hosts_chats() -> bool:
    """Whether this process hosts Conduit's chats: the dashboard (or `hermes
    serve`) publishes a session host to plugins, and its method table is
    loaded; a gateway serving its own listener (the Webapp) runs them on its
    session authority (hermes-conduit#1618). The messaging gateway alone and
    the CLI have neither. A Hermes from before the plugin manager knew of a
    session host (before v0.22.0, notifier#513) has no such flag: there the
    dashboard is the process with its web server loaded."""
    if host.on_authority():
        return True
    manager = getattr(_runtime._ctx, "_manager", None)
    if hasattr(manager, "has_tui_message_injector"):
        return bool(manager.has_tui_message_injector) and host.available()
    return _dashboard_here() and host.available()


def _dashboard_here() -> bool:
    return _runtime.DASHBOARD_MODULE in sys.modules


def host_problem() -> str:
    """Why the dashboard answering a request can't run Pulse: "hermes_too_old"
    when its Hermes has no session host Pulse can send turns through, else "".
    A gateway's listener is left out: its chats wait on its session authority.
    From the process alone, never _ctx: the dashboard's routes load their own
    copy of this module (core._plugin_package_module), which never registers."""
    if not _dashboard_here() or host.gateway_runs_here() or host.available():
        return ""
    return "hermes_too_old"


def _say_no_host() -> None:
    """Once, in a dashboard whose Hermes can't run Pulse while it's on, so a
    silent loop has a line in the log (notifier#513)."""

    if _runtime._said_no_host or not host_problem():
        return
    try:
        if not (
            Path(_runtime.get_hermes_home()) / store.DB_NAME
        ).exists() or not _runtime.open_store(_runtime.get_hermes_home()).get("enabled"):
            return
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse couldn't read whether it's on", exc_info=True)
        return
    _runtime.logger.warning(
        "conduit_push: Pulse is on, but this Hermes can't run it: its dashboard has no session host "
        "that takes a turn into a chat (session.resume and prompt.submit). Update Hermes."
    )
    _runtime._said_no_host = True


def tick(now: float | None = None) -> None:
    """One pass: reconcile what's in flight, read report ratings, then send
    a probe or the report if one is due. With Pulse off, a turn it sent
    before is still followed to its end, so the Pulse chat's hold
    (_held_home_turn) ends with it, and nothing else runs."""
    if _runtime._ctx is None or not _runtime.turns_marked or not _hosts_chats():
        _say_no_host()
        return
    home = _runtime.get_hermes_home()
    if not (Path(home) / store.DB_NAME).exists():
        return  # never turned on: leave no file behind
    pulse_store = _runtime.open_store(home)
    on = bool(pulse_store.get("enabled"))
    if not on and not pulse_store.in_flight():
        return
    now = time.time() if now is None else now
    if _runtime.build_stamp() != _runtime._build:
        # Installed over since this process started: leave the loop to a
        # process running the new code (the lease runs out on its own).

        if not _runtime._said_stale:
            _runtime.logger.warning(
                "conduit_push: Pulse: a newer build of the plugin is installed; this process (%s) "
                "stopped running Pulse until it's restarted",
                _runtime._owner,
            )
            _runtime._said_stale = True
        return
    if not _runtime._process_slot():
        return  # another copy of the plugin in this process runs the loop
    if not pulse_store.claim_leader(
        _runtime._owner, _runtime.LEADER_TTL_S, now, build=_runtime._build
    ):
        return  # another process on this Hermes home runs the loop
    changed = delivery.reconcile(
        pulse_store, home, process_started_at=_runtime._started_at, now=now
    )
    # A report's text carries a day of private chat; keep it only while in flight.
    pulse_store.trim_finished(_runtime.REPORT)
    pulse_store.trim_finished(_runtime.FOLLOWUP)  # likewise the chat a follow-up quotes
    pulse_store.trim_finished(_runtime.BRIEF)
    pulse_store.trim_finished(_runtime.MOMENT)  # and what a held pick rests on
    if not on:
        return
    # The loop's heartbeat: `pulse status` warns when nothing runs the loop.
    pulse_store.set("last_tick_at", now)
    # The ledger records while Pulse is on: Hermes's claims are judged from then.
    claims.start(pulse_store, now)
    _turn_cards(pulse_store, home, changed, now)
    _report_run._collect_ratings(pulse_store, home, now)
    # Even with follow-ups turned off: one already sent still lands.
    followup.settle(pulse_store, now, home)
    brief.settle(pulse_store, now)
    # Suggestions whose turn's message is in get their cards, after the turn's own.
    proposals.settle(pulse_store, home, now)
    # And what the user said they'd do by a time, with nothing on the phone
    # for it: the model never suggested those on its own (2026-12-03).
    if _runtime.looks_first(pulse_store):
        try:
            proposals.from_memory(
                pulse_store, home, now, _report_run.report_zone(pulse_store, home, now)
            )
        except Exception:
            _runtime.logger.exception("Pulse couldn't make suggestions from memory")
    # A look ahead's card held for a brief that didn't take it that day (it
    # failed, or Pulse went quiet) goes to the screen at midnight, so a later
    # brief doesn't say "tomorrow" about today.
    pulse_store.release_held(
        ahead.RUN_PREFIX,
        report.slot_on(now, _report_run.report_zone(pulse_store, home, now), "00:00", 0),
    )
    # Not now until a time that has come: the card comes back as new (one
    # about something still open after its chat is read, in _memory_run).
    followup.return_rested(pulse_store, now)
    learning.drop_empty_turns(pulse_store)
    pulse_store.prune_cards(_runtime.CARDS_KEEP, held_before=now - _runtime.HELD_DAYS * 86400.0)
    pulse_store.prune_candidates(now - candidates.JOURNAL_DAYS * 86400.0)
    pulse_store.prune_signals(now - prefs.KEEP_S)
    # Claims too, with memory off: they're kept a month at most.
    pulse_store.prune_claims(now - claims.KEEP_S)
    pulse_store.prune_spot_entries(now - spots.KEEP_S)
    # Deadlines from the Shortcuts inbox: a day after they're over, or at
    # once when their event was deleted there.
    memory.forget_inbox(pulse_store, home, now)
    # Arrivals and departures at saved places, before anything else starts:
    # one makes due what waits for it, which memory's run checks first.
    places.take_moments(pulse_store, home, _report_run.report_zone(pulse_store, home, now), now)
    # A pick the look ahead held for a place: its card on the screen once its
    # turn is in, or back to waiting; one no moment reached in time goes there too.
    places.settle_picks(pulse_store, home, now)
    places.release_picks(pulse_store, now)
    _runtime._maybe_memory(pulse_store, home, now)
    # One new turn per tick: a probe first, then a follow-up, a held pick, the brief, then the report.
    if (
        not _runtime._maybe_probe(pulse_store, home, now)
        and not _maybe_followup(pulse_store, home, now)
        and not _maybe_moment(pulse_store, home, now)
        and not _maybe_brief(pulse_store, home, now)
    ):
        _report_run._maybe_report(pulse_store, home, now)


# Why a report or brief card is on the Pulse screen. A report gives none: a
# card's Why? is a reason of its own (its items' cards carry theirs, when a
# candidate list gave them), never a stock line.
TURN_WHY = {
    "report": "",
    BRIEF: "Your morning brief: what's still outstanding, and the news you asked Pulse to hold for the morning.",
}


# How long a delivered report or brief whose card didn't land is tried again.
TURN_CARD_RETRY_S = 600


# The attempts whose cards landed, newest last.
TURN_CARDS_DONE = "turn_cards_done"


TURN_CARDS_DONE_KEEP = 50


def _sender(pulse_store: store.PulseStore) -> Callable[[str, str], host.Sent]:
    """Sends a Pulse turn on this profile, on the model Settings > Pulse picked."""
    profile = str(getattr(_runtime._ctx, "profile_name", "") or "")
    model = turn_model(pulse_store)
    return lambda chat_id, body: host.send(chat_id, body, profile=profile, model=model)


def _send(pulse_store: store.PulseStore, *, kind: str, chat_id: str, text: Any) -> dict:
    return delivery.submit(
        pulse_store, _runtime._sender(pulse_store), kind=kind, chat_id=chat_id, text=text
    )


def _quiet(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Whether Pulse keeps to itself now (pulse_quiet): nothing goes on its
    own, only what the user asked for."""
    return bool(quiet.why(pulse_store, _report_run.report_zone(pulse_store, home, now), now))


def _maybe_probe(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends a probe if one was asked for, or is due and Pulse isn't quiet; True when one went."""
    asked = pulse_store.take_probe_request()
    if not asked and (_quiet(pulse_store, home, now) or not _runtime._probe_due(pulse_store, now)):
        return False
    if any(row["kind"] == _runtime.PROBE for row in pulse_store.in_flight()):
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: a delivery check is already in flight; not sending another"
            )
        return False
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: the requested delivery check wasn't sent; run `pulse probe` again "
                "once the home chat is there"
            )
        return False
    _send(
        pulse_store,
        kind=_runtime.PROBE,
        chat_id=chat.chat_id,
        text=lambda tag: _runtime.PROBE_TEXT.format(tag=tag),
    )
    return True


def _maybe_followup(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the next follow-up whose check said to tell the user; True when
    one went."""
    if not pulse_store.get("followups"):
        return False
    zone = _report_run.report_zone(pulse_store, home, now)
    picked = followup.next_send(
        pulse_store, now, home, quiet=_quiet(pulse_store, home, now), zone=zone
    )
    if picked is None:
        return False
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item, row, attempt = picked
    text = followup.text_for(item, row, title=followup.chat_title(home, item), zone=zone)
    delivery.submit(
        pulse_store,
        _runtime._sender(pulse_store),
        kind=_runtime.FOLLOWUP,
        chat_id=chat.chat_id,
        text=text,
        item_id=followup.attempt_item_id(item["id"]),
        attempt=attempt,
    )
    return True


def _maybe_moment(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Brings up a pick the look ahead held for a place the user just got
    to or left (pulse_places.next_pick), in a turn of its own that may look
    things up; True when one went."""
    card = places.next_pick(pulse_store)
    if card is None:
        return False
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False  # it waits for the next time (pulse_places.settle_picks)
    item_id = places.attempt_item_id(card["id"])
    if not places.sending(pulse_store, card, item_id):
        return False
    delivery.submit(
        pulse_store,
        _runtime._sender(pulse_store),
        kind=_runtime.MOMENT,
        chat_id=chat.chat_id,
        text=places.pick_text(card, zone=_report_run.report_zone(pulse_store, home, now)),
        item_id=item_id,
    )
    return True


def _maybe_brief(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the morning brief when it's time (not on a quiet day: the first
    one after carries what's held), with what's still open and what's held
    for it; True when it went."""
    zone = _report_run.report_zone(pulse_store, home, now)
    time_value = pulse_store.get("brief_time")
    slot, _ = report.last_slot(now, zone, time_value or brief.DEFAULT_TIME)
    if quiet.why(pulse_store, zone, now) or quiet.why(pulse_store, zone, slot):
        return False  # quiet now, or at its time: not sent late once it isn't (at midnight, say)
    planned = brief.next_attempt(pulse_store, now, zone, time_value)
    if planned is None:
        return False
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item_id, attempt = planned
    # Claimed in one write before the slow part: each process hosting a
    # profile can reach the brief's time together, and only one sends it.
    # A claim whose attempt never got recorded (its process died) lapses.
    held = pulse_store.get(brief.CLAIM)
    if (
        isinstance(held, list)
        and len(held) == 3
        and held[:2] == [slot, attempt]
        and isinstance(held[2], (int, float))
        and now - held[2] < brief.CLAIM_S
    ):
        return False
    if not pulse_store.swap(brief.CLAIM, held, [slot, attempt, now]):
        return False
    cards = pulse_store.held_cards(brief.MAX_CARDS)
    context = brief.context(home, pulse_store, cards, home_chat_id=chat.chat_id, now=now, zone=zone)
    pulse_store.set(brief.PENDING, {"item_id": item_id, "ids": [card["id"] for card in cards]})
    delivery.submit(
        pulse_store,
        _runtime._sender(pulse_store),
        kind=_runtime.BRIEF,
        chat_id=chat.chat_id,
        text=brief.text_for(context, report.note(pulse_store)),
        item_id=item_id,
        attempt=attempt,
    )
    return True


def _log_problem(problem: str) -> None:

    if problem and problem != _runtime._last_problem:
        _runtime.logger.info("conduit_push: Pulse: %s", problem)
    _runtime._last_problem = problem


def _probe_due(pulse_store: store.PulseStore, now: float) -> bool:
    """Whether a delivery check is due: one interval after the last check,
    and after the last turn of any kind Hermes delivered, which shows as
    much (on Eric's host four checks a day ran beside four delivered
    reports, 2026-12-03)."""
    last = max(
        (
            at
            for at in (pulse_store.last_attempt_at(_runtime.PROBE), pulse_store.last_delivered_at())
            if at is not None
        ),
        default=None,
    )
    try:
        interval = float(pulse_store.get("probe_interval_hours")) * 3600.0
    except (TypeError, ValueError):
        interval = store.DEFAULTS["probe_interval_hours"] * 3600.0
    return last is None or now - last >= max(interval, 600.0)


# Turns in a row that failed, were refused or never admitted, with none delivered after, before
# Pulse says it isn't getting through (``turn_trouble``). One report and its two
# retries make three.
TROUBLE_AFTER = 3


# The most counted: past it the line says "100 or more".
TROUBLE_COUNTED = 100
