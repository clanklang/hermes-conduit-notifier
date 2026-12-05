"""Persist linked room file transfer state."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import room_identity
from .files_protocol import VERSION

logger = logging.getLogger(__name__)

FILE_NAME = "files.json"

_thread_lock = threading.Lock()


def origin_of(root: Any, folder: str, name: str) -> str | None:
    """The Link whose home sent the room file kept here under ``folder``/``name``."""
    origin = Store(root).read().get("kept", {}).get(f"{folder}/{name}")
    origin = origin.get("link") if isinstance(origin, dict) else None
    return origin if isinstance(origin, str) else None


def _origin_at(origin: Any) -> float:
    at = origin.get("at") if isinstance(origin, dict) else None
    return at if isinstance(at, (int, float)) else float("-inf")


class Store:
    """``<root>/conduit-rooms/files.json``: ``out``, Link to ``<upload>/<name>`` to how its carrying stands."""

    def __init__(self, root: Any) -> None:
        self.directory = Path(root) / room_identity.DIRECTORY
        self.path = self.directory / FILE_NAME

    def read(self, *, strict: bool = False) -> dict[str, Any]:
        """What's kept; empty when there's nothing, or nothing readable. ``strict``: a file that's there but
        can't be read now (permissions, I/O) raises, so an update doesn't save over it."""
        try:
            state = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return _empty()
        except OSError:
            if strict:
                raise
            logger.warning("Linked Rooms couldn't read %s now", self.path)
            return _empty()
        except (ValueError, RecursionError):
            logger.warning(
                "Linked Rooms couldn't read %s; room files are carried again from the start",
                self.path,
            )
            return _empty()
        if (
            not isinstance(state, dict)
            or state.get("version") != VERSION
            or not isinstance(state.get("out"), dict)
        ):
            return _empty()
        return state

    @contextmanager
    def update(self) -> Generator[dict[str, Any]]:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{FILE_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            state = self.read(strict=True)
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        encoded = json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"
        descriptor, name = tempfile.mkstemp(
            prefix=f".{FILE_NAME}.", suffix=".tmp", dir=self.directory
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
            room_identity._sync_directory(self.directory)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.path.chmod(0o600)


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "out": {}}
