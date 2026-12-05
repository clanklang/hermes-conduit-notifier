"""Enforce tool policy in Bot Chats and workstreams."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_store
from .handoff_text import _step_line
from .related_work import _from_call
from .shown_cards import SHOW


def _bridge_block(runtime: ModuleType, args: Any) -> str:
    """The refusal for a bridged call that names nothing readable: the JSON
    error when its calls are text that doesn't parse, so the model can fix
    it, with the short from_work form when it was a conduit_show."""
    from ... import pulse_tools  # ty: ignore[import-not-found]

    error = pulse_tools.unreadable_calls(args)
    if error is None:
        return runtime.BRIDGE_BLOCK
    message = runtime.BRIDGE_JSON_BLOCK.format(error=error)
    if SHOW in str(args.get("calls")):
        message += runtime.SHOW_FROM_WORK_HINT
    return message


def code_chat(runtime: ModuleType, session_id: Any, turn_id: Any, task_id: Any) -> tuple[Any, Any]:
    """The chat and turn a call is from: for one with no session id, those
    of the execute_code call running under its task, if there is one."""
    if (
        (isinstance(session_id, str) and session_id.strip())
        or not isinstance(task_id, str)
        or not task_id
    ):
        return session_id, turn_id
    with runtime._code_cells_lock:
        cell = runtime._code_cells.get(task_id)
        if not cell:
            return session_id, turn_id
        cell[3] = time.monotonic()  # kept while its script still calls tools
        return cell[0], cell[1]


def _code_began(runtime: ModuleType, session_id: Any, turn_id: Any, task_id: Any) -> None:
    if (
        not isinstance(session_id, str)
        or not session_id.strip()
        or not isinstance(task_id, str)
        or not task_id
    ):
        return
    now = time.monotonic()
    with runtime._code_cells_lock:
        for stale in [
            key
            for key, cell in runtime._code_cells.items()
            if now - cell[3] > runtime.CODE_CELL_KEEP_S
        ]:
            del runtime._code_cells[stale]
        cell = runtime._code_cells.get(task_id)
        if cell and cell[0] == session_id:
            cell[2] += 1
        else:
            runtime._code_cells[task_id] = [session_id, str(turn_id or ""), 1, now]


def _runs_code(runtime: ModuleType, tool_name: Any, args: Any) -> bool:
    if tool_name == runtime.CODE_TOOL:
        return True
    if tool_name != "tool_call":
        return False
    from ... import pulse_tools  # ty: ignore[import-not-found]

    return any(called == runtime.CODE_TOOL for called, _ in pulse_tools.called(args))


def code_ended(runtime: ModuleType, tool_name: Any, task_id: Any, args: Any = None) -> None:
    """An execute_code call ended (Hermes' post_tool_call): its script calls
    no more tools under its task."""
    if not isinstance(task_id, str) or not task_id or not _runs_code(runtime, tool_name, args):
        return
    with runtime._code_cells_lock:
        cell = runtime._code_cells.get(task_id)
        if cell:
            cell[2] -= 1
            if cell[2] <= 0:
                del runtime._code_cells[task_id]


def tool_block(
    runtime: ModuleType,
    session_id: Any,
    tool_name: Any,
    args: Any = None,
    turn_id: Any = None,
    task_id: Any = None,
    tool_call_id: Any = None,
) -> dict[str, str] | None:
    """``_tool_block`` for the chat the call is from. A call execute_code's
    script makes names no chat, so it's the execute_code call's, and takes
    its steps and its limits (notifier#784); any other call with no session
    id comes from an agent with no session, never a Bot Chat."""
    session_id, turn_id = code_chat(runtime, session_id, turn_id, task_id)
    block = _tool_block(runtime, session_id, tool_name, args, turn_id, tool_call_id)
    if block is None and _runs_code(runtime, tool_name, args):
        _code_began(runtime, session_id, turn_id, task_id)
    return block


def _tool_block(
    runtime: ModuleType,
    session_id: Any,
    tool_name: Any,
    args: Any = None,
    turn_id: Any = None,
    tool_call_id: Any = None,
) -> dict[str, str] | None:
    """The bot's policy for its Bot Chat: a block for a tool the coordinator
    doesn't run itself, else None. Strict runs only its own tools; quick
    (lookups) runs any other for the bot's quick_steps of a turn (``turn_id``,
    Hermes' id for the turn), delegate_task never; open runs everything but
    message_agent, which every setting runs only to a bot whose workstreams
    are off (``_to_bots_off``). Outside a coordinator it blocks only a workstream's
    message_agent (other bots are asked through the Bot Chat) and its memory
    (the coordinator keeps what it reports)."""
    runtime._last_take.taken = None
    name = str(tool_name or "")
    home = runtime._home()
    if home is None:
        return None
    mode = runtime.policy(home)
    # A fork of the Bot Chat (its review, /btw) runs under its id and is
    # held to the same policy; a subagent never reaches here.
    calls = [(name, args)]
    if name == "tool_call":
        from ... import pulse_tools  # ty: ignore[import-not-found]

        # Arguments text that won't parse: Hermes refuses the call anyway,
        # so it's refused here with the parser's words, before any check
        # reads it as no arguments (notifier#656).
        broken = pulse_tools.unreadable_arguments(args)
        if broken is not None:
            return {
                "action": "block",
                "message": pulse_tools.ARGUMENTS_BLOCK.format(where=broken[0], error=broken[1]),
            }
        calls = pulse_tools.called(args)
    names = [called for called, _ in calls]
    linked = _linked_worker_block(runtime, session_id, home, name, names)
    if linked is not None:
        return linked
    if name in runtime.REVIEW_TOOLS and runtime._in_fork():
        # Hermes' review of a turn keeps the bot's skills, as it does after
        # any chat's turn, and Hermes lets that fork run nothing else. It is
        # no step of the coordinator's turn, so it takes none of its budget.
        # After the Linked Room check: nothing from one is kept as a skill.
        return None
    if mode == "off":
        # Turning workstreams off doesn't stop one that's running, nor what it may not do.
        if name == "tool_call" and (not names or any(called in runtime.BRIDGE for called in names)):
            _, work, unreadable = runtime._lookup(session_id, home)
            # A call's job is held as any chat is.
            held = (work is not None and not _from_call(work)) or unreadable
            return {"action": "block", "message": _bridge_block(runtime, args)} if held else None
        return _workstream_block(
            runtime, session_id, home, names, {runtime.MEMORY, runtime.MESSAGE_AGENT}
        )
    # The memory provider's own tools (hindsight_retain, ...) are the bot's
    # memory, as ``memory`` is, under every setting (Eric 2026-11-04).
    own = runtime.STRICT | _memory_tools(runtime, home, names)

    def runs(called: str) -> bool:
        """Whether the coordinator runs it itself, before any budget."""
        return called in own or (mode == "open" and called != runtime.MESSAGE_AGENT)

    # Hermes runs bridged calls without asking this hook about each call again.
    if name == "tool_call" and (not names or any(called in runtime.BRIDGE for called in names)):
        titled = runtime._titled_bot_chat(session_id, home)
        if titled is True or (titled is None and work_store.exists(home)):
            return {"action": "block", "message": _bridge_block(runtime, args)}
        _, work, unreadable = runtime._lookup(session_id, home)
        held = (work is not None and not _from_call(work)) or unreadable
        return {"action": "block", "message": _bridge_block(runtime, args)} if held else None
    held = _workstream_block(runtime, session_id, home, names, {runtime.MEMORY})
    if held is not None:
        return held
    if all(runs(called) for called in names):
        return None  # allowed in any chat: which one this is doesn't matter
    # A call that still names no chat (tool_block names execute_code's) is
    # from an agent with no session, which a Bot Chat never is. Held as a
    # failed title read, every tool of that agent would be, for good
    # (notifier#784).
    titled = runtime._titled_bot_chat(session_id, home)
    if titled is False:
        # A workstream reaches other bots only through its coordinator,
        # whose asks carry the loop guard and the limits.
        if runtime.MESSAGE_AGENT in names:
            _, work, unreadable = runtime._lookup(session_id, home)
            if work is not None and not _from_call(work):
                return {"action": "block", "message": runtime.MESSAGE_AGENT_IN_WORKSTREAM}
            if unreadable:
                # It might be a workstream: held, as an unreadable title is.
                return {"action": "block", "message": runtime.CHECK_FAILED}
        return None
    steps = []
    for called, called_args in calls:
        if runs(called):
            continue
        if titled is None:
            # Which chat this is couldn't be read: it might be the
            # coordinator, so its limits hold for this call, as a room's do.
            # A bot that has never had work (on only by default) isn't held:
            # every chat of every bot would be, for a title read that failed.
            return (
                {"action": "block", "message": runtime.CHECK_FAILED}
                if work_store.exists(home)
                else None
            )
        if called == runtime.MESSAGE_AGENT:
            if runtime._to_bots_off(home, called_args):
                continue  # a plain bot's message: no step, as work_ask takes none
            return {"action": "block", "message": runtime.MESSAGE_AGENT_BLOCK}
        if mode != "lookups" or called in runtime.BACKGROUND:
            return {
                "action": "block",
                "message": runtime.POLICY_BLOCK.format(tool=called or "that tool"),
            }
        steps.append(called)
    if steps:
        did = [_step_line(called, called_args) for called, called_args in calls if called in steps]
        left = runtime._take_steps(
            session_id,
            turn_id,
            len(steps),
            runtime.quick_steps(home),
            did,
            call=str(tool_call_id or "") or name,
        )
        if left is not None:
            if len(steps) > 1 and left > 0:
                return {
                    "action": "block",
                    "message": runtime.STEP_BATCH_BLOCK.format(count=len(steps), left=left),
                }
            return {
                "action": "block",
                "message": runtime._hand_off(session_id, turn_id, steps[0] or "that tool"),
            }
    return None


def _memory_tools(runtime: ModuleType, home: Path, names: list[str]) -> frozenset:
    """Which of ``names`` are the profile's memory provider's own tools
    (``memory.provider``: hindsight's hindsight_retain and hindsight_recall,
    say), which Hermes routes to the provider rather than its tool registry.
    By the tools the provider declares, or failing that by its name as their
    prefix. Never raises: nothing when it can't tell."""
    if not names:
        return frozenset()
    provider, declared = _memory_provider(runtime, home)
    if not provider:
        return frozenset()
    prefix = provider.lower() + "_"
    return frozenset(name for name in names if name in declared or name.lower().startswith(prefix))


def _memory_provider(runtime: ModuleType, home: Path) -> tuple[str, frozenset]:
    """The profile's memory provider ("" for none or the built-in store)
    and the tools it declares, read again when config.yaml changes."""
    config = Path(home) / "config.yaml"
    try:
        stamp = config.stat().st_mtime
    except OSError:
        return "", frozenset()
    key = str(home)
    with runtime._memory_tool_lock:
        cached = runtime._memory_tool_cache.get(key)
    if cached is None or cached[0] != stamp:
        provider, declared = "", frozenset()
        try:
            from hermes_cli.config_effective import load_user_config_effective  # ty: ignore[import-not-found]

            memory = load_user_config_effective(config).get("memory")
            provider = str(memory.get("provider") or "").strip() if isinstance(memory, dict) else ""
        except Exception:
            runtime.logger.debug("conduit_push: couldn't read the memory provider", exc_info=True)
        if provider:
            try:
                from agent.memory_provider import is_core_memory_provider  # ty: ignore[import-not-found]

                if is_core_memory_provider(provider):
                    provider = ""
            except Exception:
                if provider.lower() in ("default", "builtin", "built-in", "none"):
                    provider = ""
        if provider:
            try:
                from plugins.memory import load_memory_provider  # ty: ignore[import-not-found]

                loaded = load_memory_provider(provider, register_skills=False)
                schemas = loaded.get_tool_schemas() if loaded is not None else []
                declared = frozenset(
                    str((schema.get("function") or schema).get("name") or "")
                    for schema in schemas or []
                    if isinstance(schema, dict)
                ) - {""}
            except Exception:
                runtime.logger.debug(
                    "conduit_push: couldn't read memory provider %s's tools",
                    provider,
                    exc_info=True,
                )
        cached = (stamp, provider, declared)
        with runtime._memory_tool_lock:
            runtime._memory_tool_cache[key] = cached
    return cached[1], cached[2]


def _linked_worker_block(
    runtime: ModuleType, session_id: Any, home: Path, name: str, names: list[str]
) -> dict[str, str] | None:
    """A Linked Room's workstream never saves to memory or skills, messages anyone, delegates or changes settings
    (LINKED_WORKER_NEVER), a bridged call naming nothing readable included."""
    bridged_blind = name == "tool_call" and (
        not names or any(called in runtime.BRIDGE for called in names)
    )
    if not (bridged_blind or runtime.LINKED_WORKER_NEVER.intersection(names)):
        return None
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    _, work, _ = runtime._lookup(session_id, home)
    if work is not None and (work.requested_by or {}).get("via") == "linked_room":
        return {"action": "block", "message": runtime.LINKED_WORKER_BLOCK}
    return None


def _workstream_block(
    runtime: ModuleType, session_id: Any, home: Path, names: list[str], kept: set[str]
) -> dict[str, str] | None:
    """What a workstream may not call itself, of ``kept``: the bot's memory
    (the coordinator remembers what it reports) and other bots (its
    coordinator asks them). Held when the registry can't be read, unless the
    chat is known to be the Bot Chat."""
    if not kept.intersection(names) or not isinstance(session_id, str) or not session_id.strip():
        return None
    _, work, unreadable = runtime._lookup(session_id, home)
    if work is not None and _from_call(work):
        return None  # a call's job keeps what any of the bot's chats may do (M5)
    if work is not None:
        return {
            "action": "block",
            "message": runtime.MEMORY_IN_WORKSTREAM
            if runtime.MEMORY in kept.intersection(names)
            else runtime.MESSAGE_AGENT_IN_WORKSTREAM,
        }
    if unreadable and runtime._titled_bot_chat(session_id, home) is not True:
        return {"action": "block", "message": runtime.CHECK_FAILED}
    return None
