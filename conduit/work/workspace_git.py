"""Git for the coding workspace's Changes view (Conduit for desktop, issue 452).

Conduit's workbench shows what changed in the open chat's folder, the diff of
each file, and the steps a person takes on it: stage, unstage, discard,
commit, switch or make a branch, pull, push, fetch, and start a repository.
The folder is a root the Folder tab already reaches (workspace_files.py): the
caller resolves it with that workspace's own rules (a Docker profile's paths,
a hosted install's one folder, an SSH profile's machine) and hands this the
real path and a runner for that machine.

Git runs with no terminal to ask on (GIT_TERMINAL_PROMPT=0, ssh in batch
mode), under a time limit, one change at a time per repository. A file Hermes'
own file routes refuse to show (``.env``, keys) is listed by name and marked
secret, and its diff isn't read. Paths come back relative to the repository's
top folder, with that folder, so a client can open them in the Folder's tabs.
"""

from __future__ import annotations

import os
import posixpath
import threading
from collections.abc import Callable, Sequence
from typing import Any

from . import git_views
from .git_runners import GitError, LocalRunner, Result, SshRunner, _message
from .git_views import _split_z

READ_TIMEOUT_S = 20
CHANGE_TIMEOUT_S = 60
NETWORK_TIMEOUT_S = 90
MAX_MESSAGE_CHARS = 10000
MAX_PATHS = 500


_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def _repo_lock(key: str) -> threading.Lock:
    with _repo_locks_guard:
        lock = _repo_locks.get(key)
        if lock is None:
            lock = _repo_locks[key] = threading.Lock()
        return lock


class Git:
    """One folder's repository. ``root`` is already resolved and checked by
    the caller; ``sensitive`` is Hermes' read-side refusal for a path;
    ``posix`` says the machine's paths are POSIX (an SSH machine)."""

    def __init__(
        self,
        root: str,
        run: Callable[..., Result],
        sensitive: Callable[[str], bool],
        posix: bool = False,
        machine: str = "local",
    ) -> None:
        self._root = root
        self._run = run
        self._sensitive = sensitive
        self._path = posixpath if posix else os.path
        self._machine = machine

    def _git(
        self,
        args: Sequence[str],
        timeout: int = READ_TIMEOUT_S,
        cwd: str | None = None,
        stdin: str | None = None,
    ) -> Result:
        return self._run(cwd or self._root, list(args), timeout, stdin)

    def _top(self) -> str | None:
        result = self._git(["rev-parse", "--show-toplevel"])
        if result.code != 0:
            if "not a git repository" in (result.err or "").lower():
                return None
            if "dubious ownership" in (result.err or "").lower():
                raise GitError(
                    409,
                    "Git won't open this repository: its owner isn't the user Hermes runs as "
                    "(safe.directory)",
                )
            raise GitError(500, _message(result, "Git couldn't read this folder"))
        top = result.out.strip().splitlines()[0] if result.out.strip() else ""
        if not top:
            return None
        return self._path.normpath(top)

    def _require_top(self) -> str:
        top = self._top()
        if top is None:
            raise GitError(409, "This folder isn't a Git repository")
        return top

    def _full(self, top: str, rel: str) -> str:
        return self._path.join(top, *rel.split("/"))

    def _secret(self, top: str, rel: str) -> bool:
        return bool(self._sensitive(self._full(top, rel)))

    def _renamed_from(self, top: str, rel: str) -> str | None:
        """The path a staged file was renamed or copied from, if it was. Read
        over the whole index, since a diff limited to the new path shows a
        rename as a new file with the old one's contents."""
        result = self._git(
            ["diff", "--cached", "--name-status", "-z", "--no-ext-diff", "-M", "-C"], cwd=top
        )
        if result.code != 0:
            return None
        fields = _split_z(result.out)
        at = 0
        while at < len(fields):
            code = fields[at]
            if code[:1] in ("R", "C") and at + 2 < len(fields):
                if fields[at + 2] == rel:
                    return fields[at + 1]
                at += 3
            else:
                at += 2
        return None

    def _secret_moved_to(self, top: str, rel: str) -> bool:
        """Whether an untracked file is a secret moved there without Git (a
        plain mv): its contents match a sensitive tracked file deleted from
        the folder."""
        deleted = self._git(["ls-files", "-d", "-z"], cwd=top)
        secrets_gone = (
            [path for path in _split_z(deleted.out) if self._secret(top, path)]
            if deleted.code == 0
            else []
        )
        if not secrets_gone:
            return False
        staged = self._git(["ls-files", "-s", "-z", "--", *secrets_gone], cwd=top)
        blobs = {
            row.split("\t", 1)[0].split(" ")[1]
            for row in _split_z(staged.out)
            if "\t" in row and " " in row
        }
        mine = self._git(["hash-object", "--", rel], cwd=top)
        return mine.code == 0 and mine.out.strip() in blobs

    def _rel(self, top: str, raw: Any) -> str:
        """A path the client sent, as a path inside the repository. It may be
        relative to the top folder or absolute under it."""
        if not isinstance(raw, str) or not raw.strip() or "\0" in raw or len(raw) > 4096:
            raise GitError(400, "A file's path is required")
        text = raw.strip()
        if self._path.isabs(text):
            text = self._path.relpath(self._path.normpath(text), top)
        text = text.replace("\\", "/") if self._path is os.path and os.sep == "\\" else text
        norm = posixpath.normpath(text)
        if norm in (".", "") or norm.startswith("../") or norm == ".." or norm.startswith("/"):
            raise GitError(403, "That's outside this repository")
        return norm

    def _rels(self, top: str, raw: Any) -> list[str]:
        if not isinstance(raw, list) or not raw:
            raise GitError(400, "paths must be a list of files")
        if len(raw) > MAX_PATHS:
            raise GitError(400, f"At most {MAX_PATHS} files at a time")
        return [self._rel(top, item) for item in raw]

    status = git_views.status
    diff = git_views.diff
    log = git_views.log
    branches = git_views.branches

    def change(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if action == "init":
            return self._init()
        top = self._require_top()
        with _repo_lock(f"{self._machine}:{top}"):
            if action == "stage":
                self._stage(top, body)
            elif action == "unstage":
                self._unstage(top, body)
            elif action == "discard":
                self._discard(top, body)
            elif action == "commit":
                return {**self._commit(top, body), "status": self.status()}
            elif action == "switch":
                self._switch(top, body)
            elif action == "pull":
                self._network(top, ["pull", "--ff-only", "--no-rebase"], "Git couldn't pull")
            elif action == "push":
                self._push(top)
            elif action == "fetch":
                self._network(top, ["fetch", "--prune"], "Git couldn't fetch")
            else:
                raise GitError(404, "Not found")
        return {"status": self.status()}

    def _check(self, result: Result, fallback: str) -> Result:
        if result.code != 0:
            raise GitError(
                409 if "conflict" in (result.err or "").lower() else 500, _message(result, fallback)
            )
        return result

    def _init(self) -> dict[str, Any]:
        if self._top() is not None:
            raise GitError(409, "This folder is already in a Git repository")
        self._check(
            self._git(["init", "-q"], timeout=CHANGE_TIMEOUT_S),
            "Git couldn't start a repository here",
        )
        return {"status": self.status()}

    def _stage(self, top: str, body: dict[str, Any]) -> None:
        if body.get("all") is True:
            args = ["add", "-A"]
        else:
            args = ["add", "-A", "--", *self._rels(top, body.get("paths"))]
        self._check(self._git(args, timeout=CHANGE_TIMEOUT_S, cwd=top), "Git couldn't stage that")

    def _has_head(self, top: str) -> bool:
        return self._git(["rev-parse", "--verify", "-q", "HEAD"], cwd=top).code == 0

    def _unstage(self, top: str, body: dict[str, Any]) -> None:
        paths = None if body.get("all") is True else self._rels(top, body.get("paths"))
        if self._has_head(top):
            args = ["reset", "-q", "HEAD", "--"] + (paths or [])
        else:
            args = ["rm", "--cached", "-r", "-q", "--"] + (paths or ["."])
        result = self._git(args, timeout=CHANGE_TIMEOUT_S, cwd=top)
        # reset exits 1 when files stay modified: that's what unstaging is.
        if result.code not in (0, 1) or (result.code == 1 and "error" in result.err.lower()):
            raise GitError(500, _message(result, "Git couldn't unstage that"))

    def _discard(self, top: str, body: dict[str, Any]) -> None:
        paths = self._rels(top, body.get("paths"))
        has_head = self._has_head(top)
        # Back to the last commit: what HEAD has is checked out from it (a staged deletion included);
        # what only the index has (a staged addition, a rename's new name) is unstaged, then removed.
        in_head: set = set()
        if has_head:
            listed = self._git(
                ["ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths], cwd=top
            )
            in_head = set(_split_z(listed.out)) if listed.code == 0 else set()
        indexed = self._git(["ls-files", "-z", "--", *paths], cwd=top)
        in_index = set(_split_z(indexed.out)) if indexed.code == 0 else set()
        restore = [rel for rel in paths if rel in in_head]
        index_only = [rel for rel in paths if rel not in in_head and rel in in_index]
        untracked = [rel for rel in paths if rel not in in_head and rel not in in_index]
        # A staged rename comes back under its old name too.
        for rel in index_only:
            source = self._renamed_from(top, rel)
            if source is not None and source not in restore:
                restore.append(source)
        if index_only:
            self._check(
                self._git(
                    ["rm", "-q", "--cached", "-f", "--", *index_only],
                    timeout=CHANGE_TIMEOUT_S,
                    cwd=top,
                ),
                "Git couldn't discard those changes",
            )
            untracked += index_only
        if restore and has_head:
            self._check(
                self._git(
                    ["checkout", "-q", "HEAD", "--", *restore], timeout=CHANGE_TIMEOUT_S, cwd=top
                ),
                "Git couldn't discard those changes",
            )
        elif restore:
            self._check(
                self._git(["checkout", "-q", "--", *restore], timeout=CHANGE_TIMEOUT_S, cwd=top),
                "Git couldn't discard those changes",
            )
        if untracked:
            self._check(
                self._git(
                    ["clean", "-f", "-q", "--", *untracked], timeout=CHANGE_TIMEOUT_S, cwd=top
                ),
                "Git couldn't remove those new files",
            )

    def _commit(self, top: str, body: dict[str, Any]) -> dict[str, Any]:
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            raise GitError(400, "A commit message is required")
        if len(message) > MAX_MESSAGE_CHARS:
            raise GitError(400, "That commit message is too long")
        # Exit 0 means nothing is staged, a repository with no commit yet included.
        if self._git(["diff", "--cached", "--quiet"], cwd=top).code == 0:
            if body.get("all") is not True:
                raise GitError(409, "Nothing is staged to commit")
            self._check(
                self._git(["add", "-A"], timeout=CHANGE_TIMEOUT_S, cwd=top),
                "Git couldn't stage that",
            )
            if self._git(["diff", "--cached", "--quiet"], cwd=top).code == 0:
                raise GitError(409, "Nothing changed to commit")
        result = self._git(
            ["commit", "-q", "-F", "-"], timeout=CHANGE_TIMEOUT_S, cwd=top, stdin=message
        )
        if result.code != 0:
            text = (result.err + result.out).lower()
            if "please tell me who you are" in text or "author identity unknown" in text:
                raise GitError(
                    409, "Git doesn't know who you are on this host: set user.name and user.email"
                )
            raise GitError(500, _message(result, "Git couldn't commit"))
        head = self._git(["rev-parse", "--short", "HEAD"], cwd=top)
        return {"commit": head.out.strip() or None}

    def _switch(self, top: str, body: dict[str, Any]) -> None:
        name = body.get("branch")
        if not isinstance(name, str) or not name.strip() or name.startswith("-"):
            raise GitError(400, "A branch name is required")
        name = name.strip()
        valid = self._git(["check-ref-format", "--branch", name], cwd=top)
        if valid.code != 0:
            raise GitError(400, "That isn't a valid branch name")
        if body.get("create") is True:
            args = ["checkout", "-q", "-b", name]
        else:
            args = ["checkout", "-q", name]
        result = self._git(args, timeout=CHANGE_TIMEOUT_S, cwd=top)
        if result.code != 0:
            text = result.err.lower()
            if "would be overwritten" in text:
                raise GitError(
                    409, "Your changes to some files would be lost: commit or discard them first"
                )
            if "already exists" in text:
                raise GitError(409, "A branch with that name is already there")
            raise GitError(500, _message(result, "Git couldn't switch branches"))

    def _network(self, top: str, args: list[str], fallback: str) -> None:
        result = self._git(args, timeout=NETWORK_TIMEOUT_S, cwd=top)
        if result.code != 0:
            text = (result.err or "").lower()
            if (
                "terminal prompts disabled" in text
                or "could not read username" in text
                or "permission denied" in text
                or "authentication failed" in text
            ):
                raise GitError(
                    401,
                    "Git needs a sign-in on the Hermes host for this remote: "
                    "run it once in a terminal there",
                )
            if (
                "not possible to fast-forward" in text
                or "diverging" in text
                or "non-fast-forward" in text
                or "fetch first" in text
                or "[rejected]" in text
            ):
                raise GitError(
                    409,
                    "This branch and its remote have both changed: pull in a terminal to merge them",
                )
            if (
                "no configured push destination" in text
                or "does not appear to be a git repository" in text
            ):
                raise GitError(409, "This repository has no remote to use")
            raise GitError(502, _message(Result(result.code, result.out, result.err), fallback))

    def _push(self, top: str) -> None:
        upstream = self._git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd=top)
        if upstream.code == 0:
            self._network(top, ["push"], "Git couldn't push")
            return
        remotes = self._git(["remote"], cwd=top)
        names = [line.strip() for line in remotes.out.splitlines() if line.strip()]
        if not names:
            raise GitError(409, "This repository has no remote to push to")
        remote = "origin" if "origin" in names else names[0]
        self._network(top, ["push", "-u", remote, "HEAD"], "Git couldn't push")


def for_workspace(
    workspace: Any,
    root_raw: Any,
    sensitive: Callable[[str], bool],
    run: Callable[..., Result] | None = None,
) -> Git:
    """The repository at a Folder root: the workspace checks the root with its
    own rules first (a hosted install's one folder, an SSH profile's paths)."""
    try:
        root = workspace.root(root_raw)
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status is not None:
            raise GitError(status, str(exc)) from exc
        raise
    fs = getattr(workspace, "_fs", None)
    if fs is not None:
        return Git(root, run or SshRunner(fs), sensitive, posix=True, machine="ssh")
    return Git(root, run or LocalRunner(), sensitive)


__all__: tuple[str, ...] = ("Git", "GitError", "LocalRunner", "SshRunner", "for_workspace")
