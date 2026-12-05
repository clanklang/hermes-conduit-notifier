"""Flush queued work updates."""

from __future__ import annotations

import os
from pathlib import Path
from types import ModuleType
from typing import Any


def flush_wakes(runtime: ModuleType) -> None:
    """Sends every batched wake now (tests)."""
    with runtime._wake_lock:
        pending = list(runtime._wakes.items())
    for (home, coordinator), (_, timer) in pending:
        if timer is not None:
            timer.cancel()
        runtime._send_wake(Path(home), coordinator)


def _hosted_elsewhere(runtime: ModuleType, host: Any) -> bool:
    """Whether a workstream's or a pending send's host (``_host_stamp``) is another Hermes process
    that's still running: the dashboard, while a gateway or a TUI on the same
    home restarts. That process runs the work, so a restart elsewhere never
    takes it for stopped, continues it or resends to it (notifier#744). A host
    whose start time doesn't match the process now under its pid counts as
    gone. One stamped without a start time (psutil unreadable) counts as
    running while its pid is: a reused pid then holds its recovery until that
    process exits, the safer side of taking live work for stopped."""
    pid_text, _, started = str(host or "").partition(":")
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    if pid <= 0 or pid == os.getpid() or not runtime.screen_lock._pid_alive(pid):
        return False
    if not started:
        return True
    try:
        import psutil

        return abs(float(psutil.Process(pid).create_time()) - float(started)) < 0.01
    except ImportError:
        return True
    except Exception:
        return False


def stop(runtime: ModuleType) -> None:
    """The plugin unloads: batched wakes are dropped with their timers
    rather than sent through a plugin on its way out. The Bot Chat's next
    turn still hears of the work, from the digest."""
    # An unloaded copy isn't the bot's any more (copy_for), and its entry
    # would keep this load's modules alive after Hermes drops them (#1262).
    if runtime._pinned_home is not None:
        copies = runtime._copies()
        if getattr(copies.get(str(runtime._pinned_home)), "__dict__", None) is runtime.__dict__:
            del copies[str(runtime._pinned_home)]
    with runtime._wait_lock:
        runtime._wait_unpushed.clear()
        runtime._wait_tokens.clear()
        runtime._wait_pushed.clear()
        runtime._wait_wakes.clear()
        runtime._wait_turns.clear()
    with runtime._not_work_lock:
        # A reload starts from the registry again (#964's review).
        runtime._not_work.clear()
        runtime._not_compacted.clear()
    runtime.work_coord.forget_open_questions()
    with runtime._wake_lock:
        pending = list(runtime._wakes.values())
        runtime._wakes.clear()
        runtime._wake_held.clear()
        checks = list(runtime._call_checks.values())
        runtime._call_checks.clear()
        grace = list(runtime._call_grace)
        runtime._call_grace.clear()
        runtime._call_held.clear()
        runtime._wake_asks.clear()
        runtime._wake_answers.clear()
        runtime._wake_tells.clear()
        runtime._wake_items.clear()
        runtime._load_verdicts.clear()
        runtime._finished.clear()
        runtime._unjournaled.clear()
        runtime._turn_began.clear()
        runtime._turn_gateways.clear()
        runtime._replies.clear()
        runtime._redirecting.clear()
        runtime._agents.clear()
        runtime._bot_chat_agents.clear()
        runtime._agent_ids.clear()
        runtime._held.clear()
        runtime._stopped_agents.clear()
        held_timers = list(runtime._held_timers.values())
        runtime._held_timers.clear()
        runtime._screen_watchers.clear()
        runtime._screen_generation[0] += 1
    with runtime._ask_lock:
        runtime._ask_generation[0] += 1
        runtime._ask_watchers.clear()
        runtime._acted.clear()
        runtime._asks_done.clear()
    with runtime._linked_lock:
        runtime._linked_framed.clear()
        runtime._linked_replied.clear()
    for _, timer in pending:
        if timer is not None:
            timer.cancel()
    for timer in checks:
        if timer is not None:
            timer.cancel()
    for timer in grace:
        timer.cancel()
    for timer in held_timers:
        timer.cancel()
    runtime.work_watch.stop()
    # Last, and guarded: an import that failed on the way out would otherwise
    # skip the wakes and timers above (#999's review, issue 1000).
    try:
        from ... import clarify_loop  # ty: ignore[import-not-found]

        clarify_loop.forget_sources()
    except Exception:
        runtime.logger.debug(
            "conduit_push: couldn't forget the question sources on unload", exc_info=True
        )
