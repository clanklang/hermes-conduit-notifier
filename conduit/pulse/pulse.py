"""Pulse, slice 0: the home chat delivery probe (designs/proactivity.md 6.4-6.4.2, 7.6).

Off unless turned on (``hermes conduit-push pulse on``). When on, the
process that hosts Conduit's chats (the dashboard) sends a short hidden
probe turn into the home chat every few hours (or when ``pulse probe``
asks), and records whether Hermes delivered it. That answers the hard gate:
can the home chat take turns with nobody watching, after a quiet day, a
restart and a reboot.

A Pulse turn is recognised by its tag in ``pre_llm_call``. On such a turn
every tool is blocked in ``pre_tool_call`` (the probe needs none; later
slices allow named reads only), and no push or Live Activity goes out for it.

A few times a day it also sends the report (pulse_report): what Hermes would
bring up since the last one, each item its own card on the Pulse screen. A
model call lists the report's candidates first, on a thread of its own, and
code picks what goes in (pulse_candidates); without model access, or when the
list fails twice, that report is skipped and the next scheduled one makes a
new list (a report is never written without its list). Those
model calls, memory's and follow-ups' too, run on the model the Pulse chat
runs on unless the user gave Hermes's "Pulse memory" slot one of its own
(``lent_route``).

While Pulse is on, every tool call in the profile also gets a row in the
outcome ledger (pulse_ledger), the record later slices check claims against,
and quiet chats are read into memory items (pulse_memory), on a thread of
their own so a slow model call never holds up delivery.

Follow-ups (pulse_followup) run on that thread after memory: each promise
Hermes made is checked on, and news worth telling goes to the home chat as a
follow-up turn, the one Pulse turn whose reply pushes like any reply.

A pick the daily look ahead held for a place (pulse_places) comes up in a
turn of its own as the user gets there or leaves, which pushes too.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import types
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from hermes_constants import get_hermes_home

from . import pulse_ahead as ahead
from . import pulse_brief as brief
from . import pulse_candidates as candidates
from . import pulse_claims as claims
from . import pulse_delivery as delivery
from . import pulse_followup as followup
from . import pulse_hermes as hermes
from . import pulse_host as host
from . import pulse_hours as hours  # noqa: F401
from . import pulse_learning as learning
from . import pulse_memory as memory
from . import pulse_picks
from . import pulse_places as places
from . import pulse_prefs as prefs
from . import pulse_proposals as proposals
from . import pulse_quiet as quiet
from . import pulse_report as report
from . import pulse_spots as spots
from . import pulse_store as store
from . import pulse_tools as tools
from .delivery_cards import _brief_look as _brief_look
from .delivery_cards import _mark_turn_card as _mark_turn_card
from .delivery_cards import _turn_cards as _turn_cards
from .push_payload import _push_how as _push_how
from .push_payload import _pushed_picks as _pushed_picks
from .push_payload import _report_lines as _report_lines
from .push_payload import _run_closes as _run_closes
from .push_payload import _run_picks as _run_picks
from .push_payload import _unread_copy as _unread_copy
from .push_payload import push_copy as push_copy
from .push_payload import pushes as pushes
from .turn_hooks import _held_home_turn as _held_home_turn
from .turn_hooks import _in_flight_here as _in_flight_here
from .turn_hooks import _note_started as _note_started
from .turn_hooks import _tool_turn as _tool_turn
from .turn_hooks import _turn_attempt as _turn_attempt
from .turn_hooks import _utc_day as _utc_day
from .turn_hooks import home_chat_busy as home_chat_busy
from .turn_hooks import is_pulse_turn as is_pulse_turn
from .turn_hooks import looks_first as looks_first
from .turn_hooks import looks_today as looks_today
from .turn_hooks import note_started as note_started
from .turn_hooks import post_tool_call as post_tool_call
from .turn_hooks import pre_llm_call as pre_llm_call
from .turn_hooks import pre_tool_call as pre_tool_call
from .turn_hooks import turn_ended as turn_ended
from .turn_hooks import turn_note as turn_note

logger = logging.getLogger(__name__)

PROBE = "probe"
REPORT = "report"
FOLLOWUP = followup.FOLLOWUP
BRIEF = brief.BRIEF
MOMENT = places.MOMENT
# Settings > Pulse's model for Pulse's turns ({"provider", "model"}); unset,
# they run on the Pulse chat's own model.
MODEL = "turn_model"
CARDS_KEEP = 500
# Held cards a brief never took (no home chat for weeks) go too, past CARDS_KEEP.
HELD_DAYS = 30
# A report that didn't get through is tried again after this, up to
# REPORT_TRIES a day, and only this long after its time (a dashboard down at
# 08:00 still sends it at 11:00, but not at midnight).
REPORT_RETRY_S = 1800.0
REPORT_TRIES = 3
REPORT_WINDOW_S = 8 * 3600.0
# The report's candidate list (pulse_candidates): {"id", "state", "started_at",
# ...}. Its model call runs on a thread of its own ("working"); the tick then
# sends its picks ("ready"); a list that failed ("failed") or was left working
# by a process that stopped skips that report ("skipped").
REPORT_RUN = "report_run"
RUN_WORKING, RUN_READY, RUN_FAILED, RUN_SENT, RUN_DROPPED = "working", "ready", "failed", "sent", "dropped"
RUN_SKIPPED = "skipped"  # the list failed twice (or no model access): no report this time
RUN_STALE_S = 2 * memory.CALL_TIMEOUT_S + 60
# Ratings are read back from the home chat this often, for reports this old.
RATINGS_EVERY_S = 300.0
RATINGS_DAYS = 3
# Quiet chats are looked for this often (or when `pulse memory now` asks).
MEMORY_EVERY_S = 300.0
TICK_S = 30.0
# `pulse status` calls the loop stopped after this many missed ticks.
STALE_TICK_S = 10 * TICK_S
# One process runs the loop; its lease outlives a few missed ticks.
LEADER_TTL_S = 4 * TICK_S
# Loaded only in the dashboard: how a Hermes before v0.22.0 tells it apart (_hosts_chats).
DASHBOARD_MODULE = "hermes_cli.web_server"
MAX_TURNS = 256
PROBE_TEXT = "Pulse delivery check {tag}. Nothing to do: reply with one short line."
PROBE_NOTE = ("This turn was started by Pulse, the plugin that lets Hermes speak up on its own, to check that "
              "this chat can take turns while nobody is watching. Reply with one short line saying the check "
              "arrived. Don't use any tools.")
BLOCK_MESSAGE = tools.NO_TOOLS
HELD_MESSAGE = ("Tools are off in this chat while a Pulse turn is in progress here: answer without them, or ask "
                "the user to try again in a moment.")

_ctx: Any = None
# Set once pre_llm_call is registered: without it a Pulse turn isn't
# recognized, so it would run with tools and push like the user's own.
turns_marked = False
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_wake = threading.Event()
_started_at = 0.0
# (session id, turn id) -> tag, for the Pulse turns that ran in this process.
_turns: dict[tuple[str, str], str] = {}
_turns_lock = threading.Lock()
# (session id, turn id) -> the look-ups a Pulse turn made (pulse_tools).
_looks: dict[tuple[str, str], int] = {}
_looks_lock = threading.Lock()
# (session id, turn id) -> when the turn started (pre_llm_call): a turn that
# began before Pulse asked anything of its chat is the user's own.
_started: dict[tuple[str, str], float] = {}
MAX_STARTED = 1024
# The home chats' ids (their compression chains) when a Pulse attempt was
# last seen in flight: while Pulse's store or Hermes's state.db can't be
# read, these chats stay held to Pulse's rules (_held_home_turn).
_known_home: set[str] = set()
# Today's look-ups by label (pulse_tools.DAILY), with the UTC day they count.
LOOK_COUNTS = "look_counts"
# How many times a report asks for its candidate list before it skips the round.
REPORT_LIST_TRIES = 2
# The last problem logged, so a missing home chat isn't logged every tick.
_last_problem = ""
_last_ratings = 0.0
_owner = f"{socket.gethostname()}:{os.getpid()}"
# One Pulse loop per process: Hermes loads a plugin copy per profile scope
# into one process (each as its own module), and every copy shares the
# process's lease owner, so each would run the loop and send its own report
# (Eric, 2026-11-08: three copies of every card from one run). The copy that
# ticks holds this process-wide slot; another takes it once the holder stops
# ticking (stopped, or a newer build installed over it).
_SLOT = "_conduit_push_pulse_slot_registry"
# Each loaded copy by its module name (Hermes names each scope's its own,
# "…conduit_push" and "…conduit_push__home_<digest>"): a profile whose plugin
# folder is a link to the main install still loads a copy of its own.
_me = __name__
_memory_thread: Optional[threading.Thread] = None
_report_thread: Optional[threading.Thread] = None
# Whether Hermes took the plugin's auxiliary task, so memory calls can name it.
_memory_task = False


def build_stamp() -> str:
    """The plugin's code as installed on disk now. Every process hosting
    chats loads it once, so after an install the ones started before it run
    the old code until restarted."""
    try:
        from ...conduit.integration import paths  # ty: ignore[import-not-found]

        return paths.build_stamp()
    except ImportError:
        digest = hashlib.sha256()
        for path in sorted(Path(__file__).parent.glob("*.py")):
            try:
                info = path.stat()
            except OSError:
                continue
            digest.update(f"{path.name}:{info.st_mtime_ns}:{info.st_size};".encode())
        return digest.hexdigest()[:12]


_build = build_stamp()
_said_stale = False
_said_no_host = False


def _owner_gone(owner: Any) -> bool:
    """Whether the process a lease names has exited: one on this host whose
    pid no longer runs. Unknown (another host, Windows, where signal 0 would
    end the process) counts as still there, as does a pid already reused:
    the status then waits out the lease, as it did before."""
    hostname, _, pid = str(owner).rpartition(":")
    if os.name == "nt" or hostname != socket.gethostname() or not (pid.isascii() and pid.isdigit()):
        return False
    if len(pid) > 10 or not 0 < int(pid) <= 2**31 - 1:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def lease_on_older_build(lease: Any) -> bool:
    """Whether the loop's lease is held by a process running an older build
    than the one installed. A process that has exited, as the dashboard a
    plugin update restarted has, holds nothing: the new one takes over at
    its next tick."""
    return (isinstance(lease, dict) and lease.get("build") != build_stamp()
            and not _owner_gone(lease.get("owner")))


def register(ctx: Any) -> None:
    """Starts the Pulse loop for this load. It only acts in a process that
    hosts Conduit's chats, and only while Pulse is on."""
    global _ctx, _thread, _stop, _started_at, _memory_task
    _ctx = ctx
    try:
        ctx.register_auxiliary_task(memory.TASK, display_name=memory.TASK_NAME, description=memory.TASK_DESCRIPTION)
        _memory_task = True
    except Exception:  # noqa: BLE001 — an older Hermes: memory uses the main model
        logger.debug("conduit_push: Pulse: no auxiliary task for memory", exc_info=True)
    if _thread is not None and _thread.is_alive() and not _stop.is_set():
        return  # loaded again without an unload: the running loop serves the new context
    _started_at = time.time()
    # Each loop has its own stop, so one still winding down never resumes.
    _stop = threading.Event()
    _thread = threading.Thread(target=_run, args=(_stop,), name="conduit-pulse", daemon=True)
    _thread.start()


def _process_slot() -> bool:
    """Whether this copy of the plugin runs the loop in this process
    (``_SLOT``): the slot is free, its own, or its holder hasn't ticked for
    LEADER_TTL_S. Taking it marks this copy as ticking now. It's held by
    this copy's loop thread, so a loop started again after an unload waits
    for the old one to finish rather than ticking beside it."""
    slot = sys.modules.setdefault(_SLOT, types.ModuleType(_SLOT))
    lock = slot.__dict__.setdefault("lock", threading.Lock())
    me, now = (_me, threading.get_ident()), time.monotonic()
    with lock:
        holder, at = getattr(slot, "holder", None), getattr(slot, "at", 0.0)
        if holder not in (None, me) and now - at < LEADER_TTL_S:
            return False
        slot.holder, slot.at = me, now
        return True


def _leave_slot() -> None:
    """Lets go of the slot, if this thread of this copy holds it (_run, as
    its loop ends: after its last tick, so none can take it again)."""
    slot = sys.modules.get(_SLOT)
    lock = getattr(slot, "lock", None)
    if slot is None or lock is None:
        return
    with lock:
        if getattr(slot, "holder", None) == (_me, threading.get_ident()):
            slot.holder = None


def stop(timeout: float = 1.0) -> None:
    _stop.set()
    _wake.set()
    thread = _thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)


def wake() -> None:
    """Runs the next tick now instead of after TICK_S (new inbox events)."""
    _wake.set()


def open_store(home: Optional[Path] = None) -> store.PulseStore:
    return store.open_store(home or get_hermes_home())


# Hooks ----------------------------------------------------------------------























# What Conduit titles a Pulse push (its `title_label`), and the English
# `title` an app without that label shows.
PUSH_TITLES = {FOLLOWUP: ("pulse.followup", "Pulse · Follow-up"), BRIEF: ("pulse.brief", "Your morning brief"),
               MOMENT: ("pulse.noticed", "Pulse noticed something")}














# Pulse stores whose last read found no attempt in flight, with their stamp
# then (``_in_flight_here``).
_nothing_in_flight: dict[str, tuple] = {}
_nothing_in_flight_lock = threading.Lock()
















def _mark_turn(session_id: str, turn_id: Any, tag: str) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    with _turns_lock:
        _turns.pop((session_id, turn_id), None)
        _turns[(session_id, turn_id)] = tag
        while len(_turns) > MAX_TURNS:
            _turns.pop(next(iter(_turns)))


# The loop -------------------------------------------------------------------

def _run(stopped: threading.Event) -> None:
    while not stopped.is_set():
        # Cleared before the tick, so a turn ending during it wakes the next.
        _wake.clear()
        try:
            tick()
        except Exception:  # noqa: BLE001 — the loop must outlive a bad tick
            logger.warning("conduit_push: Pulse tick failed", exc_info=True)
        _wake.wait(TICK_S)
    _leave_slot()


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
    manager = getattr(_ctx, "_manager", None)
    if hasattr(manager, "has_tui_message_injector"):
        return bool(manager.has_tui_message_injector) and host.available()
    return _dashboard_here() and host.available()


def _dashboard_here() -> bool:
    return DASHBOARD_MODULE in sys.modules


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
    global _said_no_host
    if _said_no_host or not host_problem():
        return
    try:
        if not (Path(get_hermes_home()) / store.DB_NAME).exists() or not open_store(get_hermes_home()).get("enabled"):
            return
    except Exception:  # noqa: BLE001 — an unreadable store is no reason to fail every tick
        logger.debug("conduit_push: Pulse couldn't read whether it's on", exc_info=True)
        return
    logger.warning("conduit_push: Pulse is on, but this Hermes can't run it: its dashboard has no session host "
                   "that takes a turn into a chat (session.resume and prompt.submit). Update Hermes.")
    _said_no_host = True


def tick(now: Optional[float] = None) -> None:
    """One pass: reconcile what's in flight, read report ratings, then send
    a probe or the report if one is due. With Pulse off, a turn it sent
    before is still followed to its end, so the Pulse chat's hold
    (_held_home_turn) ends with it, and nothing else runs."""
    if _ctx is None or not turns_marked or not _hosts_chats():
        _say_no_host()
        return
    home = get_hermes_home()
    if not (Path(home) / store.DB_NAME).exists():
        return  # never turned on: leave no file behind
    pulse_store = open_store(home)
    on = bool(pulse_store.get("enabled"))
    if not on and not pulse_store.in_flight():
        return
    now = time.time() if now is None else now
    if build_stamp() != _build:
        # Installed over since this process started: leave the loop to a
        # process running the new code (the lease runs out on its own).
        global _said_stale
        if not _said_stale:
            logger.warning("conduit_push: Pulse: a newer build of the plugin is installed; this process (%s) "
                           "stopped running Pulse until it's restarted", _owner)
            _said_stale = True
        return
    if not _process_slot():
        return  # another copy of the plugin in this process runs the loop
    if not pulse_store.claim_leader(_owner, LEADER_TTL_S, now, build=_build):
        return  # another process on this Hermes home runs the loop
    changed = delivery.reconcile(pulse_store, home, process_started_at=_started_at, now=now)
    # A report's text carries a day of private chat; keep it only while in flight.
    pulse_store.trim_finished(REPORT)
    pulse_store.trim_finished(FOLLOWUP)  # likewise the chat a follow-up quotes
    pulse_store.trim_finished(BRIEF)
    pulse_store.trim_finished(MOMENT)  # and what a held pick rests on
    if not on:
        return
    # The loop's heartbeat: `pulse status` warns when nothing runs the loop.
    pulse_store.set("last_tick_at", now)
    # The ledger records while Pulse is on: Hermes's claims are judged from then.
    claims.start(pulse_store, now)
    _turn_cards(pulse_store, home, changed, now)
    _collect_ratings(pulse_store, home, now)
    # Even with follow-ups turned off: one already sent still lands.
    followup.settle(pulse_store, now, home)
    brief.settle(pulse_store, now)
    # Suggestions whose turn's message is in get their cards, after the turn's own.
    proposals.settle(pulse_store, home, now)
    # And what the user said they'd do by a time, with nothing on the phone
    # for it: the model never suggested those on its own (2026-12-03).
    if looks_first(pulse_store):
        try:
            proposals.from_memory(pulse_store, home, now, report_zone(pulse_store, home, now))
        except Exception:  # noqa: BLE001 — a suggestion is never worth a tick
            logger.exception("Pulse couldn't make suggestions from memory")
    # A look ahead's card held for a brief that didn't take it that day (it
    # failed, or Pulse went quiet) goes to the screen at midnight, so a later
    # brief doesn't say "tomorrow" about today.
    pulse_store.release_held(ahead.RUN_PREFIX, report.slot_on(now, report_zone(pulse_store, home, now), "00:00", 0))
    # Not now until a time that has come: the card comes back as new (one
    # about something still open after its chat is read, in _memory_run).
    followup.return_rested(pulse_store, now)
    learning.drop_empty_turns(pulse_store)
    pulse_store.prune_cards(CARDS_KEEP, held_before=now - HELD_DAYS * 86400.0)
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
    places.take_moments(pulse_store, home, report_zone(pulse_store, home, now), now)
    # A pick the look ahead held for a place: its card on the screen once its
    # turn is in, or back to waiting; one no moment reached in time goes there too.
    places.settle_picks(pulse_store, home, now)
    places.release_picks(pulse_store, now)
    _maybe_memory(pulse_store, home, now)
    # One new turn per tick: a probe first, then a follow-up, a held pick, the brief, then the report.
    if not _maybe_probe(pulse_store, home, now) and not _maybe_followup(pulse_store, home, now) \
            and not _maybe_moment(pulse_store, home, now) and not _maybe_brief(pulse_store, home, now):
        _maybe_report(pulse_store, home, now)


# Why a report or brief card is on the Pulse screen. A report gives none: a
# card's Why? is a reason of its own (its items' cards carry theirs, when a
# candidate list gave them), never a stock line.
TURN_WHY = {
    REPORT: "",
    BRIEF: "Your morning brief: what's still outstanding, and the news you asked Pulse to hold for the morning.",
}


# How long a delivered report or brief whose card didn't land is tried again.
TURN_CARD_RETRY_S = 600
# The attempts whose cards landed, newest last.
TURN_CARDS_DONE = "turn_cards_done"
TURN_CARDS_DONE_KEEP = 50








def turn_model(pulse_store: Any) -> Optional[dict[str, str]]:
    """The model Settings > Pulse picked, or None for the chat's own. A stored
    value that isn't one word per field is dropped: it goes into a flag string."""
    model = pulse_store.get(MODEL)
    if not isinstance(model, dict):
        return None
    name, provider = model.get("model"), model.get("provider") or ""
    if not isinstance(name, str) or not isinstance(provider, str) or not host.plain_flag_value(name) \
            or (provider and not host.plain_flag_value(provider)):
        return None
    return {"provider": provider, "model": name}


def chat_route(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The model and provider the Pulse chat's turns run on, as Hermes reads
    them back off the chat when it reopens it (a provider no longer set up is
    healed or dropped there, the same here): {"provider", "model"}, with
    "base_url" and "api_mode" when Hermes has them. None when the chat runs on
    Hermes's main model, or outside the process that hosts the chat, which
    can't tell."""
    server = sys.modules.get("tui_gateway.server")
    read_back = getattr(server, "_stored_session_runtime_overrides", None)
    if not chat_id or not callable(read_back):
        return None
    try:
        row = hermes.chat_model_row(home, chat_id)
        with _own_profile_scope():
            overrides = read_back(row) if row else {}
    except Exception:  # noqa: BLE001 — Pulse's model calls stay on Hermes's main model
        logger.warning("conduit_push: Pulse couldn't read its chat's model; its memory, report lists and "
                       "follow-up checks stay on Hermes's main model", exc_info=True)
        return None
    picked = overrides.get("model_override") if isinstance(overrides, dict) else None
    if not isinstance(picked, dict):
        return None
    model, provider = str(picked.get("model") or "").strip(), str(picked.get("provider") or "").strip()
    if not model or not provider:
        return None  # a dropped provider: the chat is on Hermes's main one, as "auto" is
    route = {"provider": provider, "model": model, "base_url": str(picked.get("base_url") or "").strip(),
             "api_mode": str(picked.get("api_mode") or "").strip()}
    return {key: value for key, value in route.items() if value}


def lent_route(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The route Pulse's calls outside its chat borrow: the Pulse chat's
    (``chat_route``), unless Hermes's "Pulse memory" slot names a model of its
    own, which then runs them without one."""
    return None if memory_slot() else chat_route(home, chat_id)


def chat_model(home: Path, chat_id: str) -> Optional[dict[str, str]]:
    """The model the Pulse chat is set to, as stored: {"provider", "model"}.
    None when it runs on Hermes's main model, or state.db can't say."""
    try:
        row = hermes.chat_model_row(home, chat_id)
    except hermes.HermesUnreadable:
        return None
    if not row:
        return None
    try:
        config = json.loads(row.get("model_config") or "{}")
    except (TypeError, ValueError):
        config = {}
    config = config if isinstance(config, dict) else {}
    runtime = config.get("gateway_runtime") if isinstance(config.get("gateway_runtime"), dict) else {}
    billed = str(row.get("billing_provider") or "").strip()
    model = str(row.get("model") or config.get("model") or "").strip()
    # Where Hermes reads the provider from, in its order; "auto" and "custom" there name none.
    provider = str(runtime.get("provider") or config.get("provider")
                   or (billed if billed.lower() not in ("auto", "custom") else "")).strip()
    return {"provider": provider, "model": model} if model else None


def memory_slot() -> Optional[dict[str, str]]:
    """The model the user gave Hermes's "Pulse memory" slot: {"provider",
    "model"}. None while it's on "auto", which is the Pulse chat's model, or
    the config can't be read."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except Exception:  # noqa: BLE001 — can't tell: "auto", as it starts out
        return None
    auxiliary = config.get("auxiliary") if isinstance(config, dict) else None
    slot = auxiliary.get(memory.TASK) if isinstance(auxiliary, dict) else None
    if not isinstance(slot, dict):
        return None
    provider, model = slot.get("provider") or "", slot.get("model") or ""
    if not isinstance(provider, str) or not isinstance(model, str):
        return None  # hand-edited into something Hermes can't route either
    provider, model = provider.strip(), model.strip()
    if not provider or provider.lower() == "auto":
        return None
    return {"provider": provider, "model": model}


def _sender(pulse_store: store.PulseStore) -> Callable[[str, str], host.Sent]:
    """Sends a Pulse turn on this profile, on the model Settings > Pulse picked."""
    profile = str(getattr(_ctx, "profile_name", "") or "")
    model = turn_model(pulse_store)
    return lambda chat_id, body: host.send(chat_id, body, profile=profile, model=model)


def _send(pulse_store: store.PulseStore, *, kind: str, chat_id: str, text: Any) -> dict:
    return delivery.submit(pulse_store, _sender(pulse_store), kind=kind,
                           chat_id=chat_id, text=text)


def _quiet(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Whether Pulse keeps to itself now (pulse_quiet): nothing goes on its
    own, only what the user asked for."""
    return bool(quiet.why(pulse_store, report_zone(pulse_store, home, now), now))


def _maybe_probe(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends a probe if one was asked for, or is due and Pulse isn't quiet; True when one went."""
    asked = pulse_store.take_probe_request()
    if not asked and (_quiet(pulse_store, home, now) or not _probe_due(pulse_store, now)):
        return False
    if any(row["kind"] == PROBE for row in pulse_store.in_flight()):
        if asked:
            logger.info("conduit_push: Pulse: a delivery check is already in flight; not sending another")
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: the requested delivery check wasn't sent; run `pulse probe` again "
                        "once the home chat is there")
        return False
    _send(pulse_store, kind=PROBE, chat_id=chat.chat_id, text=lambda tag: PROBE_TEXT.format(tag=tag))
    return True


def _maybe_report(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the report if asked for or due; True when it went. With model
    access its candidate list comes first, on a thread of its own, and a
    later tick sends what the list picked (``_send_report``)."""
    asked = pulse_store.take_request("report_requested")
    stored = pulse_store.get(REPORT_RUN)
    run = stored if isinstance(stored, dict) and isinstance(stored.get("id"), str) and stored["id"] else {}
    started = run.get("started_at")
    started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else 0.0
    if run.get("state") == RUN_WORKING and now - started < RUN_STALE_S:
        if asked:
            logger.info("conduit_push: Pulse: a report is already on its way; not sending another")
        return False
    pending = run.get("state") in (RUN_WORKING, RUN_READY, RUN_FAILED)
    if pending and now - started > REPORT_WINDOW_S:
        # Too late to send, like a report long past its time.
        dropped = {**run, "state": RUN_DROPPED}
        if pulse_store.swap(REPORT_RUN, stored, dropped):
            stored = dropped  # so a run asked for now starts from it
        pending = False
    if pending and not asked and not run.get("asked") and _quiet(pulse_store, home, now):
        # Pulse went quiet while a scheduled report was on its way: it doesn't
        # go. One asked for by hand still does.
        dropped = {**run, "state": RUN_DROPPED}
        if pulse_store.swap(REPORT_RUN, stored, dropped):
            stored = dropped
        pending = False
    if not pending and not asked and (_quiet(pulse_store, home, now) or not _report_due(pulse_store, home, now)):
        return False  # a quiet day: the next scheduled one covers it
    if any(row["kind"] == REPORT for row in pulse_store.in_flight()):
        if asked:
            logger.info("conduit_push: Pulse: a report is already in flight; not sending another")
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: the requested report wasn't sent; run `pulse report` again "
                        "once the home chat is there")
        return False
    if pending:
        return _send_report(pulse_store, home, run, chat.chat_id, now)
    if getattr(_ctx, "llm", None) is not None:
        return _start_report_run(pulse_store, home, chat.chat_id, now, stored, asked=asked)
    # A report is made from its candidate list only, which needs model access.
    skipped = {"id": secrets.token_hex(8), "state": RUN_SKIPPED, "started_at": now, "error": "no model access"}
    if pulse_store.swap(REPORT_RUN, stored, skipped):
        pulse_picks.count(pulse_store, now, ["report_skipped:no_model"])
        logger.warning("conduit_push: Pulse: no report this time; this Hermes gives plugins no model access")
    return False


def _start_report_run(pulse_store: store.PulseStore, home: Path, chat_id: str, now: float, stored: Any, *,
                      asked: bool = False) -> bool:
    """Starts the report's candidate list on a thread of its own, so a slow
    model call never holds up the loop; True when it started. A run the user
    asked for says so: it goes even if Pulse goes quiet meanwhile."""
    global _report_thread
    run = {"id": secrets.token_hex(8), "state": RUN_WORKING, "started_at": now, "owner": _owner}
    if asked:
        run["asked"] = True
    if not pulse_store.swap(REPORT_RUN, stored, run):
        return False  # another process started one
    _report_thread = threading.Thread(target=_report_run, args=(home, chat_id, run), name="conduit-pulse-report",
                                      daemon=True)
    _report_thread.start()
    return True


def _report_run(home: Path, chat_id: str, run: dict) -> None:
    """Makes the report's candidate list and journals it (pulse_candidates);
    the tick then sends the report. A list that fails is asked for once
    more; failing again, this report is skipped (``_send_report``)."""
    pulse_store = None
    try:
        pulse_store = open_store(home)
        now = float(run["started_at"])
        zone = report_zone(pulse_store, home, now)
        # Ratings reach the list through learning (pulse_prefs, in decide), not as text.
        gathered = report.gather(home, pulse_store, home_chat_id=chat_id, now=now, room=candidates.CONTEXT_BUDGET,
                                 extra=candidates.recent_section(pulse_store, zone, now), keyed=True, ratings=False,
                                 next_steps=True)
        route = lent_route(home, chat_id)
        lessons = candidates.lessons_block(seen=learning.report_lessons(pulse_store, learning.SEEN),
                                           sooner=learning.report_lessons(pulse_store, learning.SOONER_LESSON))
        drawn = pulse_picks.drawn_types(home)
        room, found = candidates.REPLY_TOKENS, candidates.MAX_FOUND
        for tries in range(REPORT_LIST_TRIES):
            # The report is made from this list only (no free text to read back):
            # a list that fails is asked for once more.
            try:
                rows, tokens = candidates.ask(functools.partial(
                    _memory_llm, purpose="pulse report", max_tokens=room, route=route, cut_off=candidates.CutOff),
                    gathered, nudge=learning.nudge(pulse_store), note=report.note(pulse_store), lessons=lessons,
                    drawn=drawn, found=found)
                break
            except Exception as error:  # noqa: BLE001 - the last try's error marks the run failed below
                if tries + 1 == REPORT_LIST_TRIES:
                    raise
                if isinstance(error, candidates.CutOff):
                    # Asked the same, it overruns the same (notifier issue 947): less, with more room.
                    room, found = candidates.RETRY_REPLY_TOKENS, candidates.RETRY_FOUND
                elif not isinstance(error, candidates.BadReply):
                    # The call itself failed (a provider that refused 8,000 took 6,000); a
                    # reply short of its limit keeps its room.
                    room, found = candidates.FALLBACK_REPLY_TOKENS, candidates.RETRY_FOUND
                logger.info("conduit_push: Pulse: the report's candidate list failed; asking once more",
                            exc_info=True)
        candidates.decide(pulse_store, rows, now=now, zone=zone)
        ready = {**run, "state": RUN_READY, "since": gathered.since, "tokens": tokens}
        if not pulse_store.finish_run(REPORT_RUN, run, rows, ready, now=now):
            logger.info("conduit_push: Pulse: the report's candidate list took too long; that report is skipped")
    except BaseException as error:  # noqa: BLE001 — asked once more, then the report is skipped
        logger.warning("conduit_push: Pulse couldn't list the report's candidates; the report is skipped this time",
                       exc_info=True)
        try:
            if pulse_store is not None:
                pulse_store.swap(REPORT_RUN, run, {**run, "state": RUN_FAILED, "error": type(error).__name__})
        except Exception:  # noqa: BLE001 — left working, it is skipped once stale
            logger.debug("conduit_push: Pulse couldn't mark the report's candidate list failed", exc_info=True)
        if not isinstance(error, Exception):
            raise  # an interpreter exit or the like: marked, and on its way
    finally:
        _wake.set()  # the next tick sends it now, not a whole TICK_S later


def _send_report(pulse_store: store.PulseStore, home: Path, run: dict, chat_id: str, now: float) -> bool:
    """Sends the report a candidate list was started for, its picks, once
    the list is ready. A list that failed twice, or that a process that
    stopped left working, skips this report (nothing goes, and the run says
    why, for `pulse candidates`): a report is never written without its
    list. Marked sent first, so it goes once."""
    if run["state"] != RUN_READY:
        skipped = {**run, "state": RUN_SKIPPED, "error": run.get("error") or "left working"}
        if pulse_store.swap(REPORT_RUN, run, skipped):
            pulse_picks.count(pulse_store, now, ["report_skipped"])
            logger.warning("conduit_push: Pulse: no report this time; its candidate list failed (%s)",
                           skipped["error"])
        return False
    sent = {**run, "state": RUN_SENT}
    if not pulse_store.swap(REPORT_RUN, run, sent):
        return False  # another process got to it
    try:
        picked = candidates.picks(pulse_store.run_candidates(run["id"]))
        since = str(run.get("since") or "")
        # The attempt's item id is the run's, so its turn finds its picks (_run_picks).
        attempt = delivery.submit(pulse_store, _sender(pulse_store), kind=REPORT, chat_id=chat_id,
                                  text=lambda tag: candidates.report_text(tag, picked, since),
                                  item_id=run["id"])
    except BaseException:
        # Nothing recorded (the store refused the attempt): back as it was, so
        # a later tick sends it. Should this write fail too, the run stays sent
        # and the next scheduled report makes a new list.
        pulse_store.swap(REPORT_RUN, sent, run)
        raise
    if attempt.get("state") in (store.REFUSED, store.NOT_ADMITTED):
        # Hermes didn't take it: `pulse candidates` says so, and the report is
        # tried again as any report is (_report_due), from a new list.
        pulse_store.swap(REPORT_RUN, sent, {**sent, "refused": attempt.get("detail") or attempt["state"]})
    return True


def _maybe_followup(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the next follow-up whose check said to tell the user; True when
    one went."""
    if not pulse_store.get("followups"):
        return False
    zone = report_zone(pulse_store, home, now)
    picked = followup.next_send(pulse_store, now, home, quiet=_quiet(pulse_store, home, now), zone=zone)
    if picked is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item, row, attempt = picked
    text = followup.text_for(item, row, title=followup.chat_title(home, item), zone=zone)
    delivery.submit(pulse_store, _sender(pulse_store), kind=FOLLOWUP,
                    chat_id=chat.chat_id, text=text, item_id=followup.attempt_item_id(item["id"]), attempt=attempt)
    return True


def _maybe_moment(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Brings up a pick the look ahead held for a place the user just got
    to or left (pulse_places.next_pick), in a turn of its own that may look
    things up; True when one went."""
    card = places.next_pick(pulse_store)
    if card is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False  # it waits for the next time (pulse_places.settle_picks)
    item_id = places.attempt_item_id(card["id"])
    if not places.sending(pulse_store, card, item_id):
        return False
    delivery.submit(pulse_store, _sender(pulse_store), kind=MOMENT, chat_id=chat.chat_id,
                    text=places.pick_text(card, zone=report_zone(pulse_store, home, now)), item_id=item_id)
    return True


def _maybe_brief(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the morning brief when it's time (not on a quiet day: the first
    one after carries what's held), with what's still open and what's held
    for it; True when it went."""
    zone = report_zone(pulse_store, home, now)
    time_value = pulse_store.get("brief_time")
    slot, _ = report.last_slot(now, zone, time_value or brief.DEFAULT_TIME)
    if quiet.why(pulse_store, zone, now) or quiet.why(pulse_store, zone, slot):
        return False  # quiet now, or at its time: not sent late once it isn't (at midnight, say)
    planned = brief.next_attempt(pulse_store, now, zone, time_value)
    if planned is None:
        return False
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        return False
    item_id, attempt = planned
    # Claimed in one write before the slow part: each process hosting a
    # profile can reach the brief's time together, and only one sends it.
    # A claim whose attempt never got recorded (its process died) lapses.
    held = pulse_store.get(brief.CLAIM)
    if (isinstance(held, list) and len(held) == 3 and held[:2] == [slot, attempt]
            and isinstance(held[2], (int, float)) and now - held[2] < brief.CLAIM_S):
        return False
    if not pulse_store.swap(brief.CLAIM, held, [slot, attempt, now]):
        return False
    cards = pulse_store.held_cards(brief.MAX_CARDS)
    context = brief.context(home, pulse_store, cards, home_chat_id=chat.chat_id, now=now, zone=zone)
    pulse_store.set(brief.PENDING, {"item_id": item_id, "ids": [card["id"] for card in cards]})
    delivery.submit(pulse_store, _sender(pulse_store), kind=BRIEF,
                    chat_id=chat.chat_id, text=brief.text_for(context, report.note(pulse_store)), item_id=item_id,
                    attempt=attempt)
    return True


def _maybe_memory(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Starts a memory run on its own thread when one is due and none is
    running. Memory starts from the first time it runs: older chats wait
    for a backfill."""
    global _memory_thread
    if _memory_thread is not None and _memory_thread.is_alive():
        return
    asked = pulse_store.take_request("memory_requested")
    if not pulse_store.get("memory"):
        return  # an ask made while memory was off doesn't fire when it's turned on
    last = pulse_store.get("memory_run_at")
    if not asked and isinstance(last, (int, float)) and now - last < MEMORY_EVERY_S:
        return
    since = pulse_store.get("memory_since")
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        pulse_store.swap("memory_since", since, now)  # unless `pulse memory backfill start` just set it
    chat, problem = home_chat(pulse_store, home)
    _log_problem(problem)
    if chat is None:
        if asked:
            logger.info("conduit_push: Pulse: memory didn't read chats; it needs the home chat first, so its own "
                        "reports aren't read as chats")
        return
    pulse_store.set("memory_run_at", now)
    _memory_thread = threading.Thread(target=_memory_run, args=(home, chat.chat_id, now, _stop), name="conduit-pulse-memory",
                                      daemon=True)
    _memory_thread.start()


def memory_sources(pulse_store: store.PulseStore, home: Path, home_chat_id: str, profiles: Optional[str] = None,
                   left_out: Optional[Sequence[str]] = None) -> list[tuple[str, Path, str]]:
    """What memory reads: (profile, home, home chat to leave out), this
    profile first, then the others the report reads (report.read_homes:
    every profile but the ones left out, or none; ``profiles`` and
    ``left_out`` stand in for the settings)."""
    return [("", Path(home), home_chat_id)] + [(name, path, report.their_home_chat(path)) for name, path
                                               in report.read_homes(pulse_store, home, profiles, left_out)]


def _memory_run(home: Path, home_chat_id: str, now: float, stopped: threading.Event) -> None:
    try:
        now = max(now, time.time())  # the thread may start a little after the tick
        pulse_store = open_store(home)
        zone = report_zone(pulse_store, home)
        day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        used, cap = _spent_today(pulse_store, "memory", day)
        follow_used, follow_cap = _spent_today(pulse_store, "followup", day)
        follows = bool(pulse_store.get("followups")) and follow_used < follow_cap
        # Do it is the user's own ask: its chat is read whatever follow-ups'
        # switch or budget (at most a few reads per tap, MAX_CHECKS a run).
        acts = bool(pulse_store.due_acts(now))
        # Cards held for the morning brief are read again before it, on the
        # follow-up budget, whatever follow-ups' switch: they hold report
        # cards too, and a stale card shouldn't reach the brief either way.
        holds = follow_used < follow_cap and (bool(pulse_store.held_cards(1))
                                              or bool(followup.waiting_for_moment(pulse_store)))
        # Likewise a card swiped away until now, about something still open
        # or found in a chat, or a whole report's: with the budget spent it comes back unread
        # rather than late.
        rests = any(followup.rest_read(card) for card in pulse_store.rested_cards(now))
        # A report item found in a chat is read again while it's new, last
        # and on what the follow-ups leave, so it never crowds out a reminder.
        founds = follow_used < follow_cap and bool(followup.found_due(pulse_store, now))
        # The look ahead (pulse_ahead): once a day before the morning brief,
        # on the follow-up budget, whatever follow-ups' switch; with the
        # budget spent, the dates due still come up, in code's words.
        looks = ahead.due(pulse_store, zone, now, asked=pulse_store.take_request(ahead.REQUESTED))
        # What waits for a place the user just got to (pulse_places): first,
        # and whatever the budget, as Do it is: they asked for it there.
        moments = followup.moment_due(pulse_store, now) if pulse_store.get("followups") else []
        if used >= cap and not follows and not acts and not holds and not rests and not founds and not looks \
                and not moments:
            return  # `pulse status` says so
        # Read once, with the sources: a backfill this run finishes counts
        # for the profiles the run read, whatever the setting says by then.
        profiles, left_out = pulse_store.get("report_profiles"), pulse_store.excluded_profiles()
        sources = memory_sources(pulse_store, home, home_chat_id, profiles, left_out)
        route = lent_route(home, home_chat_id)

        def ask(instructions: str, text: str, purpose: str = "pulse memory",
                schema: Optional[dict] = None) -> tuple[Any, int]:
            return _memory_llm(instructions, text, purpose=purpose, route=route, schema=schema)

        done: dict[str, int] = {}
        checked: dict[str, int] = {}
        acted: dict[str, int] = {}
        found: dict[str, int] = {}
        looked: dict[str, int] = {}
        placed: dict[str, int] = {}
        try:
            if moments:
                try:
                    followup.run(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                 now=max(now, time.time()),
                                 still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                 budget=float("inf"), done=placed, only=moments)
                except Exception:  # noqa: BLE001 — each waits for the next time the user gets there
                    logger.warning("conduit_push: Pulse checks for a place failed", exc_info=True)
                finally:
                    follow_used += placed.get("tokens", 0)
                    _count_checks(pulse_store, placed)
                wake()  # what they decided to tell goes now, not at the next tick
            try:
                if used < cap:
                    memory.run(pulse_store, sources, ask, zone=zone, now=now,
                               reads="all" if profiles == "all" else "this", left_out=left_out,
                               still_leader=lambda: not stopped.is_set() and _leads(pulse_store), budget=cap - used,
                               done=done)
            except Exception:  # noqa: BLE001 — follow-ups on what memory already has still run
                logger.warning("conduit_push: Pulse memory run failed", exc_info=True)
            if used < cap and memory.inbox_on(pulse_store):
                # The Shortcuts inbox's deadlines, after the chats, on what
                # they leave of memory's budget.
                try:
                    memory.read_inbox(pulse_store, home, ask, zone=zone, now=max(now, time.time()),
                                      still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                      budget=cap - used, done=done)
                except Exception:  # noqa: BLE001 — the chats' items are kept already
                    logger.warning("conduit_push: Pulse memory couldn't read the inbox", exc_info=True)
            if acts:
                try:
                    followup.check_acts(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                        now=max(now, time.time()),
                                        still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                        budget=float("inf"), done=acted)
                finally:
                    _count_checks(pulse_store, acted)  # in the totals, not the follow-up day's budget
            if looks:
                # Before the held checks: its cards count as just read, and
                # the checks after it spend what it leaves of the budget.
                try:
                    ahead.run(pulse_store, home, functools.partial(ask, purpose="pulse look ahead"), zone=zone,
                              now=max(now, time.time()),
                              still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                              budget=follow_cap - follow_used, done=looked)
                except Exception:  # noqa: BLE001 — the brief goes without it
                    logger.warning("conduit_push: Pulse look ahead failed", exc_info=True)
                finally:
                    follow_used += looked.get("tokens", 0)
                    _count_checks(pulse_store, looked)  # in the totals, as the held checks are
            if holds or rests:
                try:
                    if holds:
                        followup.check_held(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                            now=max(now, time.time()),
                                            still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                            budget=follow_cap - follow_used, done=checked)
                    if rests:
                        followup.check_rested(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                              now=max(now, time.time()),
                                              still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                              budget=follow_cap - follow_used, done=checked)
                except Exception:  # noqa: BLE001 — the brief tells them as they were; a rested card waits
                    logger.warning("conduit_push: Pulse held or rested card checks failed", exc_info=True)
                finally:
                    if not follows:
                        _count_checks(pulse_store, checked)  # else the follow-up run counts them with its own
            if follows:
                # After memory, so a promise it just read is scheduled now.
                now = max(now, time.time())
                # Memory expires week-old items as it reads; on a day it
                # doesn't, they still mustn't be reminded of.
                pulse_store.expire_items(due_before=now - memory.EXPIRE_S, now=now)
                followup.schedule(pulse_store, now)
                followup.check_all_now(pulse_store, now)
                followup.check_watches_now(pulse_store, now)
                try:
                    followup.run(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone, now=now,
                                 still_leader=lambda: (not stopped.is_set() and _leads(pulse_store)
                                                       and bool(pulse_store.get("followups"))),
                                 budget=follow_cap - follow_used, done=checked)
                finally:
                    _count_checks(pulse_store, checked)
            if founds:
                try:
                    followup.check_found(pulse_store, home, functools.partial(ask, purpose="pulse follow-up"), zone=zone,
                                         now=max(now, time.time()),
                                         still_leader=lambda: not stopped.is_set() and _leads(pulse_store),
                                         budget=follow_cap - follow_used - checked.get("tokens", 0), done=found)
                except Exception:  # noqa: BLE001 — they stay on the screen as they are
                    logger.warning("conduit_push: Pulse found card checks failed", exc_info=True)
                finally:
                    _count_checks(pulse_store, found)  # counted apart: MAX_CHECKS is the follow-ups' own
                    checked["tokens"] = checked.get("tokens", 0) + found.get("tokens", 0)
        finally:
            # A run stopped by an unreadable state.db still spent its tokens.
            if done.get("tokens"):
                pulse_store.set("memory_today", {"day": day, "tokens": used + done["tokens"]})
            if checked.get("tokens") or looked.get("tokens") or placed.get("tokens"):
                # follow_used holds the look ahead's and the place checks' by now.
                pulse_store.set("followup_today", {"day": day, "tokens": follow_used + checked.get("tokens", 0)})
            if done.get("chunks") or done.get("failed") or done.get("tokens"):
                usage = pulse_store.get("memory_usage")
                usage = usage if isinstance(usage, dict) else {}
                pulse_store.set("memory_usage", {key: int(usage.get(key, 0) or 0) + done.get(key, 0)
                                                for key in ("chunks", "tokens", "failed", "skipped")})
    except Exception:  # noqa: BLE001 — the next run tries again
        logger.warning("conduit_push: Pulse memory run failed", exc_info=True)


def _count_checks(pulse_store: store.PulseStore, checked: dict[str, int]) -> None:
    if checked.get("checks") or checked.get("failed"):
        usage = pulse_store.get("followup_usage")
        usage = usage if isinstance(usage, dict) else {}
        pulse_store.set("followup_usage", {key: int(usage.get(key, 0) or 0) + checked.get(key, 0)
                                          for key in ("checks", "tokens", "failed")})


def _spent_today(pulse_store: store.PulseStore, name: str, day: str) -> tuple[int, int]:
    """Tokens ``name`` ("memory" or "followup") used on ``day``, and its daily cap."""
    today = pulse_store.get(f"{name}_today")
    try:
        used = int(today.get("tokens", 0) or 0) if isinstance(today, dict) and today.get("day") == day else 0
    except (TypeError, ValueError):
        used = 0
    cap = pulse_store.get(f"{name}_daily_tokens")
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 1:
        cap = (learning.nudging(pulse_store)["followup_tokens"] if name == "followup"
               else store.DEFAULTS[f"{name}_daily_tokens"])
    return used, int(cap)


def _leads(pulse_store: store.PulseStore) -> bool:
    """Whether this process still runs the loop (a memory run stops when not)."""
    lease = pulse_store.get(store.LEADER)
    return (isinstance(lease, dict) and lease.get("owner") == _owner
            and isinstance(lease.get("until"), (int, float)) and lease["until"] > time.time() and pulse_store.get("enabled")
            and bool(pulse_store.get("memory")))


def _memory_llm(instructions: str, text: str, purpose: str = "pulse memory",
                max_tokens: int = memory.MAX_TOKENS, route: Optional[dict[str, str]] = None,
                schema: Optional[dict] = None, cut_off: Optional[type[Exception]] = None) -> tuple[Any, int]:
    """One Pulse model call, on Hermes's "Pulse memory" slot. ``route`` is
    the Pulse chat's model (``lent_route``), which that slot left on "auto"
    then means, as Settings > Pulse's "Default" (and the model it names) says.
    ``schema``: the reply's JSON schema, sent as its shape (structured_args).
    A reply that isn't JSON is logged with its size (``_log_unread``), and
    ``cut_off``, when given, is raised for one that ran out of room."""
    llm = getattr(_ctx, "llm", None)
    if llm is None:
        raise RuntimeError("this Hermes gives plugins no model access")
    try:
        with _own_profile_scope(), _on_route(route):
            result = llm.complete_structured(
                instructions=instructions, input=[{"type": "text", "text": text}], **structured_args(schema),
                task=memory.TASK if _memory_task else None, purpose=purpose, timeout=memory.CALL_TIMEOUT_S,
                max_tokens=max_tokens)
    except Exception as error:
        # Callers record only the class; the provider's own words tell why (issue 1001).
        logger.warning("conduit_push: Pulse: the %s call failed: %s", purpose, error_text(error))
        raise
    usage = getattr(result, "usage", None)
    parsed = getattr(result, "parsed", None)
    if parsed is None and _log_unread(result, purpose, max_tokens) and cut_off is not None:
        raise cut_off(f"the reply ran out of room ({max_tokens} tokens)")
    return parsed, int(getattr(usage, "total_tokens", 0) or 0)


# A reply this close to its limit ran out of room: providers count to it exactly.
CUT_OFF_SHARE = 0.98


def _log_unread(result: Any, purpose: str, max_tokens: int) -> bool:
    """Logs a Pulse call whose reply wasn't the JSON asked for, with what
    tells why from the log alone: the model, the reply's tokens against its
    limit and its length (Hermes gives plugins no finish reason). True when
    it ran out of room (notifier issue 947)."""
    reported = getattr(getattr(result, "usage", None), "output_tokens", None)
    output = int(reported or 0)
    cut = max_tokens > 0 and output >= max_tokens * CUT_OFF_SHARE
    text = getattr(result, "text", None)
    logger.warning("conduit_push: Pulse: the %s reply wasn't the JSON asked for%s (model %s, %s of %d reply tokens, "
                   "%s characters)", purpose, ", cut off at its limit" if cut else "",
                   getattr(result, "model", None) or "unknown", "unknown" if reported is None else output, max_tokens,
                   len(text) if isinstance(text, str) else "unknown")
    return cut


def structured_args(schema: Optional[dict]) -> dict[str, Any]:
    """``complete_structured``'s reply format: the reply's JSON schema, or a
    bare object when a call names none. Never ``json_mode``: Hermes sends that
    as ``json_object``, which the Claude subscription provider refuses before
    calling Claude (only a schema goes), so every read failed on a Claude route
    (notifier issue 848). Hermes sends a schema with ``strict`` off and checks
    the reply against it; Pulse's and the watch's are loose for that, and
    closed (``closed_schema``) for Claude."""
    return {"json_schema": closed_schema(schema if schema is not None else {"type": "object"})}


def closed_schema(schema: Any) -> Any:
    """``schema`` with ``additionalProperties: false`` on every object that
    names its properties, nested ones too. Claude's structured output refuses
    an object schema without it (output_config.format: "'additionalProperties'
    must be explicitly set to false"), and Hermes passes the schema to Claude
    unchanged, so every Pulse call failed on a Claude route (notifier issue
    1001). A bare ``{"type": "object"}`` stays open, as Claude takes it, and
    an object that already says stays as it says. The reply only needs the
    keys it names: the code reads nothing else."""
    if isinstance(schema, list):
        return [closed_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    properties = schema.get("properties")
    out = {key: closed_schema(value) for key, value in schema.items() if key != "properties"}
    if isinstance(properties, dict):  # a map of names, not a schema: only its values close
        out["properties"] = {name: closed_schema(value) for name, value in properties.items()}
        out.setdefault("additionalProperties", False)
    elif "properties" in schema:
        out["properties"] = properties
    return out


# How much of a failed call's error the log keeps: a provider's 400 names the
# cause in its text, which the exception's class alone doesn't (issue 1001).
ERROR_TEXT_LIMIT = 500


def error_text(error: BaseException) -> str:
    """A failed model call's class and what it said, clipped, for the log."""
    said = " ".join(str(error).split())
    if len(said) > ERROR_TEXT_LIMIT:
        said = said[:ERROR_TEXT_LIMIT - 1] + "…"
    return f"{type(error).__name__}: {said}" if said else type(error).__name__


def _on_route(route: Optional[dict[str, str]]) -> Any:
    """Makes ``route`` the main model for one call, so a slot on "auto"
    resolves to it, the way a chat's own side calls resolve to its model
    (Hermes's llm.oneshot lends a chat's model the same way). No route, or a
    Hermes without the binding, leaves Hermes's main model."""
    if not route:
        return nullcontext()
    try:
        from agent.auxiliary_client import scoped_runtime_main
    except ImportError:
        return nullcontext()
    return scoped_runtime_main(route)


def _own_profile_scope() -> Any:
    """This profile's secret scope for a model call off any request.

    Once the dashboard has served another profile (Conduit's ``?profile=``)
    it hosts several, and a key read with no scope raises
    UnscopedSecretError instead of reading this profile's .env.
    """
    try:
        from hermes_cli.web_server_profiles import _config_profile_scope
    except ImportError as exc:
        # Only a Hermes without profile hosting has nothing to scope.
        if exc.name not in ("hermes_cli", "hermes_cli.web_server_profiles"):
            raise
        return nullcontext()
    return _config_profile_scope(None)


# One Hermes home per process, like _ctx, so the cache needs no key.
_zone_cache: tuple[float, Any] = (0.0, None)
ZONE_TTL_S = 3600.0


def report_zone(pulse_store: store.PulseStore, home: Path, now: Optional[float] = None) -> Any:
    """The report's time zone: the one set with `pulse report`, else the
    phone's (read at most hourly), else the host's."""
    global _zone_cache
    if pulse_store.get("time_zone"):
        return report.zone_for(pulse_store.get("time_zone"))
    now = time.time() if now is None else now
    if _zone_cache[1] is None or now - _zone_cache[0] >= ZONE_TTL_S:
        _zone_cache = (now, report.zone_for(report.phone_zone(home)))
    return _zone_cache[1]


def _report_due(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    if not pulse_store.get("daily_report"):
        return False
    zone = report_zone(pulse_store, home, now)
    at, previous = report.last_slot(now, zone, pulse_store.get("report_time"))
    if now - at > REPORT_WINDOW_S:
        return False
    if quiet.why(pulse_store, zone, at):
        return False  # its time fell while Pulse was quiet: skipped, not sent late once it isn't
    # Any report delivered or on its way in the second half of the gap before
    # this time, an early `pulse report` too, stands in for the scheduled one.
    if any(row["state"] not in (store.REFUSED, store.NOT_ADMITTED, store.FAILED)
           for row in pulse_store.attempts_since(REPORT, at - (at - previous) / 2)):
        return False
    # A report skipped in that time (its list failed, or no model access)
    # stands in for it too: the next one is the next scheduled one.
    run = pulse_store.get(REPORT_RUN)
    started = run.get("started_at") if isinstance(run, dict) else None
    if (isinstance(run, dict) and run.get("state") == RUN_SKIPPED and isinstance(started, (int, float))
            and not isinstance(started, bool) and started >= at - (at - previous) / 2):
        return False
    tries = pulse_store.attempts_since(REPORT, at)
    return len(tries) < REPORT_TRIES and (not tries or now - tries[-1]["updated_at"] >= REPORT_RETRY_S)


def _collect_ratings(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Reads the user's ratings of recent reports back from the home chat."""
    global _last_ratings
    if now - _last_ratings < RATINGS_EVERY_S:
        return
    _last_ratings = now
    # A report split into cards is rated on them, not by typing.
    split = pulse_store.get(store.SPLIT_REPORTS)
    split = {str(attempt) for attempt in split} if isinstance(split, list) else set()
    for row in pulse_store.attempts_since(REPORT, now - RATINGS_DAYS * 86400):
        if row["state"] != store.DELIVERED or str(row["attempt_id"]) in split:
            continue
        picked = _run_picks(pulse_store, row)
        shown = None if picked is None else candidates.shown(picked)
        try:
            items, ratings = report.ratings_after(home, chat_id=row["session_key"], tag=row["tag"],
                                                  since=row["created_at"] - delivery.SINCE_SLACK_S, shown=shown)
        except hermes.HermesUnreadable:
            continue
        if items:
            pulse_store.set_ratings(row["attempt_id"], json.dumps(items), report.ratings_json(ratings))


def rating_counts(pulse_store: store.PulseStore) -> dict[str, tuple[int, int]]:
    """Kind -> (rated useful, rated not), over every rated report."""
    return report.rating_counts(pulse_store)


def _log_problem(problem: str) -> None:
    global _last_problem
    if problem and problem != _last_problem:
        logger.info("conduit_push: Pulse: %s", problem)
    _last_problem = problem


def _probe_due(pulse_store: store.PulseStore, now: float) -> bool:
    """Whether a delivery check is due: one interval after the last check,
    and after the last turn of any kind Hermes delivered, which shows as
    much (on Eric's host four checks a day ran beside four delivered
    reports, 2026-12-03)."""
    last = max((at for at in (pulse_store.last_attempt_at(PROBE), pulse_store.last_delivered_at())
                if at is not None), default=None)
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


def turn_trouble(pulse_store: store.PulseStore, zone: Any) -> Optional[dict[str, Any]]:
    """When Pulse's turns keep failing: how many in a row since the last one
    Hermes delivered, when the first of them was made, and a line saying so
    for Settings > Pulse, the Pulse screen and `pulse status`; None while
    they get through. On Eric's host every turn failed for three days and
    nothing said so: no reports, no briefs, no warning (2026-12-03)."""
    streak = pulse_store.failing_streak(TROUBLE_COUNTED)
    if len(streak) < TROUBLE_AFTER:
        return None
    since = min(float(row["created_at"]) for row in streak)
    detail = " ".join(str(streak[0].get("detail") or "").split())[:160]
    when = datetime.fromtimestamp(since, zone).strftime("%a %d %b %H:%M")
    count = f"{len(streak)} or more" if len(streak) >= TROUBLE_COUNTED else str(len(streak))
    line = (f"Pulse's last {count} turns didn't get through, since {when}"
            + (f" ({detail.rstrip('.')})" if detail else "")
            + ". Pulse's messages aren't arriving; Hermes' log says why, often its compression or Pulse's model.")
    return {"failed": len(streak), "since": since, "detail": detail, "line": line}


def home_chat(pulse_store: store.PulseStore, home: Path,
              looks_elsewhere: bool = False) -> tuple[Optional[hermes.HomeChat], str]:
    """The chat Pulse speaks in, and what's wrong when there's none.
    ``looks_elsewhere``: where the problem is shown (Settings > Pulse,
    ``pulse status``), a chat with its title in another profile is named;
    the loop's calls skip reading every profile's store."""
    try:
        chat_id = pulse_store.get("home_session_key")
        if chat_id:
            chat = hermes.chat_by_id(home, chat_id)
            return (chat, "") if chat else (None, f"no open chat has the id {chat_id}")
        title = pulse_store.get("home_title") or "Pulse"
        chats = hermes.find_home_chat(home, title)
    except hermes.HermesUnreadable as error:
        return None, f"can't read Hermes's state.db: {error}"
    if not chats:
        return None, _no_home_chat(home, title, looks_elsewhere)
    problem = ""
    if len(chats) > 1:
        problem = f'{len(chats)} chats are titled "{title}"; using the {"pinned" if chats[0].pinned else "latest"} one'
    elif not chats[0].pinned:
        problem = f'Pulse\'s chat "{title}" isn\'t pinned, so Hermes could prune it; pin it from Settings > Pulse'
    return chats[0], problem


def _no_home_chat(home: Path, title: str, looks_elsewhere: bool) -> str:
    """Why Pulse has no chat: none is titled ``title`` in its profile, and
    any other profile's chat with that title, which Pulse never reads, is
    named, so a chat made in the wrong profile is found (issue 1681)."""
    there = []
    for name, path in report.profile_homes(home) if looks_elsewhere else ():
        try:
            if hermes.find_home_chat(path, title):
                there.append(name)
        except hermes.HermesUnreadable as error:
            logger.debug("Pulse: couldn't look for its chat in profile %s: %s", name, error)
    if not there:
        return f'Pulse has no chat titled "{title}" yet; set it up in Settings > Pulse'
    profile = proposals.profile_name(home)
    where = " and ".join(f'"{name}"' for name in there)
    return (f'Pulse runs in profile "{profile}" and has no chat titled "{title}" there '
            f'({"profile" if len(there) == 1 else "profiles"} {where} {"has" if len(there) == 1 else "have"} one, which this Pulse doesn\'t read); '
            f'set it up in Settings > Pulse')

