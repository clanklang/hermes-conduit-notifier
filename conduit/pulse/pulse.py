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

import hashlib
import logging
import os
import socket
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

from . import pulse_ahead as ahead  # noqa: F401
from . import pulse_brief as brief
from . import pulse_candidates as candidates  # noqa: F401
from . import pulse_claims as claims  # noqa: F401
from . import pulse_delivery as delivery  # noqa: F401
from . import pulse_followup as followup
from . import pulse_hermes as hermes  # noqa: F401
from . import pulse_host as host  # noqa: F401
from . import pulse_hours as hours  # noqa: F401
from . import pulse_learning as learning  # noqa: F401
from . import pulse_memory as memory
from . import pulse_picks as pulse_picks
from . import pulse_places as places
from . import pulse_prefs as prefs  # noqa: F401
from . import pulse_proposals as proposals  # noqa: F401
from . import pulse_quiet as quiet  # noqa: F401
from . import pulse_report as report  # noqa: F401
from . import pulse_spots as spots  # noqa: F401
from . import pulse_store as store
from . import pulse_tools as tools
from .delivery_cards import _brief_look as _brief_look
from .delivery_cards import _mark_turn_card as _mark_turn_card
from .delivery_cards import _turn_cards as _turn_cards
from .home_chat import _no_home_chat as _no_home_chat
from .home_chat import home_chat as home_chat
from .home_chat import turn_trouble as turn_trouble
from .memory_run import _count_checks as _count_checks
from .memory_run import _maybe_memory as _maybe_memory
from .memory_run import _memory_run as _memory_run
from .memory_run import _spent_today as _spent_today
from .memory_run import memory_sources as memory_sources
from .model_access import CUT_OFF_SHARE as CUT_OFF_SHARE
from .model_access import ERROR_TEXT_LIMIT as ERROR_TEXT_LIMIT
from .model_access import ZONE_TTL_S as ZONE_TTL_S
from .model_access import _log_unread as _log_unread
from .model_access import _memory_llm as _memory_llm
from .model_access import _on_route as _on_route
from .model_access import _own_profile_scope as _own_profile_scope
from .model_access import _zone_cache as _zone_cache
from .model_access import chat_model as chat_model
from .model_access import chat_route as chat_route
from .model_access import closed_schema as closed_schema
from .model_access import error_text as error_text
from .model_access import lent_route as lent_route
from .model_access import memory_slot as memory_slot
from .model_access import structured_args as structured_args
from .model_access import turn_model as turn_model
from .push_payload import _push_how as _push_how
from .push_payload import _pushed_picks as _pushed_picks
from .push_payload import _report_lines as _report_lines
from .push_payload import _run_closes as _run_closes
from .push_payload import _run_picks as _run_picks
from .push_payload import _unread_copy as _unread_copy
from .push_payload import push_copy as push_copy
from .push_payload import pushes as pushes
from .report_run import _collect_ratings as _collect_ratings
from .report_run import _maybe_report as _maybe_report
from .report_run import _report_due as _report_due
from .report_run import _report_run as _report_run
from .report_run import _send_report as _send_report
from .report_run import _start_report_run as _start_report_run
from .report_run import rating_counts as rating_counts
from .report_run import report_zone as report_zone
from .scheduler import TROUBLE_AFTER as TROUBLE_AFTER
from .scheduler import TROUBLE_COUNTED as TROUBLE_COUNTED
from .scheduler import TURN_CARD_RETRY_S as TURN_CARD_RETRY_S
from .scheduler import TURN_CARDS_DONE as TURN_CARDS_DONE
from .scheduler import TURN_CARDS_DONE_KEEP as TURN_CARDS_DONE_KEEP
from .scheduler import TURN_WHY as TURN_WHY
from .scheduler import _dashboard_here as _dashboard_here
from .scheduler import _hosts_chats as _hosts_chats
from .scheduler import _log_problem as _log_problem
from .scheduler import _maybe_brief as _maybe_brief
from .scheduler import _maybe_followup as _maybe_followup
from .scheduler import _maybe_moment as _maybe_moment
from .scheduler import _maybe_probe as _maybe_probe
from .scheduler import _probe_due as _probe_due
from .scheduler import _quiet as _quiet
from .scheduler import _say_no_host as _say_no_host
from .scheduler import _send as _send
from .scheduler import _sender as _sender
from .scheduler import host_problem as host_problem
from .scheduler import tick as tick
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
RUN_WORKING, RUN_READY, RUN_FAILED, RUN_SENT, RUN_DROPPED = (
    "working",
    "ready",
    "failed",
    "sent",
    "dropped",
)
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
PROBE_NOTE = (
    "This turn was started by Pulse, the plugin that lets Hermes speak up on its own, to check that "
    "this chat can take turns while nobody is watching. Reply with one short line saying the check "
    "arrived. Don't use any tools."
)
BLOCK_MESSAGE = tools.NO_TOOLS
HELD_MESSAGE = (
    "Tools are off in this chat while a Pulse turn is in progress here: answer without them, or ask "
    "the user to try again in a moment."
)

_ctx: Any = None
# Set once pre_llm_call is registered: without it a Pulse turn isn't
# recognized, so it would run with tools and push like the user's own.
turns_marked = False
_thread: threading.Thread | None = None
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
_last_problem: str = ""
_last_ratings: float = 0.0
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
_memory_thread: threading.Thread | None = None
_report_thread: threading.Thread | None = None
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
_said_stale: bool = False
_said_no_host: bool = False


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
    return (
        isinstance(lease, dict)
        and lease.get("build") != build_stamp()
        and not _owner_gone(lease.get("owner"))
    )


def register(ctx: Any) -> None:
    """Starts the Pulse loop for this load. It only acts in a process that
    hosts Conduit's chats, and only while Pulse is on."""
    global _ctx, _thread, _stop, _started_at, _memory_task
    _ctx = ctx
    try:
        ctx.register_auxiliary_task(
            memory.TASK, display_name=memory.TASK_NAME, description=memory.TASK_DESCRIPTION
        )
        _memory_task = True
    except Exception:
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
        slot.__dict__.update(holder=me, at=now)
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
            slot.__dict__["holder"] = None


def stop(timeout: float = 1.0) -> None:
    _stop.set()
    _wake.set()
    thread = _thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)


def wake() -> None:
    """Runs the next tick now instead of after TICK_S (new inbox events)."""
    _wake.set()


def open_store(home: Path | None = None) -> store.PulseStore:
    return store.open_store(home or get_hermes_home())


# What Conduit titles a Pulse push (its `title_label`), and the English
# `title` an app without that label shows.
PUSH_TITLES = {
    FOLLOWUP: ("pulse.followup", "Pulse · Follow-up"),
    BRIEF: ("pulse.brief", "Your morning brief"),
    MOMENT: ("pulse.noticed", "Pulse noticed something"),
}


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


def _run(stopped: threading.Event) -> None:
    while not stopped.is_set():
        # Cleared before the tick, so a turn ending during it wakes the next.
        _wake.clear()
        try:
            tick()
        except Exception:
            logger.warning("conduit_push: Pulse tick failed", exc_info=True)
        _wake.wait(TICK_S)
    _leave_slot()


def _leads(pulse_store: store.PulseStore) -> bool:
    """Whether this process still runs the loop (a memory run stops when not)."""
    lease = pulse_store.get(store.LEADER)
    return (
        isinstance(lease, dict)
        and lease.get("owner") == _owner
        and isinstance(lease.get("until"), (int, float))
        and lease["until"] > time.time()
        and pulse_store.get("enabled")
        and bool(pulse_store.get("memory"))
    )
