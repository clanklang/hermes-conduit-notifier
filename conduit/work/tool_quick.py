"""Track quick turn budgets and hand off longer work."""

from __future__ import annotations

import json
import time
from types import ModuleType
from typing import Any

from . import work_store
from .handoff_text import _cut_keeping_lines, _hand_off_title, _model_title, _result_kept, _returned
from .related_work import _related
from .tool_defaults import QUICK_STEPS
from .tool_schemas import LINK_RULE


def note_turn_ask(runtime: ModuleType, session_id: Any, turn_id: Any, user_message: Any) -> None:
    """Keeps a turn's ask for the workstream its quick steps may hand on to.
    Hermes calls pre_llm_call once a turn, so each call starts a new one:
    the last turn's steps and hand-off aren't this one's, even when Hermes
    names no turn id (its key is the chat's alone) or the user sends the
    same words again."""
    if not isinstance(user_message, str) or not user_message.strip():
        return
    key = (str(session_id or ""), str(turn_id or ""))
    with runtime._steps_lock:
        runtime._asks.pop(key, None)
        runtime._did.pop(key, None)
        runtime._handed.pop(key, None)
        if not turn_id:
            runtime._steps.pop(key, None)
            runtime._ran.pop(key, None)
        if user_message.startswith("Work update from "):
            # The plugin's own turn (a workstream's report, another bot's ask),
            # not the user's: its rest is the bot's to route, never handed off.
            return
        runtime._asks[key] = user_message.strip()
        while len(runtime._asks) > runtime._STEP_TURNS:
            del runtime._asks[next(iter(runtime._asks))]


def _hand_off(runtime: ModuleType, session_id: Any, turn_id: Any, tool: str) -> str:
    """The step after a quick turn's budget: the plugin starts the workstream
    for the rest itself, once a turn, with the turn's ask and the steps it
    took, so the bot only has to say so. Where it can't (no ask kept, similar
    open work, the bot's running limit, Ask Me First), the bot is told to, as
    before, with why."""
    key = (str(session_id or ""), str(turn_id or ""))
    with runtime._steps_lock:
        ask = runtime._asks.get(key, "")
        handed = runtime._handed.get(key)
        did = [list(step) for step in runtime._did.get(key, ())]
    if handed is not None:
        return _handed_off(runtime, tool, *handed)
    if not ask:
        return runtime.STEP_BLOCK.format(tool=tool)
    # Whole steps only, and a tool_call batch's together, so every result
    # below has its steps above it. The "(and N more)" line has its room.
    lines, size, shown = [], 0, 0
    room = runtime.HANDOFF_STEPS_CHARS - len(runtime.HANDOFF_MORE.format(count=len(did))) - 1
    for n, step in enumerate(did, 1):
        if step[2] and size <= room:
            shown = n - 1  # everything before this call fits
        size += len(f"{n}. {step[0]}") + 1
        lines.append(f"{n}. {step[0]}")
    if size <= runtime.HANDOFF_STEPS_CHARS:
        shown = len(did)
    del lines[shown:]
    returned = _returned(did[:shown])
    if shown < len(did):
        lines.append(runtime.HANDOFF_MORE.format(count=len(did) - shown))
    steps = "\n".join(lines)
    title = _model_title(ask, steps) or _hand_off_title(ask)
    instructions = runtime.HANDOFF_INSTRUCTIONS.format(
        ask=_cut_keeping_lines(ask, runtime.HANDOFF_ASK_CHARS),
        did=steps or "- nothing",
        results=runtime.HANDOFF_RESULTS if returned else runtime.HANDOFF_NO_RESULTS,
        returned=runtime.HANDOFF_RETURNED.format(returned=returned) if returned else "",
    )
    try:
        home = runtime._home()
        # Open work like it is judged by the ask alone: the wrapper and the
        # steps' paths, the same in every hand-off, would match each other.
        alike = _related(work_store.Store(home), title, ask, "") if home is not None else []
        if alike:
            named = "; ".join(f"{work.ref} ({why})" for work, why in alike[:3])
            return runtime.STEP_BLOCK.format(tool=tool) + (
                f" (The plugin didn't start one for you: open work looks like this task: {named}.)"
            )
        answer = json.loads(
            runtime.handle(
                "work_start",
                {"title": title, "instructions": instructions, "new": True},
                session_id=session_id,
            )
        )
    except Exception:
        runtime.logger.warning(
            "conduit_push: couldn't hand a quick turn's rest to a workstream", exc_info=True
        )
        return runtime.STEP_BLOCK.format(tool=tool)
    ref = str(answer.get("ref") or "") if isinstance(answer, dict) else ""
    if not (isinstance(answer, dict) and answer.get("ok") and ref):
        note = str(answer.get("note") or "") if isinstance(answer, dict) else ""
        return runtime.STEP_BLOCK.format(tool=tool) + (
            f" (The plugin couldn't start it for you: {note})" if note else ""
        )
    shown = str(answer.get("title") or title)
    link = str(answer.get("link") or "")
    with runtime._steps_lock:
        if runtime._asks.get(key) != ask:
            # A new turn came in while it started: this hand-off is the last
            # turn's, and the new one's blocked calls mustn't be told it's theirs.
            return _handed_off(runtime, tool, ref, shown, link)
        runtime._handed[key] = (ref, shown, link)
        while len(runtime._handed) > runtime._STEP_TURNS:
            del runtime._handed[next(iter(runtime._handed))]
    return _handed_off(runtime, tool, ref, shown, link)


def _handed_off(runtime: ModuleType, tool: str, ref: str, title: str, link: str) -> str:
    """HANDED_OFF, with the workstream's link: the bot gives it as written,
    and Conduit draws the blocked step as the workstream's card ("Started
    W3: ..."), as it does a work_start the bot called itself, by the link."""
    text = runtime.HANDED_OFF.format(
        tool=tool, ref=ref, title=title, link=f", with its link: {link}" if link else ""
    )
    return text + " " + LINK_RULE if link else text


def _take_steps(
    runtime: ModuleType,
    session_id: Any,
    turn_id: Any,
    count: int,
    most: int = QUICK_STEPS,
    did: list[str] | None = None,
    call: str = "",
) -> int | None:
    """Counts ``count`` more steps in the Bot Chat's turn if its budget
    holds them (``most``, the bot's setting, and QUICK_STEP_S each of running
    time) and answers None; else takes none and answers how many steps are
    left (0 once its time is up): the rest is a workstream's. The time is
    what the steps before took to run, from each one's start here to
    ``step_ran``, so the model's thinking between them takes none; a step
    that never reports its end (a Hermes with no post_tool_call) keeps the
    clock running from its start, as it ran before. ``call`` names this
    call for ``step_ran``. A Hermes that names no turn gets a fresh budget
    once that time has passed since its first step, so its next turn isn't
    charged for the last one's steps."""
    seconds = most * runtime.QUICK_STEP_S
    key = (str(session_id or ""), str(turn_id or ""))
    now = time.monotonic()
    with runtime._steps_lock:
        for stale in [
            key for key, (first, _) in runtime._steps.items() if now - first > runtime._STEP_KEEP_S
        ]:
            del runtime._steps[stale]
        first, taken = runtime._steps.get(key, (now, 0))
        if not taken or (not turn_id and now - first > seconds):
            first, taken = now, 0  # the clock starts at a step that runs
            runtime._ran.pop(key, None)
        ran: list[Any] = runtime._ran.get(key) or [0.0, now, [], 0.0]
        if taken and ran[0] + (now - ran[1] if ran[2] else 0.0) > seconds:
            return 0
        if taken + count > most:
            return max(most - taken, 0)
        runtime._steps[key] = (first, taken + count)
        if not taken:
            # A fresh budget is a new turn (one Hermes names no id for
            # shares its key): what the last one did and handed on is over.
            runtime._did.pop(key, None)
            runtime._handed.pop(key, None)
        steps = runtime._did.setdefault(key, [])
        if not ran[2]:
            ran[1] = now
        rows = [[line, "", 0] for line in did or ()]
        if rows:
            rows[0][2] = len(rows)
        running = [call, rows]
        ran[2].append(running)
        runtime._ran[key] = ran
        steps.extend(rows)
        while len(runtime._steps) > runtime._STEP_TURNS:
            del runtime._steps[next(iter(runtime._steps))]
        for kept in [kept for kept in runtime._did if kept not in runtime._steps]:
            del runtime._did[kept]
        for kept in [kept for kept in runtime._ran if kept not in runtime._steps]:
            del runtime._ran[kept]
    runtime._last_take.taken = (key, count, running)
    return None


def step_ran(
    runtime: ModuleType,
    session_id: Any,
    turn_id: Any,
    tool_name: Any,
    tool_call_id: Any = None,
    result: Any = None,
) -> None:
    """A quick turn's step ended (Hermes' post_tool_call): its running time
    stops counting against the turn's budget, and what it returned is kept
    for the workstream the turn may hand on to. A call that took no step
    (the bot's own tools, another chat's) is none of this."""
    key = (str(session_id or ""), str(turn_id or ""))
    now = time.monotonic()
    with runtime._steps_lock:
        ran = runtime._ran.get(key)
        if not ran or not ran[2]:
            return
        calls = [str(tool_call_id or ""), str(tool_name or "")]
        at = next(
            (n for call in calls if call for n, running in enumerate(ran[2]) if running[0] == call),
            None,
        )
        if at is None:
            return
        _, rows = ran[2].pop(at)
        ran[3] = now
        if not ran[2]:
            ran[0] += max(now - ran[1], 0.0)
        if result is not None and rows:
            # A tool_call batch's answer holds all of its calls': kept with
            # its first, for them all.
            rows[0][1] = _result_kept(result)


def give_back_steps(runtime: ModuleType) -> None:
    """Hands back the steps this thread's last tool_block took, for a call a
    later rule (the screen lock) refused: a call that never ran takes none."""
    took, runtime._last_take.taken = getattr(runtime._last_take, "taken", None), None
    if took is None:
        return
    key, count, running = took
    with runtime._steps_lock:
        if key in runtime._steps:
            first, taken = runtime._steps[key]
            runtime._steps[key] = (first, max(taken - count, 0))
        # Nor does it run, nor is it among the steps a hand-off says already
        # ran: this take's own entry and rows, whatever else was taken or
        # handed back since.
        ran = runtime._ran.get(key)
        if ran and any(other is running for other in ran[2]):
            ran[2][:] = [other for other in ran[2] if other is not running]
            if not ran[2]:
                # The ones that ran beside it did run: their time, to the last one's end.
                ran[0] += max(ran[3] - ran[1], 0.0)
        did = runtime._did.get(key)
        if did:
            did[:] = [row for row in did if not any(row is own for own in running[1])]
