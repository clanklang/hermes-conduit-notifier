"""Bind workstream tools and per-profile runtime state."""

from __future__ import annotations

import itertools
import logging
import sys
import threading
import time
import types
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from ... import degraded as degraded  # ty: ignore[import-not-found]
from ... import directory_tool as directory_tool  # ty: ignore[import-not-found]
from ... import screen_lock as screen_lock  # ty: ignore[import-not-found]
from ... import stamps as stamps  # ty: ignore[import-not-found]
from ..rooms import room_work as room_work
from . import handoff_text as handoff_text
from . import related_work as related_work
from . import screen_views as screen_views
from . import shown_cards as shown_cards
from . import step_journal as step_journal
from . import (
    tool_agents,
    tool_asks,
    tool_calls,
    tool_config,
    tool_contacts,
    tool_digest,
    tool_dispatch,
    tool_identity,
    tool_lifetime,
    tool_linked,
    tool_lookup,
    tool_panel_actions,
    tool_panel_settings,
    tool_panel_views,
    tool_policy,
    tool_progress,
    tool_quick,
    tool_reads,
    tool_recovery,
    tool_replay,
    tool_report,
    tool_reviews,
    tool_room,
    tool_room_answers,
    tool_room_watch,
    tool_screen,
    tool_send,
    tool_shutdown,
    tool_start,
    tool_steps,
    tool_turns,
    tool_waits,
    tool_wakes,
    work_store,
    work_watch,
)
from . import tool_schemas as tool_schemas
from . import work_approvals as work_approvals
from . import work_broker as work_broker
from . import work_coord as work_coord
from . import work_links as work_links
from . import work_models as work_models
from . import work_notes as work_notes
from . import work_resolution as work_resolution
from . import work_transcript as work_transcript
from . import work_trees as work_trees
from .screen_views import _compacted_into as _compacted_into
from .screen_views import screen_possible as screen_possible
from .step_summaries import _masked as _masked
from .tool_config import (
    CHECK_FAILED as CHECK_FAILED,
)
from .tool_config import (
    STRICT as STRICT,
)
from .tool_config import (
    TOOLS as TOOLS,
)
from .tool_config import (
    TOOLSET as TOOLSET,
)
from .tool_config import (
    WORKER_TOOLS as WORKER_TOOLS,
)
from .tool_defaults import DIGEST_RESULT_CHARS as DIGEST_RESULT_CHARS
from .tool_defaults import WORK_TAIL as WORK_TAIL
from .tool_schemas import (
    EMOJI,
    SCHEMAS,
)
from .work_text import _ago
from .work_transcript import _asked_in as _asked_in

# Read defaults through the facade so each profile retains its own overrides.
globals().update({name: value for name, value in vars(tool_config).items() if name.isupper()})

ANSWER_CHARS = tool_schemas.ANSWER_CHARS
ASK_CHARS = tool_schemas.ASK_CHARS
END_BYPASS_BUDGET_S = work_approvals.END_BYPASS_BUDGET_S
HANDOFF_RESULT_CHARS = handoff_text.HANDOFF_RESULT_CHARS
HANDOFF_TITLE_SECONDS = handoff_text.HANDOFF_TITLE_SECONDS
SHOWN_CARDS = shown_cards.SHOWN_CARDS
_GENERIC = related_work._GENERIC
_RESULT_KEPT_CHARS = handoff_text._RESULT_KEPT_CHARS
_RESULT_READ_CHARS = handoff_text._RESULT_READ_CHARS
_SHOWN = shown_cards._SHOWN
_SHOWN_RESOLVED = work_resolution._SHOWN_RESOLVED
_UNJOURNALED_FILE = step_journal._UNJOURNALED_FILE
_apart = related_work._apart
_covers = related_work._covers
_files = related_work._files
_from_call = related_work._from_call
_hand_off_title = handoff_text._hand_off_title
_in_transcript = work_transcript._in_transcript
_link = work_links._link
_model_title = handoff_text._model_title
_note_unjournaled = step_journal._note_unjournaled
_notes_path = work_notes._notes_path
_option_files = shown_cards._option_files
_options_line = shown_cards._options_line
_read_unjournaled = step_journal._read_unjournaled
_result_kept = handoff_text._result_kept
_retire_auto_continue = step_journal._retire_auto_continue
_same_waiter = screen_views._same_waiter
_secret_arg = handoff_text._secret_arg
_show_in_desktop = work_resolution._show_in_desktop
_show_resolved_once = work_resolution._show_resolved_once
_shown = shown_cards._shown
_shown_line = shown_cards._shown_line
_similar = related_work._similar
_step_line = handoff_text._step_line
_task_words = related_work._task_words
_words = related_work._words
_yolo = work_approvals._yolo
end_bypasses = work_approvals.end_bypasses

logger = logging.getLogger("hermes.plugins.conduit_push")
_wake_lock = threading.Lock()
_wakes: dict[tuple[str, str], tuple[list[str], Any]] = {}
_swept: set[str] = set()
_sweep_lock = threading.RLock()
_sweeping: set[str] = set()
_PROCESS_STARTED = time.time()
_host_stamp = work_store.host_stamp
_redirecting: set[tuple[str, str]] = set()
_replies: dict[str, str] = {}
_call_grace: set = set()
_agents: dict[tuple[str, str], set[str]] = {}
_bot_chat_agents: dict[str, set[str]] = {}
_agent_ids: dict[str, str] = {}
_held: dict[tuple[str, str], tuple[str, float | None]] = {}
_held_timers: dict[tuple[str, str], Any] = {}
_stopped_agents: dict[tuple[str, str], tuple[float, float]] = {}
_pinned_home: Path | None = None
_title_cache: dict[tuple[str, str], tuple[float, str]] = {}
_policy_cache: dict[str, tuple[float, str]] = {}
_quick_steps_cache: dict[str, tuple[float, int]] = {}
_COPIES = "conduit_push_work_copies"
_load_verdicts: dict[tuple[str, str], str] = {}
_shutting_down = threading.Event()
_gateways: list = []
_turn_gateways: dict[tuple[str, str], Any] = {}
_code_cells: dict[str, list] = {}
_code_cells_lock = threading.Lock()
_asks: dict[tuple[str, str], str] = {}
_steps: dict[tuple[str, str], tuple[float, int]] = {}
_steps_lock = threading.Lock()
_did: dict[tuple[str, str], list[list[Any]]] = {}
_ran: dict[tuple[str, str], list] = {}
_handed: dict[tuple[str, str], tuple[str, str, str]] = {}
_last_take = threading.local()
_memory_tool_cache: dict[str, tuple[float, str, frozenset]] = {}
_memory_tool_lock = threading.Lock()
_not_work: OrderedDict[tuple[str, str], tuple] = OrderedDict()
_not_work_lock = threading.Lock()
_unreadable_warned = -1e9
_not_compacted: set[str] = set()
_turn_began: dict[str, float] = {}
_unjournaled: set[str] = set()
_wait_next = itertools.count(1)
_wait_unpushed: OrderedDict[str, int] = (
    OrderedDict()
)  # chat -> its wait's token, until the push is queued
_wait_tokens: OrderedDict[str, list[int]] = (
    OrderedDict()
)  # line -> tokens of the waits queued with it, oldest first
_wait_pushed: OrderedDict[int, None] = OrderedDict()  # tokens whose push was queued
_wait_wakes: OrderedDict[tuple[str, str], int] = OrderedDict()  # (Bot Chat, text) -> sendings
_wait_turns: OrderedDict[str, None] = OrderedDict()  # Hermes' turn ids that answer one
_wait_lock = threading.Lock()
_update_turns: OrderedDict[str, tuple[str, list[str]]] = OrderedDict()
_update_lock = threading.Lock()
_app_lock = threading.Lock()
_screen_watchers: set[str] = set()
_screen_generation = [0]
_fork_claims: set[str] = set()
_wake_asks: dict[tuple[str, str], set[str]] = {}
_wake_tells: dict[tuple[str, str], set[str]] = {}
_wake_answers: dict[tuple[str, str], set[str]] = {}
_wake_items: dict[tuple[str, str], list[str]] = {}
_finished: set[str] = set()
_wake_held: dict[tuple[str, str], float] = {}
_call_held: dict[tuple[str, str], list[tuple[str, str]]] = {}
_call_checks: dict[tuple[str, str], Any] = {}
_ask_lock = threading.Lock()
_acted: dict[str, dict] = {}
_asks_done: dict[str, None] = {}
_ask_watchers: dict[str, Any] = {}
_ask_armed: dict[str, float] = {}
_ask_generation = [0]
_linked_framed: dict[str, list[str]] = {}
_linked_replied: set[str] = set()
_linked_lock = threading.Lock()
_tool_runtime = sys.modules[__name__]


def _not_a_child(_: Any) -> bool:
    return False


_is_child: Callable[[Any], bool] = _not_a_child


def register(ctx: Any, *, is_child: Callable[[Any], bool]) -> None:
    global _is_child, _pinned_home
    _is_child = is_child
    _pinned_home = _ambient_home()
    if _pinned_home is not None:
        # The dashboard's routes act through the copy Hermes loaded for a
        # bot, whose hooks see that bot's turns (copy_for).
        _copies()[str(_pinned_home)] = sys.modules[__name__]
    if not hasattr(ctx, "register_tool"):
        return
    for name in (*TOOLS, *WORKER_TOOLS):
        schema = SCHEMAS[name]

        def handler(args: Any, session_id: Any = None, _name: str = name, **_: Any) -> str:
            return handle(_name, args, session_id=session_id)

        # A workstream's own tool stays offered while the bot has work at
        # all, so turning workstreams off doesn't take it from a running one.
        check = has_registry if name in WORKER_TOOLS else available
        tool = {
            "name": name,
            "toolset": TOOLSET,
            "schema": schema,
            "handler": handler,
            "check_fn": check,
        }
        try:
            try:
                ctx.register_tool(**tool, description=schema["description"], emoji=EMOJI[name])
            except TypeError:
                ctx.register_tool(**tool)
        except Exception:
            logger.warning("conduit_push: could not register %s", name, exc_info=True)
    work_watch.register(ctx, tell=_watch_tell, ago=_ago, watched=_watched)
    start_recovery(_pinned_home)


def _copies() -> dict:
    holder = sys.modules.setdefault(_COPIES, types.ModuleType(_COPIES))
    copies = getattr(holder, "copies", None)
    if not isinstance(copies, dict):
        copies = {}
        holder.__dict__["copies"] = copies
    return copies


def copy_for(home: Any) -> Any:
    """The copy of this module Hermes loaded for the bot at ``home``, else
    None (no chat of that bot has run in this process)."""
    try:
        return _copies().get(str(Path(home)))
    except TypeError:
        return None


def _home() -> Path | None:
    """This bot's home: the one this copy registered under (an ambient
    lookup off the turn thread can answer with the launch profile's)."""
    return _pinned_home or _ambient_home()


def _ambient_home() -> Path | None:
    try:
        from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

        return Path(get_hermes_home())
    except Exception:
        return None


def _store(home: Path | None = None) -> work_store.Store | None:
    home = home or _home()
    return work_store.Store(home) if home is not None else None


_hosted_elsewhere = partial(tool_lifetime._hosted_elsewhere, _tool_runtime)
stop = partial(tool_lifetime.stop, _tool_runtime)
policy = partial(tool_identity.policy, _tool_runtime)
quick_steps = partial(tool_identity.quick_steps, _tool_runtime)
has_registry = partial(tool_identity.has_registry, _tool_runtime)
available = partial(tool_identity.available, _tool_runtime)
is_bot_chat = partial(tool_identity.is_bot_chat, _tool_runtime)
_titled_bot_chat = partial(tool_identity._titled_bot_chat, _tool_runtime)
_pending_title = tool_identity._pending_title
_bot_name = tool_identity._bot_name
screen_who = partial(tool_screen.screen_who, _tool_runtime)
_in_fork = tool_screen._in_fork
fork_ended = partial(tool_screen.fork_ended, _tool_runtime)
screen_block = partial(tool_screen.screen_block, _tool_runtime)
_same_chat = partial(tool_screen._same_chat, _tool_runtime)
screen_turn_ended = partial(tool_screen.screen_turn_ended, _tool_runtime)
_waiting_work = partial(tool_screen._waiting_work, _tool_runtime)
_still_waits = partial(tool_screen._still_waits, _tool_runtime)
_screen_freed = partial(tool_screen._screen_freed, _tool_runtime)
_send_screen_free = partial(tool_screen._send_screen_free, _tool_runtime)
_watch_screen = partial(tool_screen._watch_screen, _tool_runtime)
_screen_line = partial(tool_screen._screen_line, _tool_runtime)
needs_you = partial(tool_waits.needs_you, _tool_runtime)
_bounded = partial(tool_waits._bounded, _tool_runtime)
_note_wait_line = partial(tool_waits._note_wait_line, _tool_runtime)
wait_pushed = partial(tool_waits.wait_pushed, _tool_runtime)
_take_wait_tokens = partial(tool_waits._take_wait_tokens, _tool_runtime)
_return_wait_tokens = partial(tool_waits._return_wait_tokens, _tool_runtime)
_note_wait_wake = partial(tool_waits._note_wait_wake, _tool_runtime)
_forget_wait_wake = partial(tool_waits._forget_wait_wake, _tool_runtime)
note_wait_wake = partial(tool_waits.note_wait_wake, _tool_runtime)
waits_only_turn = partial(tool_waits.waits_only_turn, _tool_runtime)
note_update_turn = partial(tool_waits.note_update_turn, _tool_runtime)
update_place = partial(tool_waits.update_place, _tool_runtime)
forget_update_turn = partial(tool_waits.forget_update_turn, _tool_runtime)
wait_title = partial(tool_waits.wait_title, _tool_runtime)
answered = partial(tool_waits.answered, _tool_runtime)
_start = partial(tool_start._start, _tool_runtime)
_brief = partial(tool_start._brief, _tool_runtime)
_quoted_words = partial(tool_start._quoted_words, _tool_runtime)
_ask_words = partial(tool_start._ask_words, _tool_runtime)
_turn_asks = tool_start._turn_asks
_users_message_at = tool_start._users_message_at
_users_words = tool_start._users_words
_send = partial(tool_send._send, _tool_runtime)
_new_title = tool_send._new_title
_with_unsent_brief = partial(tool_send._with_unsent_brief, _tool_runtime)
_deliver = partial(tool_send._deliver, _tool_runtime)
_answered_question = tool_send._answered_question
_ask_bot = tool_contacts._ask_bot
_bots = partial(tool_contacts._bots, _tool_runtime)
_here = partial(tool_contacts._here, _tool_runtime)
_find_bot = partial(tool_contacts._find_bot, _tool_runtime)
_home_of = tool_contacts._home_of
_bot_chat_of = tool_contacts._bot_chat_of
_chain = tool_contacts._chain
_other_bot = partial(tool_contacts._other_bot, _tool_runtime)
_to_bots_off = partial(tool_contacts._to_bots_off, _tool_runtime)
_pair_count = partial(tool_contacts._pair_count, _tool_runtime)
_busy_note = partial(tool_contacts._busy_note, _tool_runtime)
_ask = partial(tool_asks._ask, _tool_runtime)
_tell = partial(tool_asks._tell, _tool_runtime)
_reply = partial(tool_asks._reply, _tool_runtime)
_reply_directory = partial(tool_asks._reply_directory, _tool_runtime)
_deliver_answer = partial(tool_asks._deliver_answer, _tool_runtime)
_decline = partial(tool_asks._decline, _tool_runtime)
_withdraw = partial(tool_asks._withdraw, _tool_runtime)
_call_of = tool_calls._call_of
call_ended = partial(tool_calls.call_ended, _tool_runtime)
_call_id = tool_calls._call_id
_call_hold = partial(tool_calls._call_hold, _tool_runtime)
_call_on = partial(tool_calls._call_on, _tool_runtime)
adopt = partial(tool_calls.adopt, _tool_runtime)
call_start_failed = partial(tool_calls.call_start_failed, _tool_runtime)
_progress = partial(tool_progress._progress, _tool_runtime)
_watched = partial(tool_progress._watched, _tool_runtime)
_other_work = partial(tool_progress._other_work, _tool_runtime)
_watch_tell = partial(tool_progress._watch_tell, _tool_runtime)
_progress_line = tool_progress._progress_line
_no_such = partial(tool_reads._no_such, _tool_runtime)
_row = partial(tool_reads._row, _tool_runtime)
mend_links = partial(tool_reads.mend_links, _tool_runtime)
_list = partial(tool_reads._list, _tool_runtime)
_worker_read = partial(tool_reads._worker_read, _tool_runtime)
_read = partial(tool_reads._read, _tool_runtime)
_sweep = partial(tool_recovery._sweep, _tool_runtime)
_sweep_once = partial(tool_recovery._sweep_once, _tool_runtime)
_keep_held = partial(tool_recovery._keep_held, _tool_runtime)
_kept_held = partial(tool_recovery._kept_held, _tool_runtime)
_recover = partial(tool_recovery._recover, _tool_runtime)
_recover_one = partial(tool_recovery._recover_one, _tool_runtime)
_replay = partial(tool_replay._replay, _tool_runtime)
_replay_one = partial(tool_replay._replay_one, _tool_runtime)
_is_shutting_down = partial(tool_shutdown._is_shutting_down, _tool_runtime)
_gateway_stopping = partial(tool_shutdown._gateway_stopping, _tool_runtime)
_watch_gateway = partial(tool_shutdown._watch_gateway, _tool_runtime)
_watch_shutdown = partial(tool_shutdown._watch_shutdown, _tool_runtime)
_on_gateway = tool_shutdown._on_gateway
_watch_tui_stopper = partial(tool_shutdown._watch_tui_stopper, _tool_runtime)
start_recovery = partial(tool_shutdown.start_recovery, _tool_runtime)
_bridge_block = partial(tool_policy._bridge_block, _tool_runtime)
code_chat = partial(tool_policy.code_chat, _tool_runtime)
_code_began = partial(tool_policy._code_began, _tool_runtime)
_runs_code = partial(tool_policy._runs_code, _tool_runtime)
code_ended = partial(tool_policy.code_ended, _tool_runtime)
tool_block = partial(tool_policy.tool_block, _tool_runtime)
_tool_block = partial(tool_policy._tool_block, _tool_runtime)
_memory_tools = partial(tool_policy._memory_tools, _tool_runtime)
_memory_provider = partial(tool_policy._memory_provider, _tool_runtime)
_linked_worker_block = partial(tool_policy._linked_worker_block, _tool_runtime)
_workstream_block = partial(tool_policy._workstream_block, _tool_runtime)
note_turn_ask = partial(tool_quick.note_turn_ask, _tool_runtime)
_hand_off = partial(tool_quick._hand_off, _tool_runtime)
_handed_off = partial(tool_quick._handed_off, _tool_runtime)
_take_steps = partial(tool_quick._take_steps, _tool_runtime)
step_ran = partial(tool_quick.step_ran, _tool_runtime)
give_back_steps = partial(tool_quick.give_back_steps, _tool_runtime)
app_settings = partial(tool_panel_settings.app_settings, _tool_runtime)
app_set_settings = partial(tool_panel_settings.app_set_settings, _tool_runtime)
_model_pick_ok = tool_panel_settings._model_pick_ok
app_list = partial(tool_panel_views.app_list, _tool_runtime)
_app_model = tool_panel_views._app_model
_app_row = partial(tool_panel_views._app_row, _tool_runtime)
_app_approval = partial(tool_panel_views._app_approval, _tool_runtime)
_app_approvable = partial(tool_panel_views._app_approvable, _tool_runtime)
_app_uncertain = partial(tool_panel_views._app_uncertain, _tool_runtime)
_app_manage = partial(tool_panel_views._app_manage, _tool_runtime)
_app_actions = partial(tool_panel_views._app_actions, _tool_runtime)
app_act = partial(tool_panel_actions.app_act, _tool_runtime)
_answer_for_another_chat = partial(tool_panel_actions._answer_for_another_chat, _tool_runtime)
_app_answer = partial(tool_panel_actions._app_answer, _tool_runtime)
_app_manage_act = partial(tool_panel_actions._app_manage_act, _tool_runtime)
_app_act = partial(tool_panel_actions._app_act, _tool_runtime)
_app_request_id = tool_panel_actions._app_request_id
_app_answer_approval = partial(tool_panel_actions._app_answer_approval, _tool_runtime)
_workstream = partial(tool_lookup._workstream, _tool_runtime)
_lookup = partial(tool_lookup._lookup, _tool_runtime)
_maybe_workstream = partial(tool_lookup._maybe_workstream, _tool_runtime)
_compacted_from = tool_lookup._compacted_from
is_workstream = partial(tool_lookup.is_workstream, _tool_runtime)
_checklist_only = partial(tool_steps._checklist_only, _tool_runtime)
_began_key = tool_steps._began_key
step_started = partial(tool_steps.step_started, _tool_runtime)
step_ended = partial(tool_steps.step_ended, _tool_runtime)
card_shown = partial(tool_steps.card_shown, _tool_runtime)
shown_board = partial(tool_steps.shown_board, _tool_runtime)
review_naming = partial(tool_steps.review_naming, _tool_runtime)
_stopped_before_its_turn = partial(tool_turns._stopped_before_its_turn, _tool_runtime)
_stopped_with_agents = partial(tool_turns._stopped_with_agents, _tool_runtime)
_stop_late_turn = partial(tool_turns._stop_late_turn, _tool_runtime)
_turn_started = partial(tool_turns._turn_started, _tool_runtime)
_turn_ended = partial(tool_turns._turn_ended, _tool_runtime)
_turn_finished = partial(tool_turns._turn_finished, _tool_runtime)
_settle = partial(tool_turns._settle, _tool_runtime)
_ledger_turn_end = partial(tool_turns._ledger_turn_end, _tool_runtime)
_notice_user_words = partial(tool_turns._notice_user_words, _tool_runtime)
_stopped_report = partial(tool_turns._stopped_report, _tool_runtime)
_call_job = partial(tool_turns._call_job, _tool_runtime)
turn_started = partial(tool_turns.turn_started, _tool_runtime)
turn_ended = partial(tool_turns.turn_ended, _tool_runtime)
turn_finished = partial(tool_turns.turn_finished, _tool_runtime)
agent_started = partial(tool_agents.agent_started, _tool_runtime)
agent_stopped = partial(tool_agents.agent_stopped, _tool_runtime)
_bot_chat_agent_stopped = partial(tool_agents._bot_chat_agent_stopped, _tool_runtime)
bot_chat_agents = partial(tool_agents.bot_chat_agents, _tool_runtime)
_with_agents = tool_agents._with_agents
_stop_agents = partial(tool_agents._stop_agents, _tool_runtime)
_settle_held = partial(tool_agents._settle_held, _tool_runtime)
awaited_agents = partial(tool_agents.awaited_agents, _tool_runtime)
asked_note = partial(tool_digest.asked_note, _tool_runtime)
_chat_title = tool_digest._chat_title
digest = partial(tool_digest.digest, _tool_runtime)
_settings_line = tool_digest._settings_line
_room_reply = tool_report._room_reply
_in_room = tool_report._in_room
_report = partial(tool_report._report, _tool_runtime)
_settle_room_line = partial(tool_report._settle_room_line, _tool_runtime)
_wake_text = partial(tool_report._wake_text, _tool_runtime)
_coordinator_busy = tool_report._coordinator_busy
_queue_wake = partial(tool_wakes._queue_wake, _tool_runtime)
_check_call_hold = partial(tool_wakes._check_call_hold, _tool_runtime)
_release_call_lines = partial(tool_wakes._release_call_lines, _tool_runtime)
_send_wake = partial(tool_wakes._send_wake, _tool_runtime)
_hold_wake = partial(tool_wakes._hold_wake, _tool_runtime)
_asks_unreached = partial(tool_wakes._asks_unreached, _tool_runtime)
register_room_work = partial(tool_room.register_room_work, _tool_runtime)
handle_room_work = partial(tool_room.handle_room_work, _tool_runtime)
_room_work = partial(tool_room._room_work, _tool_runtime)
_of_room = tool_room._of_room
_linked_row = partial(tool_room._linked_row, _tool_runtime)
_ask_for_room = partial(tool_room._ask_for_room, _tool_runtime)
client_enqueue = tool_room_answers.client_enqueue
_wait_for_owner = partial(tool_room_answers._wait_for_owner, _tool_runtime)
_answered = partial(tool_room_answers._answered, _tool_runtime)
_act_on_answer = partial(tool_room_answers._act_on_answer, _tool_runtime)
_watch_asks = partial(tool_room_watch._watch_asks, _tool_runtime)
check_asks = partial(tool_room_watch.check_asks, _tool_runtime)
watch_share_ask = partial(tool_room_watch.watch_share_ask, _tool_runtime)
_share_answered = partial(tool_room_watch._share_answered, _tool_runtime)
_tell_room = partial(tool_linked._tell_room, _tool_runtime)
_wake_linked = partial(tool_linked._wake_linked, _tool_runtime)
_post_linked = partial(tool_linked._post_linked, _tool_runtime)
frame_room = partial(tool_linked.frame_room, _tool_runtime)
room_turn_begin = partial(tool_linked.room_turn_begin, _tool_runtime)
room_turn_replied = partial(tool_linked.room_turn_replied, _tool_runtime)
room_turn_ended = partial(tool_linked.room_turn_ended, _tool_runtime)
_report_linked = partial(tool_linked._report_linked, _tool_runtime)
handle = partial(tool_dispatch.handle, _tool_runtime)
_arguments = tool_dispatch._arguments
_handle = partial(tool_dispatch._handle, _tool_runtime)
_stop = partial(tool_dispatch._stop, _tool_runtime)
flush_wakes = partial(tool_lifetime.flush_wakes, _tool_runtime)
owns_review = partial(tool_reviews.owns_review, _tool_runtime)
in_workstream = partial(tool_reviews.in_workstream, _tool_runtime)
forward_review = partial(tool_reviews.forward_review, _tool_runtime)
_from_a_peer = tool_reviews._from_a_peer
