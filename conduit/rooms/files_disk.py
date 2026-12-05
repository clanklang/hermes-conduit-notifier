"""Coordinate room file disk usage, retention and incoming cleanup."""

from __future__ import annotations

import contextlib
import os
import shutil
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import room_identity
from .files_protocol import _FOLDER

# As uploads (dashboard/api/rooms.py ROOM_FILE_TOTAL_BYTES and ROOM_FILE_FREE_FLOOR_BYTES).
TOTAL_BYTES = 2 * 1024 * 1024 * 1024

FREE_FLOOR_BYTES = 1024 * 1024 * 1024

# As uploads (dashboard/api/rooms.py ROOM_FILE_RETENTION_S).
RETENTION_S = 30 * 24 * 3600

# Uploads (dashboard/api/rooms.py) and carried files check the disk and write under this one lock, in
# the root home's conduit folder, so they can't both pass the free floor and then fill it together. Pieces
# still arriving check it under this process's lock only: INCOMING_BYTES bounds what they can add.
LOCK_NAME = "room-files.lock"

# Chunks of a file that never finished go after this long.
INCOMING_TTL_S = 24 * 3600

ROOM_FILES = ("conduit", "room-files")

_disk_thread_lock = threading.Lock()


@contextmanager
def disk_lock(root: Any) -> Generator[None]:
    """The room files' disk lock of the installation whose root home is ``root``: this process's threads and
    the dashboard's uploads wait on it (LOCK_NAME)."""
    with _disk_thread_lock:
        lock = Path(root) / "conduit" / LOCK_NAME
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(lock, "a+b") as handle, room_identity._exclusive(handle):
            yield


def files_root(root: Any) -> Path:
    """Where this installation keeps room files: its root home's, where Conduit's uploads go."""
    return Path(root).joinpath(*ROOM_FILES)


def _held(directory: Path) -> int:
    total = 0
    for path in directory.glob("*/*"):
        with contextlib.suppress(OSError):
            total += path.lstat().st_size
    return total


def _room_for(root: Path, size: int, now: float) -> bool:
    """Whether a carried file of ``size`` fits, sweeping the room files as uploads do
    (dashboard/api/rooms.py _sweep_room_files), so a guest that never uploads ages them out too: folders past
    RETENTION_S go, then the oldest until the rest and this file fit TOTAL_BYTES. The disk keeps
    FREE_FLOOR_BYTES free."""
    folders = []
    for folder in root.iterdir():
        if folder.is_dir() and not folder.is_symlink() and _FOLDER.match(folder.name):
            with contextlib.suppress(OSError):
                folders.append((folder.stat().st_mtime, folder))
    kept = []
    for mtime, folder in sorted(folders):
        if now - mtime > RETENTION_S:
            shutil.rmtree(folder, ignore_errors=True)
        else:
            kept.append(folder)
    total = _held(root)
    while kept and total + size > TOTAL_BYTES:
        folder = kept.pop(0)
        held = _held_folder(folder)
        shutil.rmtree(folder, ignore_errors=True)
        # Counted as freed only once it's gone (a file held open on Windows stays).
        if not os.path.lexists(folder):
            total -= held
    return total + size <= TOTAL_BYTES and shutil.disk_usage(root).free - size >= FREE_FLOOR_BYTES


def _held_folder(folder: Path) -> int:
    total = 0
    for path in folder.iterdir():
        with contextlib.suppress(OSError):
            total += path.lstat().st_size
    return total


def _sweep(incoming: Path, now: float) -> None:
    """Chunks of files that never finished go after INCOMING_TTL_S."""
    try:
        for folder in incoming.iterdir():
            try:
                if now - folder.stat().st_mtime > INCOMING_TTL_S:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass
