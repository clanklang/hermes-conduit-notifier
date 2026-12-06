"""Read and bound a diff card's patch or compared texts."""

from __future__ import annotations

import difflib
import os
import re
from typing import Any

from .values import clean_text

DIFF_ID = re.compile(r"cd-[0-9a-f]{16}")
_HUNK_HEAD = re.compile(r"^@@+ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@+ ?(.*)$")


class DiffError(ValueError):
    """Why a diff card's input can't be read; ``where`` names its field."""

    def __init__(self, message: str, where: str = "") -> None:
        super().__init__(message)
        self.where = where


def read_diff(
    given: dict[str, Any], *, max_input: int, max_compared_text: int, max_line_chars: int
) -> list[dict[str, Any]]:
    """The files a diff card's input changes, each with every hunk and its
    lines (``parse_patch``): from ``patch``, else ``patch_file``, else
    ``before`` and ``after``."""
    if isinstance(given.get("patch"), str) and given["patch"].strip():
        text = given["patch"]
        if len(text) > max_input:
            raise DiffError("over 2 MB; show a narrower diff (one folder or file)", ".patch")
        files = parse_patch(text, given.get("name"), max_line_chars=max_line_chars)
        if not files:
            raise DiffError("not a unified diff (no ---/+++ file lines or @@ hunks)", ".patch")
        return files
    if isinstance(given.get("patch_file"), str) and given["patch_file"].strip():
        files = parse_patch(
            read_patch_file(given["patch_file"], max_input=max_input),
            given.get("name"),
            max_line_chars=max_line_chars,
        )
        if not files:
            raise DiffError(
                "not a unified diff (no ---/+++ file lines or @@ hunks), nothing shown",
                ".patch_file",
            )
        return files
    before, after = given.get("before"), given.get("after")
    if before is not None or after is not None:
        for key, text in (("before", before), ("after", after)):
            if text is not None and not isinstance(text, str):
                raise DiffError("before and after are text", f".{key}")
        before, after = before or "", after or ""
        # difflib grows faster than the texts, so two long ones go as a
        # patch the shell made.
        if len(before) > max_compared_text or len(after) > max_compared_text:
            raise DiffError(
                f"over {max_compared_text:,} characters; diff them with the shell (diff -u) "
                "and pass patch or patch_file"
            )
        if before == after:
            raise DiffError("before and after are the same, nothing to show")
        name = clean_text(given["name"]) if isinstance(given.get("name"), str) else ""
        name = name[:200] or "Text"
        lines = difflib.unified_diff(
            before.splitlines(), after.splitlines(), f"a/{name}", f"b/{name}", lineterm="", n=3
        )
        files = parse_patch("\n".join(lines), max_line_chars=max_line_chars)
        if not files:
            raise DiffError(
                "before and after have the same lines (only line endings differ), nothing to show"
            )
        if not before:
            files[0]["status"] = "added"
        elif not after:
            files[0]["status"] = "deleted"
        return files
    raise DiffError("give patch, patch_file, or before and after")


def read_patch_file(path: Any, *, max_input: int) -> str:
    """A patch file on this host, up to 2 MB, as text."""
    if not isinstance(path, str):
        raise DiffError("not a path", ".patch_file")
    path = os.path.expanduser(clean_text(path))
    if not os.path.isabs(path):
        raise DiffError("give the file's absolute path", ".patch_file")
    try:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        if os.path.getsize(path) > max_input:
            raise DiffError("over 2 MB; show a narrower diff (one folder or file)", ".patch_file")
        with open(path, "rb") as handle:
            data = handle.read(max_input + 1)
    except DiffError:
        raise
    except FileNotFoundError:
        raise DiffError(
            "no such file on the Hermes host (if your terminal runs in a container or on another "
            "machine, pass the diff as patch instead)",
            ".patch_file",
        ) from None
    except OSError:
        raise DiffError("can't be read on the Hermes host", ".patch_file") from None
    if b"\0" in data[:8000]:
        raise DiffError(
            "not a unified diff (no ---/+++ file lines or @@ hunks), nothing shown", ".patch_file"
        )
    return data.decode("utf-8", errors="replace")


def parse_patch(text: str, name: Any = None, *, max_line_chars: int) -> list[dict[str, Any]]:
    """A unified diff's files, in order: each with its path (the new one),
    old_path for a rename, status, binary, the lines added and removed, and
    its hunks (old_start, new_start, context and lines, each starting with
    +, - or a space; tabs as four spaces). git diff, git show, gh pr diff
    and diff -u all read; anything between files (a commit's message, index
    lines) is skipped, and a patch of bare @@ hunks is one file, named
    ``name``."""
    lines = text.splitlines()
    files: list[dict[str, Any]] = []
    file: dict[str, Any] | None = None
    index = 0

    def start(path: str, old: str | None = None) -> dict[str, Any]:
        entry = {
            "path": path,
            "old": old or path,
            "status": "modified",
            "added": 0,
            "removed": 0,
            "hunks": [],
            "headers": False,
        }
        files.append(entry)
        return entry

    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            old, new = _git_paths(line[len("diff --git ") :])
            file = start(new, old)
        elif (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
        ):
            old, new = _header_path(line[4:]), _header_path(lines[index + 1][4:])
            if file is None or file["hunks"] or file["headers"]:
                file = start(new or old or "file", old or new)
            if old is None:
                file["status"] = "added"
            elif new is None:
                file["status"] = "deleted"
            else:
                file["path"], file["old"] = new, old
            file["headers"] = True
            index += 1
        elif file is not None and not file["hunks"] and line.startswith("new file mode"):
            file["status"] = "added"
        elif file is not None and not file["hunks"] and line.startswith("deleted file mode"):
            file["status"] = "deleted"
        elif file is not None and not file["hunks"] and line.startswith("rename from "):
            file["old"] = _unquoted(line[len("rename from ") :])
        elif file is not None and not file["hunks"] and line.startswith("rename to "):
            file["path"] = _unquoted(line[len("rename to ") :])
        elif file is not None and (line.startswith("Binary files ") or line == "GIT binary patch"):
            file["binary"] = True
        elif head := _HUNK_HEAD.match(line):
            if file is None:
                file = start(
                    clean_text(name)[:300]
                    if isinstance(name, str) and clean_text(name)
                    else "Changes"
                )
                file["headers"] = True
            index = _read_hunk(lines, index, file, head, max_line_chars)
            continue
        index += 1
    result = []
    for entry in files:
        if (
            not entry["hunks"]
            and not entry.get("binary")
            and entry["old"] == entry["path"]
            and entry["status"] == "modified"
            and not entry["headers"]
        ):
            # A diff --git line with nothing under it (a mode change): no
            # changes to show.
            continue
        result.append(_file(entry))
    return result


def _read_hunk(
    lines: list[str], index: int, file: dict[str, Any], head: re.Match[str], max_line_chars: int
) -> int:
    """Reads the hunk whose @@ line is at ``index`` into ``file``; answers
    the index after it. Its lines are counted by the @@ line's lengths, so a
    removed line that reads like a file header stays in the hunk."""
    old_start, old_count = int(head.group(1)), int(head.group(2) or "1")
    new_start, new_count = int(head.group(3)), int(head.group(4) or "1")
    hunk = {"old_start": old_start, "new_start": new_start, "lines": []}
    context = clean_text(head.group(5))
    if context:
        hunk["context"] = context[:200]
    index += 1
    while index < len(lines) and (old_count > 0 or new_count > 0):
        line = lines[index]
        kind = line[:1]
        if kind == "\\":
            index += 1
            continue
        if kind == "-":
            old_count -= 1
            file["removed"] += 1
        elif kind == "+":
            new_count -= 1
            file["added"] += 1
        elif kind == " " or line == "":
            # A context line some tools wrote with its space trimmed.
            old_count -= 1
            new_count -= 1
            kind = " "
        else:
            break
        hunk["lines"].append(kind + _line_text(line[1:], max_line_chars))
        index += 1
    while index < len(lines) and lines[index].startswith("\\"):
        index += 1
    if hunk["lines"]:
        file["hunks"].append(hunk)
    return index


def _line_text(text: str, max_line_chars: int) -> str:
    text = text.expandtabs(4)
    if len(text) > max_line_chars:
        text = text[: max_line_chars - 1] + "\u2026"
    return text


def _file(entry: dict[str, Any]) -> dict[str, Any]:
    file: dict[str, Any] = {"path": entry["path"][:300], "status": entry["status"]}
    if entry["old"] != entry["path"] and entry["status"] == "modified":
        file["status"] = "renamed"
        file["old_path"] = entry["old"][:300]
    if entry.get("binary"):
        file["binary"] = True
    file["added"], file["removed"] = entry["added"], entry["removed"]
    if entry["hunks"] and not entry.get("binary"):
        file["hunks"] = entry["hunks"]
    return file


def _git_paths(rest: str) -> tuple[str, str]:
    """The a/ and b/ paths of a ``diff --git`` line, quoted or not."""
    if rest.startswith('"'):
        parts = re.findall(r'"((?:\\.|[^"\\])*)"|(\S+)', rest)
        names = [_unquoted(f'"{quoted}"') if quoted else plain for quoted, plain in parts]
        if len(names) >= 2:
            return _strip_side(names[0], "a/"), _strip_side(names[1], "b/")
    # Unquoted: the two halves are the same path unless it was renamed;
    # split where " b/" starts the second.
    cut = rest.rfind(" b/")
    if cut > 0:
        return _strip_side(rest[:cut], "a/"), _strip_side(rest[cut + 1 :], "b/")
    half = rest.split(" ", 1)
    return _strip_side(half[0], "a/"), _strip_side(half[-1], "b/")


def _header_path(text: str) -> str | None:
    """The path of a ---/+++ line: None for /dev/null; a timestamp after a
    tab (diff -u) and git's a/ or b/ taken off."""
    text = text.split("\t", 1)[0].rstrip()
    text = _unquoted(text)
    if text == "/dev/null":
        return None
    for side in ("a/", "b/"):
        if text.startswith(side):
            return text[len(side) :]
    return text


def _strip_side(path: str, side: str) -> str:
    path = _unquoted(path.strip())
    return path[len(side) :] if path.startswith(side) else path


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}


def _unquoted(text: str) -> str:
    """A path git quoted: C escapes read, octal ones as the UTF-8 bytes of
    a name like caf\\303\\251.txt (core.quotePath)."""
    text = text.strip()
    if len(text) < 2 or text[0] != text[-1] or text[0] != '"':
        return text
    out = bytearray()
    for octal, named, plain in re.findall(r"\\([0-7]{1,3})|\\(.)|([^\\]+)", text[1:-1], re.S):
        if octal:
            out.append(int(octal, 8) & 0xFF)
        elif named in _C_ESCAPES:
            out.append(_C_ESCAPES[named])
        elif named:
            out.extend(named.encode())
        else:
            out.extend(plain.encode())
    return out.decode("utf-8", errors="replace")


def _kept(
    files: list[dict[str, Any]], *, limit: int, max_lines: int, max_line_chars: int
) -> tuple[dict[str, Any], list[str]]:
    """The diff a card keeps: the first files the schema lists, and their
    lines up to max_lines, with totals over every file; and what was
    left out, for the model."""
    problems = []
    added = sum(file["added"] for file in files)
    removed = sum(file["removed"] for file in files)
    listed = files[:limit]
    budget = max_lines
    cut = False
    for file in listed:
        kept = []
        for hunk in file.get("hunks", []):
            if budget <= 0:
                file["cut"] = cut = True
                break
            if len(hunk["lines"]) > budget:
                hunk["lines"] = hunk["lines"][:budget]
                file["cut"] = cut = True
            budget -= len(hunk["lines"])
            kept.append(hunk)
        if "hunks" in file:
            if kept:
                file["hunks"] = kept
            else:
                del file["hunks"]
    diff: dict[str, Any] = {"files": listed, "added": added, "removed": removed}
    if len(files) > limit:
        diff["more_files"] = len(files) - limit
        problems.append(f"{len(files)} files, the first {limit} are listed")
    if cut:
        problems.append(f"only the first {max_lines} lines are shown")
    long_lines = sum(
        1
        for file in listed
        for hunk in file.get("hunks", [])
        for line in hunk["lines"]
        if line.endswith("\u2026") and len(line) == max_line_chars + 1
    )
    if long_lines:
        problems.append(f"{long_lines} lines over {max_line_chars} characters were cut")
    return diff, problems


def diff_lines(diff: dict[str, Any]) -> int:
    """How many lines a diff's hunks hold."""
    return sum(len(hunk["lines"]) for file in diff["files"] for hunk in file.get("hunks", []))
