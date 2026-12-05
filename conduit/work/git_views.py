"""Read changes, diffs, history and branches for the workbench."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from .git_runners import GitError, Result, _message

if TYPE_CHECKING:
    from .workspace_git import Git

MAX_FILES = 2000
MAX_DIFF_BYTES = 512 * 1024
MAX_LOG = 200
MAX_BRANCHES = 300

STATUS_NAMES = {
    "M": "modified",
    "T": "modified",
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "U": "conflict",
    "?": "untracked",
}


def _split_z(text: str) -> list[str]:
    parts = text.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def status(self: Git) -> dict[str, Any]:
    top = self._top()
    if top is None:
        return {"repo": False, "root": self._root, "machine": self._machine}
    result = self._git(["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"])
    if result.code != 0:
        raise GitError(500, _message(result, "Git couldn't read what changed"))
    branch: dict[str, Any] = {
        "head": None,
        "oid": None,
        "upstream": None,
        "ahead": 0,
        "behind": 0,
        "detached": False,
    }
    files: list[dict[str, Any]] = []
    truncated = False
    parts = _split_z(result.out)
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if entry.startswith("# "):
            key, _, value = entry[2:].partition(" ")
            if key == "branch.oid":
                branch["oid"] = None if value == "(initial)" else value
            elif key == "branch.head":
                branch["detached"] = value == "(detached)"
                branch["head"] = None if value == "(detached)" else value
            elif key == "branch.upstream":
                branch["upstream"] = value
            elif key == "branch.ab":
                match = re.match(r"\+(\d+) -(\d+)", value)
                if match:
                    branch["ahead"], branch["behind"] = int(match.group(1)), int(match.group(2))
            continue
        kind = entry[:1]
        orig = None
        if kind == "1":
            fields = entry.split(" ", 8)
            if len(fields) < 9:
                continue
            xy, path = fields[1], fields[8]
        elif kind == "2":
            fields = entry.split(" ", 9)
            if len(fields) < 10:
                continue
            xy, path = fields[1], fields[9]
            orig = parts[i] if i < len(parts) else None
            i += 1
        elif kind == "u":
            fields = entry.split(" ", 10)
            if len(fields) < 11:
                continue
            xy, path = "UU", fields[10]
        elif kind == "?":
            xy, path = "??", entry[2:]
        else:
            continue
        if len(files) >= MAX_FILES:
            truncated = True
            continue
        index, worktree = xy[0], xy[1]
        conflict = kind == "u"
        files.append(
            {
                "path": path,
                "from": orig,
                "staged": None
                if index in ".?" or conflict
                else STATUS_NAMES.get(index, "modified"),
                "unstaged": "conflict"
                if conflict
                else (
                    "untracked"
                    if kind == "?"
                    else (None if worktree == "." else STATUS_NAMES.get(worktree, "modified"))
                ),
                "secret": self._secret(top, path) or bool(orig and self._secret(top, orig)),
                "added": None,
                "removed": None,
                "stagedAdded": None,
                "stagedRemoved": None,
            }
        )
    if files:
        by_path = {item["path"]: item for item in files}
        for cached, (added_key, removed_key) in (
            (False, ("added", "removed")),
            (True, ("stagedAdded", "stagedRemoved")),
        ):
            args = ["diff", "--numstat", "-z", "--no-ext-diff", "--no-renames"]
            if cached:
                args.append("--cached")
            counts = self._git(args, cwd=top)
            if counts.code != 0:
                continue
            for row in _split_z(counts.out):
                fields = row.split("\t", 2)
                if len(fields) != 3 or fields[2] not in by_path:
                    continue
                added, removed = fields[0], fields[1]
                item = by_path[fields[2]]
                item[added_key] = int(added) if added.isdigit() else None
                item[removed_key] = int(removed) if removed.isdigit() else None
    return {
        "repo": True,
        "root": self._root,
        "top": top,
        "machine": self._machine,
        "branch": branch,
        "files": files,
        "truncated": truncated,
    }


def diff(self: Git, raw_path: Any, staged: bool = False) -> dict[str, Any]:
    top = self._require_top()
    rel = self._rel(top, raw_path)
    source = self._renamed_from(top, rel) if staged else None
    if self._secret(top, rel) or (source is not None and self._secret(top, source)):
        raise GitError(403, "Conduit doesn't open files that hold keys or passwords")
    # One file: a folder's path would show every file under it, secrets included.
    names = self._git(
        ["diff", "--name-only", "-z", *(["--cached"] if staged else []), "--", rel], cwd=top
    )
    if names.code == 0 and any(name != rel for name in _split_z(names.out)):
        raise GitError(400, "Pick one file to see its changes")
    base = ["--no-color", "--no-ext-diff", "-U3", "--find-renames"]
    if staged:
        result = self._git(["diff", "--cached", *base, "--", rel], cwd=top)
    else:
        result = self._git(["diff", *base, "--", rel], cwd=top)
        if result.code == 0 and not result.out.strip():
            tracked = self._git(["ls-files", "--error-unmatch", "--", rel], cwd=top)
            if tracked.code != 0:
                if self._secret_moved_to(top, rel):
                    raise GitError(403, "Conduit doesn't open files that hold keys or passwords")
                # Untracked: the whole file as added (exit 1 means it differs).
                result = self._git(
                    [
                        "diff",
                        "--no-index",
                        *base,
                        "--",
                        os.devnull if self._path is os.path else "/dev/null",
                        rel,
                    ],
                    cwd=top,
                )
                if result.code == 1:
                    result = Result(0, result.out, result.err)
    if result.code != 0:
        raise GitError(500, _message(result, "Git couldn't read that file's changes"))
    text = result.out
    truncated = len(text.encode("utf-8", errors="replace")) > MAX_DIFF_BYTES
    if truncated:
        text = text.encode("utf-8", errors="replace")[:MAX_DIFF_BYTES].decode(
            "utf-8", errors="ignore"
        )
        text = text[: text.rfind("\n") + 1] if "\n" in text else text
    binary = bool(re.search(r"^Binary files .* differ$", text, re.MULTILINE))
    return {
        "path": rel,
        "top": top,
        "staged": staged,
        "diff": text,
        "binary": binary,
        "truncated": truncated,
    }


def log(self: Git, limit: Any = 50, path: Any = None) -> dict[str, Any]:
    top = self._top()
    if top is None:
        return {"repo": False, "commits": []}
    try:
        count = max(1, min(MAX_LOG, int(limit)))
    except (TypeError, ValueError):
        count = 50
    args = ["log", f"-n{count}", "--format=%x1e%H%x1f%h%x1f%an%x1f%at%x1f%s%x1f%D", "--shortstat"]
    if path:
        args += ["--", self._rel(top, path)]
    result = self._git(args, cwd=top)
    if result.code != 0:
        if "does not have any commits" in (result.err or ""):
            return {"repo": True, "top": top, "commits": []}
        raise GitError(500, _message(result, "Git couldn't read the history"))
    commits = []
    # Each record starts at its separator: the fields, then its refs'
    # line's end, then the --shortstat line.
    for record in result.out.split("\x1e"):
        fields = record.split("\x1f")
        if len(fields) < 6:
            continue
        head, rest = fields[:5], fields[5]
        refs, _, stat = rest.partition("\n")
        commit = {
            "hash": head[0].strip(),
            "short": head[1],
            "author": head[2],
            "time": int(head[3]) if head[3].isdigit() else None,
            "subject": head[4],
            "refs": [ref.strip() for ref in refs.split(",") if ref.strip()],
            "files": None,
            "added": None,
            "removed": None,
        }
        commit.update(_shortstat(stat))
        commits.append(commit)
    return {"repo": True, "top": top, "commits": commits}


def branches(self: Git) -> dict[str, Any]:
    top = self._require_top()
    fmt = "%(refname)%1f%(refname:short)%1f%(upstream:short)%1f%(HEAD)%1f%(committerdate:unix)"
    result = self._git(
        [
            "for-each-ref",
            f"--format={fmt}",
            f"--count={MAX_BRANCHES}",
            "--sort=-committerdate",
            "refs/heads",
            "refs/remotes",
        ],
        cwd=top,
    )
    if result.code != 0:
        raise GitError(500, _message(result, "Git couldn't list the branches"))
    local, remote = [], []
    for line in result.out.splitlines():
        fields = line.split("\x1f")
        if len(fields) != 5:
            continue
        full, short, upstream, head, when = fields
        item = {
            "name": short,
            "upstream": upstream or None,
            "current": head == "*",
            "time": int(when) if when.isdigit() else None,
        }
        if full.startswith("refs/heads/"):
            local.append(item)
        elif not full.endswith("/HEAD"):
            remote.append(item)
    return {"top": top, "local": local, "remote": remote}


def _shortstat(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    files = re.search(r"(\d+) files? changed", text or "")
    added = re.search(r"(\d+) insertions?\(\+\)", text or "")
    removed = re.search(r"(\d+) deletions?\(-\)", text or "")
    if files:
        out["files"] = int(files.group(1))
        out["added"] = int(added.group(1)) if added else 0
        out["removed"] = int(removed.group(1)) if removed else 0
    return out
