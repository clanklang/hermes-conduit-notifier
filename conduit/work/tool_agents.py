"""Track delegated workstream agents."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_store


def agent_started(runtime: ModuleType, child: Any, parent: Any, subagent_id: Any = "") -> None:
    """A chat started a delegate agent (subagent_start): one a workstream
    started is counted as its own, so its turn's end waits for it; one the
    Bot Chat started is counted for Bots Home."""
    if not (isinstance(child, str) and child and isinstance(parent, str) and parent):
        return
    home, work = runtime._workstream(parent)
    if home is None:
        return
    if work is None:
        if runtime.is_bot_chat(parent, home):
            with runtime._wake_lock:
                agents = runtime._bot_chat_agents.setdefault(str(home), set())
                if len(agents) < 512:
                    agents.add(child)
        return
    with runtime._wake_lock:
        if isinstance(subagent_id, str) and subagent_id:
            if len(runtime._agent_ids) > 1024:
                runtime._agent_ids.clear()  # ids only stop agents early; their ends are still counted
            runtime._agent_ids[child] = subagent_id
        if len(runtime._agents) > 512:
            # Never a held workstream's: it would read as finished while its agents run.
            for stale in [owner for owner in runtime._agents if owner not in runtime._held][:256]:
                del runtime._agents[stale]
        runtime._agents.setdefault((str(home), work.ref), set()).add(child)


def agent_stopped(runtime: ModuleType, child: Any, parent: Any = None) -> None:
    """A delegate agent ended (subagent_stop). When it was the last one a
    held workstream waited for, Hermes starts that workstream's next turn
    with their results, and its end settles the row; if none starts (their
    results weren't delivered), it settles with what it had said."""
    if not (isinstance(child, str) and child):
        return  # no agent named: none is known to have ended
    if _bot_chat_agent_stopped(runtime, child, parent):
        return
    key = None
    with runtime._wake_lock:
        runtime._agent_ids.pop(child, None)
        for owner, children in runtime._agents.items():
            if child in children:
                key = owner
                break
    if key is None and isinstance(parent, str) and parent:
        # Hermes may report the id the agent ended under, which a compaction
        # moved from the one it started with: one of its workstream's then.
        home, work = runtime._workstream(parent)
        if home is not None and work is not None:
            key = (str(home), work.ref)
    if key is None:
        return
    with runtime._wake_lock:
        children = runtime._agents.get(key)
        if not children:
            return
        if child in children:
            children.discard(child)
        else:
            children.pop()
        if children:
            return
        del runtime._agents[key]
        if key in runtime._stopped_agents:
            runtime._stopped_agents[key] = (
                runtime._stopped_agents[key][0],
                time.time(),
            )  # their results' turn may still come
        if key not in runtime._held:
            return
        timer = runtime.threading.Timer(runtime.HELD_SETTLE_S, runtime._settle_held, args=(key,))
        timer.daemon = True
        earlier = runtime._held_timers.pop(key, None)
        runtime._held_timers[key] = timer
    if earlier is not None:
        earlier.cancel()
    timer.start()


def _bot_chat_agent_stopped(runtime: ModuleType, child: str, parent: Any) -> bool:
    """A delegate agent a Bot Chat started ended: True when it was one."""
    with runtime._wake_lock:
        for agents in runtime._bot_chat_agents.values():
            if child in agents:
                agents.discard(child)
                return True
    if not (isinstance(parent, str) and parent) or runtime._workstream(parent)[1] is not None:
        return False
    home = runtime._home()
    # The id it ended under, which a compaction moved from the one it started with.
    if home is None or not runtime.is_bot_chat(parent, home):
        return False
    with runtime._wake_lock:
        agents = runtime._bot_chat_agents.get(str(home))
        if agents:
            agents.pop()
    return True


def bot_chat_agents(runtime: ModuleType, home: Path) -> int:
    """How many delegate agents the bot's Bot Chat started that still run."""
    with runtime._wake_lock:
        return len(runtime._bot_chat_agents.get(str(home)) or ())


def _with_agents(count: int) -> str:
    """The stop note's words for the background agents it stopped."""
    if count <= 0:
        return ""
    return ", and its background agent" if count == 1 else f", and its {count} background agents"


def _stop_agents(runtime: ModuleType, children: set[str]) -> int:
    """Stops the delegate agents a stopped workstream started, by their
    subagent ids (Hermes stops a chat's agents only with its running turn,
    and a waiting workstream's turn has ended). How many Hermes found."""
    with runtime._wake_lock:
        ids = [runtime._agent_ids[child] for child in children if child in runtime._agent_ids]
    if not ids:
        return 0
    try:  # agent/subagents/registry.py since Hermes 0.23.6, tools/delegate_tool_registry.py before
        from agent.subagents.registry import interrupt_subagent  # ty: ignore[import-not-found]
    except Exception:
        try:
            from tools.delegate_tool_registry import interrupt_subagent  # ty: ignore[import-not-found]
        except Exception:
            runtime.logger.debug(
                "conduit_push: Hermes can't stop delegate agents here", exc_info=True
            )
            return 0
    stopped = 0
    for subagent_id in ids:
        try:
            stopped += bool(interrupt_subagent(subagent_id))
        except Exception:
            runtime.logger.debug(
                "conduit_push: couldn't stop delegate agent %s", subagent_id, exc_info=True
            )
    return stopped


def _settle_held(runtime: ModuleType, key: tuple[str, str], again: bool = True) -> None:
    """No turn came for a held workstream after its last agent ended: it's
    done, with the reply its last turn gave."""
    began_key = runtime._began_key(Path(key[0]), key[1])
    with runtime._wake_lock:
        runtime._held_timers.pop(key, None)
        held = runtime._held.pop(key, None)
        # A turn of it runs (its start clears the hold, and may be doing so now): its end settles the row.
        if held is None or began_key in runtime._turn_began:
            return
    try:
        home = Path(key[0])
        store = work_store.Store(home)
        work = store.get(key[1])
        if work is None or work.status not in runtime._SETTLES:
            runtime._keep_held(home, key[1], None)
            return  # stopped or settled meanwhile

        def no_turn_began() -> bool:
            with runtime._wake_lock:
                return began_key not in runtime._turn_began

        # A results turn that began meanwhile brings the real result: the
        # stale "finished" line isn't queued ahead of it.
        runtime._settle(
            home,
            store,
            work,
            held[0],
            failed=False,
            interrupted=False,
            began=held[1],
            report_if=no_turn_began,
        )
        with runtime._wake_lock:
            # A newer turn may already be holding a reply of its own: that one stays on disk.
            newer = key in runtime._held
        if not newer:
            runtime._keep_held(home, key[1], None)
        with runtime._wake_lock:
            raced = began_key in runtime._turn_began
        if raced:
            # A turn began while this settled it: the row is that turn's again, so its end isn't skipped as
            # already settled and the coordinator hears what the agents brought.
            store.update(
                key[1],
                status="running",
                closed_at=0.0,
                resolved_by="",
                error="",
                only_if=("done", "ready"),
            )
    except Exception:
        runtime.logger.warning(
            "conduit_push: couldn't settle a workstream after its agents ended", exc_info=True
        )
        if not again:
            return
        # Once more, so a busy registry doesn't leave the row working with nothing left to settle it.
        retry = runtime.threading.Timer(
            runtime.HELD_SETTLE_S, runtime._settle_held, args=(key, False)
        )
        retry.daemon = True
        with runtime._wake_lock:
            if began_key in runtime._turn_began or key in runtime._held:
                return
            runtime._held[key] = held
            runtime._held_timers[key] = retry
        retry.start()


def awaited_agents(runtime: ModuleType, home: Path, ref: str) -> int:
    """How many delegate agents a workstream waits for: those it started
    that still run, once its own turn has ended."""
    with runtime._wake_lock:
        return (
            len(runtime._agents.get((str(home), ref)) or ())
            if (str(home), ref) in runtime._held
            else 0
        )
