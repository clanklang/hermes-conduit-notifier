"""Flush queued work updates."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType


def flush_wakes(runtime: ModuleType) -> None:
    """Sends every batched wake now (tests)."""
    with runtime._wake_lock:
        pending = list(runtime._wakes.items())
    for (home, coordinator), (_, timer) in pending:
        if timer is not None:
            timer.cancel()
        runtime._send_wake(Path(home), coordinator)
