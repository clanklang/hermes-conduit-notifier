"""Record workstream steps and track shown cards."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_store
from .related_work import _from_call
from .shown_cards import _SHOWN, SHOW, SHOWN_CARDS, _boards, _bridged_boards, _show_args, _shown
from .step_journal import BRIDGED, _note_unjournaled, _reads_only
from .step_summaries import _summary
from .work_text import _cut


def _checklist_only(runtime: ModuleType, tool_name: Any, args: Any = None) -> bool:
    """A workstream's checklist call (direct or through tool_call): no side
    effect to journal, and its words would fill work_read's steps."""
    if tool_name in runtime.WORKER_TOOLS:
        return True
    if tool_name != "tool_call":
        return False
    from ... import pulse_tools  # ty: ignore[import-not-found]

    names = [called for called, _ in pulse_tools.called(args)]
    return bool(names) and all(called in runtime.WORKER_TOOLS for called in names)


def _began_key(home: Path, ref: str) -> str:
    return f"{home}\0{ref}"


def step_started(
    runtime: ModuleType,
    session_id: Any,
    tool_name: Any,
    args: Any,
    *,
    turn_id: Any = None,
    tool_call_id: Any = None,
) -> None:
    if _checklist_only(runtime, tool_name, args):
        if tool_name == "tool_call" and tool_call_id:
            with runtime._wake_lock:
                if len(runtime._unjournaled) > 512:
                    runtime._unjournaled.clear()
                runtime._unjournaled.add(str(tool_call_id))
        return
    tool = str(tool_name or "")
    if tool == "tool_call":
        # Journaled under the tools it calls, so recovery can tell a bridged
        # read from a bridged write.
        from ... import pulse_tools  # ty: ignore[import-not-found]

        names = ",".join(_cut(called, 60) for called, _ in pulse_tools.called(args))
        # Too long to keep whole: a name no tool has, so it counts as a change.
        tool = BRIDGED + (names if len(names) <= 200 else names[:180] + ",(more)")
    home, work, unreadable = runtime._lookup(session_id)
    if work is None or home is None:
        if unreadable and home is not None and not _reads_only(tool):
            _note_unjournaled(home, str(session_id), tool)
        return
    try:
        work_store.Store(home).step_started(
            work.ref,
            work.session_id,
            tool,
            turn_id=str(turn_id or ""),
            tool_call_id=str(tool_call_id or ""),
            summary=_summary(args),
        )
    except Exception:
        # The step runs anyway: recovery mustn't read its missing row as
        # nothing in flight.
        if not _reads_only(tool):
            _note_unjournaled(home, work.session_id, tool)
        raise


def step_ended(
    runtime: ModuleType,
    session_id: Any,
    tool_name: Any,
    *,
    tool_call_id: Any = None,
    status: Any = None,
    error_type: Any = None,
) -> None:
    if tool_name in runtime.WORKER_TOOLS:
        return
    if tool_name == "tool_call" and tool_call_id:
        with runtime._wake_lock:
            if str(tool_call_id) in runtime._unjournaled:
                runtime._unjournaled.discard(str(tool_call_id))
                return  # a bridged checklist call: it opened no step
    home, work = runtime._workstream(session_id)
    if work is None or home is None:
        return
    outcome = str(status or "") or ("error" if error_type else "ok")
    if outcome not in ("ok", "error", "cancelled", "timed_out", "blocked"):
        outcome = "error" if error_type else outcome[:20]
    if runtime._is_shutting_down() and str(status or "") != "ok":
        return  # cut off by the shutdown: it may have taken effect, so it stays open for recovery
    work_store.Store(home).step_ended(
        work.ref,
        tool=str(tool_name or ""),
        tool_call_id=str(tool_call_id or ""),
        outcome=outcome,
        prefix=BRIDGED if tool_name == "tool_call" else "",
    )


def card_shown(
    runtime: ModuleType, session_id: Any, tool_name: Any, args: Any, result: Any
) -> None:
    """A workstream's conduit_show drew cards in its own chat: kept for its
    coordinator, whose update says so, to show in the Bot Chat with
    ``from_work``. Kept per turn until the next turn draws its own or the
    work is resolved, a card's live name replacing its earlier one, the
    newest ``SHOWN_CARDS``."""
    if tool_name == "tool_call":
        boards = _bridged_boards(args, result)
    elif tool_name == SHOW:
        boards = _boards(result, depth=3)  # its own answer, top level only
    else:
        return
    if not boards:
        return
    home, work = runtime._workstream(session_id)
    if work is None or home is None or _from_call(work):
        return  # a call's job: the call shows its cards itself
    store = work_store.Store(home)
    # A new turn's cards replace the last turn's, which stay until then: its
    # update may reach the coordinator after this turn began.
    kept = _shown(store, work.ref)
    if kept is None or kept.get("turn") != work.turn_at:
        kept = {"cards": [], "turn": work.turn_at}
    titles = [called.get("title") for called, _ in _show_args(tool_name, args)]
    # Titles pair with boards only when every show drew one; otherwise which
    # title is whose isn't known, and the kept title stays.
    if len(titles) != len(boards):
        titles = []
    for index, board in enumerate(boards):
        for card in board["cards"]:
            live = card.get("live") if isinstance(card, dict) else None
            kept["cards"] = [
                old for old in kept["cards"] if not live or old.get("live") != live
            ] + [card]
        for key in ("layout", "next"):
            kept.pop(key, None)
            if board.get(key):
                kept[key] = board[key]
        title = titles[index] if index < len(titles) else None
        if isinstance(title, str) and title.strip():
            kept["title"] = _cut(title, 80)
    kept["cards"] = kept["cards"][-SHOWN_CARDS:]
    store.set_meta(_SHOWN + work.ref, json.dumps(kept, ensure_ascii=False))


def shown_board(runtime: ModuleType, session_id: Any, ref: Any) -> tuple[dict | None, str]:
    """The cards workstream ``ref`` showed in its last turn, for conduit_show
    in this bot's Bot Chat; else none and why."""
    home = runtime._home()
    ref = ref.strip().upper() if isinstance(ref, str) else ""
    if home is None or not ref or not work_store.exists(home):
        return None, runtime.NO_SUCH.format(ref=ref or "such work")
    store = work_store.Store(home)
    work = store.get(ref)
    if work is None:
        return None, runtime.NO_SUCH.format(ref=ref)
    if work.kind != "workstream":
        return None, f"{ref} is an ask between bots, not a workstream, so it has no cards to show."
    if isinstance(session_id, str) and session_id and work.session_id == session_id:
        return None, "Those cards are already in this chat."
    kept = _shown(store, ref)
    if kept is None:
        return None, (
            f"{ref} has no cards kept to show, so nothing was shown. Show what it found with "
            "cards of your own, or say it in your reply."
        )
    return kept, ""


def review_naming(runtime: ModuleType, session_id: Any, text: Any) -> str | None:
    """The workstream whose kept review (the one the plugin built from its
    report, _keep_options) has two or more options whose files ``text``
    names, for a conduit_show this Bot Chat wrote out as text with the
    files in its Markdown (leaked_calls); None when there's none."""
    home = runtime._home()
    if (
        not isinstance(text, str)
        or not text
        or home is None
        or not work_store.exists(home)
        or not runtime.is_bot_chat(session_id, home)
    ):
        return None
    store = work_store.Store(home)
    for key in store.meta_keys(_SHOWN):
        kept = _shown(store, key[len(_SHOWN) :])
        reviews = [
            card.get("review")
            for card in (kept or {}).get("cards", [])
            if isinstance(card, dict) and card.get("type") == "review"
        ]
        files = [
            option.get("file")
            for review in reviews
            if isinstance(review, dict)
            for decision in review.get("decisions", [])
            if isinstance(decision, dict)
            for option in decision.get("options", [])
            if isinstance(option, dict) and isinstance(option.get("file"), str)
        ]
        if len(files) >= 2 and sum(1 for path in files if path in text) >= 2:
            return key[len(_SHOWN) :]
    return None
