"""Detect Hermes shutdown and schedule startup recovery."""

from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_store
from .step_journal import _retire_auto_continue


def _is_shutting_down(runtime: ModuleType) -> bool:
    return (
        runtime._shutting_down.is_set()
        or any(
            getattr(sys.modules.get(name), runtime._SHUTDOWN_MARK, False) is True
            for name in runtime._SHUTDOWN_MODULES
        )
        or any(_gateway_stopping(runtime, gateway) for gateway in runtime._gateways)
    )


def _gateway_stopping(runtime: ModuleType, gateway: Any) -> bool:
    return getattr(gateway, runtime._GATEWAY_STOP, None) is not None


def _watch_gateway(runtime: ModuleType) -> bool:
    """True when the gateway running this process's chats can say it's
    stopping."""
    gateway = getattr(
        sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None
    )  # as gateway_chats.runner()
    if gateway is None or not hasattr(gateway, runtime._GATEWAY_STOP):
        return False
    # Only the runner serving now: one an in-process restart replaced may
    # have stopped, and would take every later stop for a restart.
    runtime._gateways[:] = [gateway]
    return True


def _watch_shutdown(runtime: ModuleType) -> bool:
    """Hermes interrupts every running turn on its way out, and those turns
    end as interrupted, as a user's stop does. turn_finished leaves them for
    the next process's sweep once it can tell. In the dashboard, Hermes' turn
    stopper (on SIGTERM, and again at exit) is wrapped to say so first; where
    the gateway's listener runs here, the gateway's own stop says so. True
    once the host running workstreams here is watched: both of the stopper's
    paths, or the gateway."""
    tui = _watch_tui_stopper(runtime)
    gateway = _watch_gateway(runtime)
    watched = gateway if runtime._on_gateway() else tui
    # On Conduit's plugin page too (the capabilities route's `degraded`),
    # until a later turn finds it. Both callers ask once the session host is
    # up, when the stopper is there if this Hermes has it where we look.
    (runtime.degraded.clear if watched else runtime.degraded.note)(
        runtime.degraded.WORKSTREAM_RECOVERY
    )
    return watched


def _on_gateway() -> bool:
    """Whether workstreams here are the gateway's session authority's turns."""
    return work_broker.on_authority(work_broker.server())


def _watch_tui_stopper(runtime: ModuleType) -> bool:
    watched = True
    for name in runtime._SHUTDOWN_MODULES:
        module = sys.modules.get(name)
        original = getattr(module, runtime._SHUTDOWN_HOOK, None) if module is not None else None
        if not callable(original):
            watched = (
                False  # not loaded yet, or Hermes moved it: checked again on each workstream turn
            )
            continue
        if getattr(original, "_conduit_watch", False):
            continue

        def stopping(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            runtime._shutting_down.set()
            for marked in runtime._SHUTDOWN_MODULES:
                with contextlib.suppress(Exception):
                    setattr(sys.modules[marked], runtime._SHUTDOWN_MARK, True)
            return _original(*args, **kwargs)

        stopping._conduit_watch = True  # ty: ignore[missing-attribute]
        setattr(module, runtime._SHUTDOWN_HOOK, stopping)
    return watched


def start_recovery(runtime: ModuleType, home: Path | None = None) -> None:
    """After a restart nothing may call the bot's tools for a while, so a
    bot whose workstreams are on sweeps once the session host is up,
    rather than waiting for its Bot Chat's next turn."""
    home = home or runtime._home()
    if home is None or not work_store.exists(home):
        return
    # Now, before a client can reopen a chat: Hermes re-runs a crash-killed
    # turn on its resume, which could come before the sweep below. Whatever
    # the policy: turning workstreams off doesn't stop one that's running.
    try:
        for work in work_store.Store(home).list(active_only=True, limit=1000):
            if work.status in runtime._RUNNING_STATES and work.session_id:
                verdict = _retire_auto_continue(home, work.session_id)
                if verdict in ("unsure", "failed", "held"):
                    with runtime._wake_lock:
                        runtime._load_verdicts[(str(home), work.session_id)] = verdict
    except Exception:
        runtime.logger.debug(
            "conduit_push: couldn't retire workstream turn markers at load", exc_info=True
        )

    def run() -> None:
        deadline = time.monotonic() + runtime.RECOVERY_WAIT_S
        while work_broker.server() is None:
            if time.monotonic() > deadline:
                return
            time.sleep(runtime.RECOVERY_POLL_S)
        # Whatever the policy: turning workstreams off doesn't stop one that's running.
        if not runtime._watch_shutdown():
            runtime.logger.warning(
                "conduit_push: Hermes' turn stopper (or the gateway's stop) wasn't found, so a "
                "workstream a clean restart stops is left interrupted rather than recovered"
            )
        # A room's asks still waiting for the owner are watched again whatever the policy (Ask me first needs no
        # workstreams, and a Run work ask kept before they were turned off still hears its answer), once the
        # session host is up, so a yes can start what it asks.
        try:
            if any(
                row["kind"] in ("room_ask", "share_ask")
                for row in work_store.Store(home).outbox_pending()
            ):
                runtime._watch_asks(home)
        except Exception:
            runtime.logger.debug("conduit_push: couldn't read the room asks at load", exc_info=True)
        if runtime.policy(home) == "off":
            return
        try:
            runtime._sweep(home, work_store.Store(home))
        except Exception:
            runtime.logger.warning(
                "conduit_push: the work sweep after a restart failed", exc_info=True
            )

    runtime.threading.Thread(target=run, name="conduit-work-recovery", daemon=True).start()
