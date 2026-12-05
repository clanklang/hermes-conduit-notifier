"""Resolve and read workspace files through the profile's SSH adapter."""

from __future__ import annotations

import base64
import binascii
import posixpath
import shlex
from collections.abc import Callable
from typing import Any, cast

from . import ssh_writes
from .ssh_protocol import _ERROR, _STAT
from .workspace_paths import (
    _SENSITIVE_DIRS,
    _SENSITIVE_FILES,
    HIDDEN_DIRS,
    MAX_ENTRIES,
    RECENT_LIMIT,
    SEARCH_MAX_FILES,
    SEARCH_MAX_MATCHES_PER_FILE,
    SEARCH_MAX_OUTPUT_BYTES,
    SEARCH_MAX_RESULTS,
    SEARCH_TIME_S,
    SSH_FOLDER_CHECK_TIMEOUT_S,
    SSH_STEP_TIMEOUT_S,
    WorkspaceError,
    _any_case,
    _path_text,
    _snippet,
    default_sensitive,
)


class SshWorkspace:
    """An SSH profile's workspace, through Hermes' SSH adapter (``fs``): its
    path rules and its connection, with the operations it lacks in shell."""

    def __init__(self, fs: Any, sensitive: Callable[[str], bool] = default_sensitive) -> None:
        self._fs = fs
        self._sensitive = sensitive

    def _norm(self, raw: Any) -> str:
        text = _path_text(raw)
        try:
            return self._fs._normalize(text)
        except Exception as exc:  # the adapter's own refusal
            raise WorkspaceError(400, str(exc) or "Invalid path") from exc

    def _run(self, script: str, timeout: int | None = None, stdin: str | None = None) -> list[str]:
        # Always bounded: a wedged host never keeps a worker thread.
        result = self._fs._execute(script, stdin_data=stdin, timeout=timeout or SSH_STEP_TIMEOUT_S)
        output: str = result.get("output", "") or ""
        for line in output.splitlines():
            if line.startswith(_ERROR):
                code = line[len(_ERROR) :].strip()
                raise WorkspaceError(
                    *{
                        "ENOENT": (404, "That file is no longer there"),
                        "EEXIST": (409, "Something with that name is already there"),
                        "ENOTDIR": (400, "That's not a folder"),
                        "EISDIR": (400, "Only files can be edited"),
                        "EACCES": (403, "Hermes can't do that here"),
                        "EOUTSIDE": (403, "That's outside this workspace"),
                        "ESTALE": (409, "This file changed since you opened it"),
                        "EINTO": (400, "A folder can't be copied into itself"),
                    }.get(code, (500, "The SSH workspace couldn't do that"))
                )
        if result.get("returncode") not in (0, None):
            raise WorkspaceError(502, "The SSH workspace request failed")
        return cast(list[str], output.splitlines())

    def _inside(self, root: str, path: str) -> bool:
        return path == root or path.startswith(root.rstrip("/") + "/")

    def root(self, raw: Any) -> str:
        path = self._norm(raw)
        lines = self._run(
            f"p={shlex.quote(path)}\n"
            f'[ -d "$p" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
            'cd "$p" && pwd -P'
        )
        real = next((line for line in lines if line.startswith("/")), path)
        return posixpath.normpath(real)

    def is_folder(self, raw: Any) -> bool:
        """Whether ``raw`` is a folder on the SSH machine (a reply's link,
        desktop issue 686): one bounded step, no root to check against."""
        path = self._norm(raw)
        lines = self._run(
            f"[ -d {shlex.quote(path)} ] && echo folder || echo other",
            timeout=SSH_FOLDER_CHECK_TIMEOUT_S,
        )
        return "folder" in lines

    def _check(self, root: str, raw: Any, resolve: bool = True) -> str:
        path = self._norm(raw)
        if not self._inside(root, path):
            # Its real path may still be inside: a root reached through a link.
            parent = self._real_parent(path)
            path = posixpath.join(parent, posixpath.basename(path))
            if not self._inside(root, path):
                raise WorkspaceError(403, "That's outside this workspace")
        if self._sensitive(path) or (resolve and self._sensitive(self._resolved(root, path))):
            raise WorkspaceError(403, "Conduit doesn't open files that hold keys or passwords")
        return path

    def _resolved(self, root: str, path: str) -> str:
        """Where ``path`` really is: a link's target, or the real folder it
        sits in, so a link under an innocent name to a secret is refused."""
        lines = self._run(
            self._guard(root) + f"p={shlex.quote(path)}; r=\n"
            'if [ -L "$p" ] || [ -d "$p" ]; then follows "$p" >/dev/null 2>&1;'
            ' else d=$(cd "$(dirname -- "$p")" 2>/dev/null && pwd -P) && r="$d/$(basename -- "$p")"; fi\n'
            "printf '%s' \"$r\" | base64 | tr -d '\\r\\n'; echo"
        )
        try:
            return base64.b64decode("".join(lines).strip(), validate=True).decode(
                "utf-8", errors="replace"
            )
        except (ValueError, binascii.Error):
            return ""

    def _real_parent(self, path: str) -> str:
        lines = self._run(
            f"cd {shlex.quote(posixpath.dirname(path))} 2>/dev/null && pwd -P || "
            f"echo {_ERROR}ENOENT"
        )
        return posixpath.normpath(next((line for line in lines if line.startswith("/")), "/"))

    def _guard(self, root: str) -> str:
        """Shell that refuses a path ($1) whose real folder leaves the root."""
        return (
            f"root={shlex.quote(root)}\n"
            'inside() { d=$(cd "$(dirname -- "$1")" 2>/dev/null && pwd -P) || return 1;'
            ' case "$d/" in "$root"/*|"$root/") return 0;; esac; return 1; }\n'
            # Where $1 itself leads: a folder's real path, or a link's
            # target, which must stay inside too.
            'follows() { if [ -d "$1" ]; then r=$(cd "$1" 2>/dev/null && pwd -P) || return 1;'
            ' elif [ -L "$1" ]; then r=$(realpath -- "$1" 2>/dev/null || readlink -f -- "$1" 2>/dev/null);'
            # Neither on an older BSD: follow the chain with plain readlink.
            ' if [ -z "$r" ]; then _fl="$1"; _fn=0;'
            ' while [ -L "$_fl" ] && [ $_fn -lt 32 ]; do _ft=$(readlink -- "$_fl") || return 1;'
            ' case "$_ft" in /*) _fl="$_ft";; *) _fl="$(dirname -- "$_fl")/$_ft";; esac; _fn=$((_fn+1)); done;'
            ' [ -L "$_fl" ] && return 1;'
            ' _fd=$(cd "$(dirname -- "$_fl")" 2>/dev/null && pwd -P) || return 1; r="$_fd/$(basename -- "$_fl")"; fi;'
            ' [ -n "$r" ] || return 1;'
            ' else inside "$1"; return; fi;'
            ' case "$r/" in "$root"/*|"$root/") return 0;; esac; return 1; }\n'
        )

    def _records(self, lines: list[str]) -> list[dict[str, Any]]:
        entries = []
        for line in lines:
            parts = line.split("\t")
            if len(parts) not in (4, 5):
                continue
            try:
                path = base64.b64decode(parts[0], validate=True).decode("utf-8", errors="replace")
                mtime, size = float(parts[2]), int(parts[3])
                leads = (
                    base64.b64decode(parts[4], validate=True).decode("utf-8", errors="replace")
                    if len(parts) == 5
                    else None
                )
            except (ValueError, binascii.Error):
                continue
            if leads is not None and self._sensitive(leads):
                continue
            is_dir = parts[1] == "d"
            name = posixpath.basename(path)
            if name in HIDDEN_DIRS or self._sensitive(path):
                continue
            entries.append(
                {
                    "name": name,
                    "path": path,
                    "isDirectory": is_dir,
                    "size": None if is_dir else size,
                    "mtime": mtime,
                }
            )
        return entries

    def _entry(self, path: str) -> dict[str, Any] | None:
        lines = self._run(_STAT + f"rec {shlex.quote(path)}")
        found = self._records(lines)
        return found[0] if found else None

    def list_dir(self, root_raw: Any, path_raw: Any) -> dict[str, Any]:
        root = self.root(root_raw)
        folder = self._check(root, path_raw)
        lines = self._run(
            _STAT + self._guard(root) + f"p={shlex.quote(folder)}\n"
            f'[ -e "$p" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
            f'[ -d "$p" ] || {{ echo {_ERROR}ENOTDIR; exit 1; }}\n'
            f'follows "$p" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
            # One past the cap, so the answer can say it was cut.
            f'n=0; for c in "$p"/* "$p"/.[!.]* "$p"/..?*; do [ -e "$c" ] || [ -L "$c" ] || continue;'
            f" n=$((n+1)); [ $n -gt {MAX_ENTRIES + 1} ] && break;"
            ' if [ ! -L "$c" ]; then rec "$c"; elif follows "$c"; then rec "$c" "" "$r"; else rec "$c" l; fi; done'
        )
        entries = self._records(lines)
        truncated = len(entries) > MAX_ENTRIES or len(lines) > MAX_ENTRIES
        entries = entries[:MAX_ENTRIES]
        entries.sort(key=lambda item: (not item["isDirectory"], item["name"].lower(), item["name"]))
        return {"path": folder, "root": root, "entries": entries, "truncated": truncated}

    def _prune(self) -> str:
        names = " -o ".join(f"-name {shlex.quote(name)}" for name in sorted(HIDDEN_DIRS))
        return f"\\( -type d \\( {names} \\) \\) -prune -o"

    def search(self, root_raw: Any, query: Any, contents: bool) -> dict[str, Any]:
        root = self.root(root_raw)
        needle = str(query or "").strip()
        if not needle:
            return {"root": root, "names": [], "matches": [], "truncated": False}
        if len(needle) > 200:
            raise WorkspaceError(400, "That search is too long")
        # find's -iname treats *, ? and [ as patterns: escape them.
        pattern = "*" + "".join("\\" + ch if ch in "*?[]\\" else ch for ch in needle) + "*"
        q_root = shlex.quote(root)
        name_lines = self._run(
            _STAT
            + self._guard(root)
            + f"find {q_root} {self._prune()} -iname {shlex.quote(pattern)} -print 2>/dev/null"
            f" | head -n {SEARCH_MAX_RESULTS + 2} | while IFS= read -r f; do"
            # A link goes with where it leads, so one to a secret stays out.
            ' if [ ! -L "$f" ]; then rec "$f"; elif follows "$f"; then rec "$f" "" "$r"; else rec "$f" l; fi; done',
            timeout=int(SEARCH_TIME_S) + 7,
        )
        names = [entry for entry in self._records(name_lines) if entry["path"] != root]
        # Read past the cap (the root itself is one line): cut only when
        # more than the cap would show, or the walk itself stopped short.
        truncated = len(names) > SEARCH_MAX_RESULTS or len(name_lines) > SEARCH_MAX_RESULTS + 1
        names = names[:SEARCH_MAX_RESULTS]
        matches: list[dict[str, Any]] = []
        if contents:
            # Files that hold keys or passwords are never read, in any case.
            excludes = " ".join(
                [f"--exclude-dir={shlex.quote(name)}" for name in sorted(HIDDEN_DIRS)]
                + [
                    f"--exclude-dir={shlex.quote(_any_case(name))}"
                    for name in sorted(_SENSITIVE_DIRS)
                ]
                + [f"--exclude={shlex.quote(_any_case(name))}" for name in sorted(_SENSITIVE_FILES)]
                + [f"--exclude={shlex.quote(_any_case('.env.') + '*')}"]
            )
            # --null ends each path with a NUL, so a path may hold anything;
            # the whole output comes back base64 since a shell can't carry NULs.
            lines = self._run(
                f"grep -rIinF --null -m {SEARCH_MAX_MATCHES_PER_FILE} {excludes} -- {shlex.quote(needle)} {q_root}"
                f" 2>/dev/null | head -c {SEARCH_MAX_OUTPUT_BYTES} | base64 | tr -d '\\r\\n'; echo",
                timeout=int(SEARCH_TIME_S) + 7,
            )
            try:
                raw_output = base64.b64decode("".join(lines).strip(), validate=True).decode(
                    "utf-8", errors="replace"
                )
            except (ValueError, binascii.Error):
                raw_output = ""
            by_path: dict[str, dict[str, Any]] = {}
            lowered = needle.lower()
            for raw in raw_output.split("\n"):
                path, sep, rest = raw.partition("\x00")
                number_text, colon, text = rest.partition(":")
                if not sep or not colon or not number_text.isdigit():
                    continue
                number = int(number_text)
                if self._sensitive(path):
                    continue
                at = text.lower().find(lowered)
                if at < 0:
                    continue
                item = by_path.get(path)
                item_lines = item["lines"] if item is not None else []
                if item is None:
                    if len(by_path) >= SEARCH_MAX_RESULTS:
                        truncated = True
                        break
                    item = {
                        "path": path,
                        "name": posixpath.basename(path),
                        "mtime": None,
                        "lines": item_lines,
                    }
                    by_path[path] = item
                    matches.append(item)
                item_lines.append({"line": number, **_snippet(text, at, len(needle))})
        return {"root": root, "names": names, "matches": matches, "truncated": truncated}

    def recent(self, root_raw: Any, limit: int = RECENT_LIMIT) -> dict[str, Any]:
        root = self.root(root_raw)
        lines = self._run(
            _STAT + f"find {shlex.quote(root)} {self._prune()} -type f -print 2>/dev/null"
            f' | head -n {SEARCH_MAX_FILES} | while IFS= read -r f; do rec "$f"; done',
            timeout=int(SEARCH_TIME_S) + 7,
        )
        files = [entry for entry in self._records(lines) if not entry["isDirectory"]]
        files.sort(key=lambda item: item["mtime"], reverse=True)
        return {
            "root": root,
            "entries": files[: max(1, min(limit, RECENT_LIMIT))],
            "truncated": len(lines) >= SEARCH_MAX_FILES,
        }

    _target = ssh_writes._target
    mkdir = ssh_writes.mkdir
    new_file = ssh_writes.new_file
    _write = ssh_writes._write
    save = ssh_writes.save
    move = ssh_writes.move
    duplicate = ssh_writes.duplicate
    delete = ssh_writes.delete
    upload = ssh_writes.upload
