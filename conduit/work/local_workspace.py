"""Resolve and read files on the local workspace."""

from __future__ import annotations

import os
import stat as stat_module
import time
from collections.abc import Callable
from typing import Any

from . import local_writes
from .workspace_paths import (
    HIDDEN_DIRS,
    MAX_ENTRIES,
    RECENT_LIMIT,
    SEARCH_MAX_FILE_BYTES,
    SEARCH_MAX_FILES,
    SEARCH_MAX_MATCHES_PER_FILE,
    SEARCH_MAX_RESULTS,
    SEARCH_TIME_S,
    WorkspaceError,
    _path_text,
    _snippet,
    check_name,
    default_sensitive,
)


class LocalWorkspace:
    """Files on this host. ``resolve`` turns a path the agent sees into this
    host's path (a Docker profile's container paths to their mount)."""

    def __init__(
        self,
        resolve: Callable[[str], str] = lambda raw: raw,
        sensitive: Callable[[str], bool] = default_sensitive,
        clock: Callable[[], float] = time.monotonic,
        boundary: str | None = None,
    ) -> None:
        self._resolve = resolve
        self._sensitive = sensitive
        self._clock = clock
        # A hosted or locked install's one folder: no root may leave it.
        self._boundary = os.path.realpath(boundary) if boundary else None

    # Paths

    def _host(self, raw: Any) -> str:
        text = _path_text(raw)
        if text.startswith("~"):
            text = os.path.expanduser(text)
        host = str(self._resolve(text))
        if not os.path.isabs(host):
            raise WorkspaceError(400, "Paths must be absolute")
        return os.path.normpath(host)

    def root(self, raw: Any) -> str:
        host = self._host(raw)
        real = os.path.realpath(host)
        if self._boundary is not None and not self._inside(self._boundary, real):
            raise WorkspaceError(403, "That's outside the folder this Hermes keeps files in")
        if not os.path.isdir(real):
            raise WorkspaceError(404, "This folder is no longer there")
        return real

    def _inside(self, root: str, real: str) -> bool:
        return real == root or real.startswith(root.rstrip(os.sep) + os.sep)

    def _existing(self, root: str, raw: Any) -> str:
        """An existing path under ``root``, its symlinks followed."""
        host = self._host(raw)
        real = os.path.realpath(host)
        if not self._inside(root, real):
            raise WorkspaceError(403, "That's outside this workspace")
        # Refused before it's looked for: a 404 would say a secret file isn't there.
        if self._sensitive(real) or self._sensitive(host):
            raise WorkspaceError(403, "Conduit doesn't open files that hold keys or passwords")
        if not os.path.lexists(real):
            raise WorkspaceError(404, "That file is no longer there")
        return real

    def _new(self, root: str, folder: Any, name: Any) -> str:
        """Where a new entry ``name`` goes in ``folder``, which must exist under ``root``."""
        parent = self._existing(root, folder)
        if not os.path.isdir(parent):
            raise WorkspaceError(400, "That's not a folder")
        target = os.path.join(parent, check_name(name))
        if self._sensitive(target):
            raise WorkspaceError(403, "Conduit doesn't create files that hold keys or passwords")
        return target

    def _entry(
        self, path: str, name: str | None = None, root: str | None = None
    ) -> dict[str, Any] | None:
        """``path``'s row. Under ``root``, a link that leads out of it shows
        as the link itself: nothing about where it leads."""
        try:
            if (
                root is not None
                and os.path.islink(path)
                and not self._inside(root, os.path.realpath(path))
            ):
                raise OSError("leads outside")
            st = os.stat(path)
        except OSError:
            try:
                st = os.lstat(path)
            except OSError:
                return None
        is_dir = stat_module.S_ISDIR(st.st_mode)
        return {
            "name": name or os.path.basename(path),
            "path": path,
            "isDirectory": is_dir,
            "size": None if is_dir else st.st_size,
            "mtime": st.st_mtime,
        }

    # Reading

    def list_dir(self, root_raw: Any, path_raw: Any) -> dict[str, Any]:
        root = self.root(root_raw)
        folder = self._existing(root, path_raw)
        if not os.path.isdir(folder):
            raise WorkspaceError(400, "That's not a folder")
        entries: list[dict[str, Any]] = []
        truncated = False
        try:
            with os.scandir(folder) as scan:
                for item in scan:
                    if item.name in HIDDEN_DIRS or self._sensitive(item.path):
                        continue
                    # A link under an innocent name to a secret stays out too.
                    if item.is_symlink() and self._sensitive(os.path.realpath(item.path)):
                        continue
                    if len(entries) >= MAX_ENTRIES:
                        truncated = True
                        break
                    entry = self._entry(item.path, item.name, root)
                    if entry is not None:
                        entries.append(entry)
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't read this folder") from None
        except OSError as exc:
            raise WorkspaceError(
                500, f"Couldn't read this folder ({exc.strerror or 'error'})"
            ) from exc
        entries.sort(key=lambda item: (not item["isDirectory"], item["name"].lower(), item["name"]))
        return {"path": folder, "root": root, "entries": entries, "truncated": truncated}

    def _walk(self, root: str, deadline: float):
        """Every file under ``root`` (hidden folders and sensitive files left
        out), until the file budget or the deadline. Yields (path, name, stat)."""
        seen = 0
        stack = [root]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as scan:
                    items = list(scan)
            except OSError:
                continue
            for item in items:
                if self._clock() > deadline or seen >= SEARCH_MAX_FILES:
                    raise _Budget()
                if item.name in HIDDEN_DIRS or self._sensitive(item.path):
                    continue
                try:
                    if item.is_dir(follow_symlinks=False):
                        stack.append(item.path)
                        yield item.path, item.name, None
                        continue
                    if not item.is_file(follow_symlinks=False):
                        continue
                    st = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                seen += 1
                yield item.path, item.name, st

    def search(self, root_raw: Any, query: Any, contents: bool) -> dict[str, Any]:
        root = self.root(root_raw)
        needle = str(query or "").strip()
        if not needle:
            return {"root": root, "names": [], "matches": [], "truncated": False}
        if len(needle) > 200:
            raise WorkspaceError(400, "That search is too long")
        lowered = needle.lower()
        deadline = self._clock() + SEARCH_TIME_S
        names: list[dict[str, Any]] = []
        matches: list[dict[str, Any]] = []
        truncated = False
        try:
            for path, name, st in self._walk(root, deadline):
                if lowered in name.lower():
                    if len(names) >= SEARCH_MAX_RESULTS:
                        truncated = True
                    else:
                        entry = self._entry(path, name)
                        if entry is not None:
                            names.append(entry)
                if not contents or st is None or st.st_size > SEARCH_MAX_FILE_BYTES:
                    continue
                if len(matches) >= SEARCH_MAX_RESULTS:
                    truncated = True
                    if len(names) >= SEARCH_MAX_RESULTS:
                        break
                    continue
                found = _search_file(path, lowered)
                if found:
                    matches.append(
                        {"path": path, "name": name, "mtime": st.st_mtime, "lines": found}
                    )
        except _Budget:
            truncated = True
        return {"root": root, "names": names, "matches": matches, "truncated": truncated}

    def recent(self, root_raw: Any, limit: int = RECENT_LIMIT) -> dict[str, Any]:
        root = self.root(root_raw)
        deadline = self._clock() + SEARCH_TIME_S
        files: list[dict[str, Any]] = []
        truncated = False
        try:
            for path, name, st in self._walk(root, deadline):
                if st is not None:
                    files.append(
                        {
                            "name": name,
                            "path": path,
                            "isDirectory": False,
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                        }
                    )
        except _Budget:
            truncated = True
        files.sort(key=lambda item: item["mtime"], reverse=True)
        return {
            "root": root,
            "entries": files[: max(1, min(limit, RECENT_LIMIT))],
            "truncated": truncated,
        }

    mkdir = local_writes.mkdir
    new_file = local_writes.new_file
    save = local_writes.save
    move = local_writes.move
    _move_across = local_writes._move_across
    duplicate = local_writes.duplicate
    delete = local_writes.delete
    upload = local_writes.upload


class _Budget(Exception):
    """The walk ran out of its file or time budget."""


def _search_file(path: str, lowered: str) -> list[dict[str, Any]]:
    """Lines of a text file holding ``lowered``, case-insensitively."""
    try:
        # Never through a link swapped in since the walk passed it.
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as handle:
            data = handle.read(SEARCH_MAX_FILE_BYTES + 1)
    except OSError:
        return []
    if b"\x00" in data[:4096]:
        return []
    text = data.decode("utf-8", errors="replace")
    if lowered not in text.lower():
        return []
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        at = line.lower().find(lowered)
        if at >= 0:
            found.append({"line": number, **_snippet(line, at, len(lowered))})
            if len(found) >= SEARCH_MAX_MATCHES_PER_FILE:
                break
    return found
