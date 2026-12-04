"""Plugin worker startup, Hermes guard ledger, and unload teardown."""

from __future__ import annotations

import time
from typing import Any

INSTALL_GUARDS: tuple[str, ...] = (
    "room_memory",
    "room_planner",
    "room_cutoff",
    "room_wakeups",
    "room_cleanup",
    "review_notices",
    "cron_bot_chat",
    "compaction_skip",
    "hidden_silence",
    "helper_holds",
    "helper_routes",
    "cron_recovery_scope",
    "forks",
    "bot_chat_desktop",
    "memory_scan",
)

UNLOAD_GUARDS_BEFORE_ROOM_RULES: tuple[str, ...] = (
    "room_memory",
    "room_planner",
    "room_cutoff",
    "room_wakeups",
    "room_cleanup",
    "cron_bot_chat",
    "compaction_skip",
    "hidden_silence",
    "helper_holds",
    "helper_routes",
    "cron_recovery_scope",
)

UNLOAD_GUARDS_AFTER_ROOM_RULES: tuple[str, ...] = (
    "review_notices",
    "forks",
    "bot_chat_desktop",
    "browser_look",
    "memory_scan",
)


def start_workers(runtime: Any) -> None:
    runtime.client.start()
    runtime.calls.start()
    runtime.live_activity.reporter.start()
    # A chat's step follows its turn through a mid-turn compaction.
    runtime.live_steps.lineage = runtime.live_activity.compacted_from


def install_guards(runtime: Any) -> None:
    for name in INSTALL_GUARDS:
        getattr(runtime, name).install()


def unload(runtime: Any) -> None:
    with runtime._pending_lock:
        held = list(runtime._pending_ready.values())
        runtime._pending_ready.clear()
        unnamed = list(runtime._unnamed_ends.values())
        runtime._unnamed_ends.clear()
    for _ready, _send, timer, _home in held:
        runtime._cancel(timer)
    for _token, timer, _home in unnamed:
        runtime._cancel(timer)
    runtime.calls.stop()
    runtime.pulse.stop()
    runtime.work_tool.stop()
    runtime.bot_chat_adopt.stop()
    for name in UNLOAD_GUARDS_BEFORE_ROOM_RULES:
        getattr(runtime, name).uninstall()
    runtime.room_rules.forget()
    for name in UNLOAD_GUARDS_AFTER_ROOM_RULES:
        getattr(runtime, name).uninstall()
    deadline = time.monotonic() + 1.0
    runtime.live_activity.reporter.stop(timeout=max(0.0, deadline - time.monotonic()))
    runtime._quietly(runtime.live_steps.forget)
    runtime.client.stop(timeout=max(0.0, deadline - time.monotonic()))
