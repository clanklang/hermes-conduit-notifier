"""Classify terminal outcomes before storing them in the Pulse ledger."""

from __future__ import annotations

import re
from typing import Any

from . import pulse_ledger as _runtime


def _command_name(part: str) -> tuple[str, list[str]]:
    # sudo or env can fail on their own (no tty), so they're never the lookup.
    words = [word for word in part.split() if "=" not in word.split("/")[0]]
    first = words[0] if words else ""
    # A project's own ./test or scripts/which isn't the tool it's named after.
    return (
        first.rsplit("/", 1)[-1] if "/" not in first or first.startswith(("/bin/", "/usr/")) else ""
    ), words


def expected_exit(command: Any, code: int) -> bool:
    """True when the part of ``command`` that set exit ``code`` said its
    failure doesn't matter. Only the last statement counts (after ``;`` or a
    new line); in an ``&&`` chain every step must qualify, an ``||`` never
    does. In a pipe the last command sets the exit, and every earlier one
    must be one that can't fail on its own (echo, ps), so a failing ``curl``
    or ``cut`` piped into ``grep -q`` still shows. ``find`` with an action
    runs other commands, so it's no lookup."""
    if not isinstance(command, str) or not 0 < code < _runtime.LOUD_EXITS:
        return False
    # Quoted text is an argument, never a separator or a redirect.
    if command.count("'") % 2 or re.sub(r"'[^']*'", "", command).count('"') % 2:
        return False
    masked = re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "Q", command)
    # A nested command ($(...), <(...), a subshell, backticks) hides its own
    # separators; inside double quotes $(...) and backticks still run.
    single = re.sub(r"'[^']*'", "Q", command)
    if "(" in masked or "$(" in single or "`" in single:
        return False
    statement = re.split(r"[;\n]", masked.strip().rstrip(";").strip())[-1]
    # A lone & backgrounds a command and runs the next one, so it hides nothing.
    if (
        "||" in statement
        or "&" in re.sub(r"&&|\d*>&\d*-?|&>", "", statement)
        or not statement.strip()
    ):
        return False
    for step in statement.split("&&"):
        *earlier, last = [part.strip() for part in step.split("|")]
        for part in earlier:
            if _command_name(part)[0] not in _runtime._PRODUCERS or _runtime._SILENCED.search(part):
                return False
        name, words = _command_name(last)
        # A yes/no check is excused at exit 1 only, silenced or not: grep's 2 is an error.
        lookup = name in _runtime._LOOKUPS - _runtime._YES_NO and not (
            name == "find" and _runtime._FIND_ACTIONS & set(words)
        )
        if not (
            (_runtime._SILENCED.search(last) and lookup) or (code == 1 and name in _runtime._YES_NO)
        ):
            return False
    return True


def terminal_failure(result: Any, command: Any = None) -> str | None:
    """A failed terminal command's error, ``exit 1: <line>``, from its result
    (``output``/``exit_code``/``error``); None when it didn't fail or has an
    error of its own. Hermes words a bare non-zero exit in the user's language
    and leaves the output out, so this is worked out here. Whether the exit
    was expected (expected_exit, with no failure word in the output) is
    decided on the raw command and output and written into the error, so
    redacting or cutting the kept line can't change it."""
    parsed = _runtime._parsed(result)
    if not isinstance(parsed, dict) or parsed.get("error"):
        return None
    code = parsed.get("exit_code")
    if isinstance(code, bool) or not isinstance(code, int) or code == 0:
        return None
    output = parsed.get("output")
    lines = (
        [part.strip() for part in output.splitlines() if part.strip()]
        if isinstance(output, str)
        else []
    )
    if not lines:
        return (
            f"exit {code}, {_runtime.EXPECTED}, {_runtime.NO_OUTPUT}"
            if expected_exit(command, code)
            else f"exit {code}, {_runtime.NO_OUTPUT}"
        )
    # The sandbox stopped the command only when its output says so and the
    # line kept as the failure is that stop: in "podman info; ./deploy.sh" the
    # deploy's own failure still counts.
    denied = any(_runtime.BLOCKED_ERROR.search(part) for part in lines)
    marked = [(part, mark) for part in lines if (mark := _runtime.FAILURE_MARK.search(part))]
    kept = marked[-1][0] if marked else lines[-1]
    sandbox_blocked = denied and bool(
        _runtime.BLOCKED_ERROR.search(kept) or _runtime.NAMESPACE_SETUP.search(kept)
    )
    if marked:
        # The last marked line is the exception under a traceback. It's
        # redacted whole first (a cut could start inside a URL's user info),
        # then a long one is kept from just before its mark, so the mark
        # survives the cut.
        part, first = marked[-1]
        clean = _runtime._redact(_runtime._around(part, first.start()))
        mark = _runtime.FAILURE_MARK.search(clean)
        start = max(0, mark.start() - 60) if mark else 0
        head = f"exit {code}, {_runtime.SANDBOX_BLOCKED}" if sandbox_blocked else f"exit {code}"
        excerpt = ("…" if start else "") + clean[start:]
    else:
        if sandbox_blocked:
            head = f"exit {code}, {_runtime.SANDBOX_BLOCKED}"
        elif expected_exit(command, code):
            head = f"exit {code}, {_runtime.EXPECTED}"
        else:
            head = f"exit {code}"
        # The line's end is what's kept: room is what MAX_ERROR leaves after the head.
        tail = lines[-1][-2 * _runtime.REDACT_WINDOW :]
        if len(tail) < len(lines[-1]):
            # Never start inside a token: past the first space, or past a cut
            # URL's user info when there's none.
            tail = tail[tail.index(" ") + 1 :] if " " in tail else re.sub(r"^[^\s/@]*@", "", tail)
        excerpt = _runtime._printable(re.sub(r"\s+", " ", _runtime._redact(tail)).strip())
        room = _runtime.MAX_ERROR - len(head) - 2
        if len(excerpt) > room:
            excerpt = "…" + excerpt[-(room - 1) :]
    return _runtime._clip(f"{head}: {excerpt}", _runtime.MAX_ERROR)


def unset_source(row: dict[str, Any]) -> bool:
    """A failed call whose error says the app it needs isn't connected or
    set up (UNSET_ERROR). The whole row goes: Hermes's connector errors say
    only that, and the call never reached the app."""
    return row.get("status") == "error" and bool(
        _runtime.UNSET_ERROR.search(str(row.get("error") or ""))
    )


def harmless_exit(row: dict[str, Any]) -> bool:
    """A terminal command whose non-zero exit it said doesn't matter, with
    nothing wrong in its output (terminal_failure). A bare exit from before
    outputs were kept isn't one: there's nothing to judge it by."""
    if row.get("tool") != "terminal" or row.get("status") != "error":
        return False
    return bool(_runtime.HARMLESS.match(row.get("error") or ""))


def blocked_by_sandbox(row: dict[str, Any]) -> bool:
    """A terminal command the sandbox stopped before it ran (BLOCKED /
    BLOCKED_ERROR): it never got the user namespace it asked for, so the
    failure says nothing about the work and there is nothing in it for the user
    to act on."""
    if row.get("tool") != "terminal" or row.get("status") != "error":
        return False
    error = str(row.get("error") or "")
    return bool(_runtime.BLOCKED.match(error) or _runtime.BLOCKED_ERROR.search(error))
