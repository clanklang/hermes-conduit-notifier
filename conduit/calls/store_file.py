"""The calls store's JSON file: loading, the file lock, and atomic saves."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .store_limits import FILE_NAME
from .store_state import _encoded, _exclusive, _normalized

_thread_lock = threading.Lock()


class StoreFile:
    def __init__(
        self,
        home: Path,
        clock: Callable[[], float] = time.time,
        place_blocked: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock
        # Whether the user is at a place they don't want calls at, given the
        # settings (calls.py asks the location store; the dashboard never
        # decides calls, so it passes nothing).
        self.place_blocked = place_blocked

    def settings(self) -> dict[str, Any]:
        return dict(self._load()["settings"])

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the watches it couldn't read, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw, self.clock())

    @contextmanager
    def _locked(self) -> Generator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            # Most turn ends change nothing: no write then.
            after = _encoded(state)
            if after != before or not self.path.exists():
                self._save(after)

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        # Private from the first byte: it holds job titles and session ids.
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)
