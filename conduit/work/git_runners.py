"""Run Git on either the local host or the workspace's SSH machine."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

ERROR_CHARS = 400

# What every git call carries: nothing waits for a password, nothing paints
# colours or pages, and messages stay in English so they read the same in
# Conduit as in its strings.
_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "LC_ALL": "C",
    "LANG": "C",
    "GIT_OPTIONAL_LOCKS": "0",
}
_BATCH_SSH = "ssh -o BatchMode=yes"
# --literal-pathspecs: a path a client sends is one path, never a pattern (`*`, `:(glob)`).
_CONFIG = (
    "--literal-pathspecs",
    "-c",
    "core.quotepath=false",
    "-c",
    "color.ui=false",
    "-c",
    "core.fsmonitor=false",
)


class GitError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Result:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code = code
        self.out = out
        self.err = err


def _message(result: Result, fallback: str) -> str:
    """Git's own words for what went wrong, without its hints."""
    lines = [line.strip() for line in (result.err or result.out or "").splitlines()]
    lines = [line for line in lines if line and not line.startswith("hint:")]
    text = " ".join(lines[-4:]).strip()
    if text.startswith("fatal: "):
        text = text[len("fatal: ") :]
    elif text.startswith("error: "):
        text = text[len("error: ") :]
    if not text:
        return fallback
    return text if len(text) <= ERROR_CHARS else text[: ERROR_CHARS - 1] + "…"


class LocalRunner:
    """Git on this host."""

    def __init__(self, run: Callable[..., Any] = subprocess.run, git: str = "git") -> None:
        self._run = run
        self._git = git

    def __call__(
        self, cwd: str, args: Sequence[str], timeout: int, stdin: str | None = None
    ) -> Result:
        env = {**os.environ, **_ENV}
        # Batch mode always, an inherited ssh command included, so a passphrase prompt never waits.
        inherited = env.get("GIT_SSH_COMMAND", "").strip()
        env["GIT_SSH_COMMAND"] = f"{inherited} -o BatchMode=yes" if inherited else _BATCH_SSH
        try:
            done = self._run(
                [self._git, *_CONFIG, *args],
                cwd=cwd,
                env=env,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise GitError(501, "Git isn't installed on the Hermes host") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(504, "Git took too long; try again") from exc
        except OSError as exc:
            raise GitError(500, f"Couldn't run Git ({exc.strerror or 'error'})") from exc
        return Result(done.returncode, done.stdout or "", done.stderr or "")


_ERR_MARK = "\x1e-conduit-git-stderr-\x1e"


class SshRunner:
    """Git on an SSH profile's machine, through Hermes' SSH adapter."""

    def __init__(self, fs: Any) -> None:
        self._fs = fs

    def __call__(
        self, cwd: str, args: Sequence[str], timeout: int, stdin: str | None = None
    ) -> Result:
        exports = " ".join(f"{key}={shlex.quote(value)}" for key, value in _ENV.items())
        command = " ".join(shlex.quote(part) for part in ("git", *_CONFIG, *args))
        script = (
            f"cd {shlex.quote(cwd)} || exit 97\n"
            "command -v git >/dev/null 2>&1 || exit 98\n"
            f"e=$(mktemp) || exit 99\n"
            f'export {exports} GIT_SSH_COMMAND="${{GIT_SSH_COMMAND:-{_BATCH_SSH}}}"\n'
            f'{command} 2>"$e"; c=$?\n'
            f'printf \'{_ERR_MARK}\'; cat "$e"; unlink "$e"; exit $c\n'
        )
        try:
            result = self._fs._execute(script, stdin_data=stdin, timeout=timeout)
        except Exception as exc:
            if "timed out" in str(exc).lower():
                raise GitError(504, "Git took too long; try again") from exc
            raise GitError(502, "The SSH machine couldn't run Git") from exc
        code = result.get("returncode")
        code = 0 if code is None else int(code)
        output = result.get("output", "") or ""
        if code == 97:
            raise GitError(404, "This folder is no longer there")
        if code == 98:
            raise GitError(501, "Git isn't installed on the SSH machine")
        out, _, err = output.partition(_ERR_MARK)
        return Result(code, out, err)
