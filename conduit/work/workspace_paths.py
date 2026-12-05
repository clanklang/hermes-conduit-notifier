"""Validate workspace paths and names, and define the shared read and write limits."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Folders a listing and a search pass over, as Hermes' /api/fs/list does.
HIDDEN_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".cache",
        ".next",
        ".turbo",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "target",
        "venv",
    }
)
# Hermes' read-side denylist, used when its own isn't importable.
_SENSITIVE_FILES = frozenset(
    {
        ".env",
        ".envrc",
        "auth.json",
        "credentials.json",
        ".netrc",
        ".pgpass",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)
_SENSITIVE_DIRS = frozenset({"mcp-tokens", "pairing", ".ssh", ".gnupg"})

MAX_NAME_BYTES = 255
MAX_PATH_CHARS = 4096
MAX_ENTRIES = 2000
# Copy names an SSH duplicate tries, ``a copy`` through ``a copy 100``.
DUPLICATE_NAMES_TRIED = 100
# A single SSH step (not a walk) that takes longer is given up on.
SSH_STEP_TIMEOUT_S = 25
# A folder check for a reply's link: long enough for a slow machine to
# answer, and with room inside the resolve request's own 25 s limit, so one
# that doesn't answer falls back to the name's slash rather than a 504.
SSH_FOLDER_CHECK_TIMEOUT_S = 15
SEARCH_MAX_RESULTS = 200
SEARCH_MAX_MATCHES_PER_FILE = 5
SEARCH_MAX_FILES = 20000
SEARCH_MAX_FILE_BYTES = 2 * 1024 * 1024
SEARCH_TIME_S = 8.0
SNIPPET_CHARS = 160
SEARCH_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
RECENT_LIMIT = 40
SAVE_MAX_BYTES = 8 * 1024 * 1024
UPLOAD_MAX_BYTES = 25 * 1024 * 1024


class WorkspaceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env.") or lowered == ".envrc":
        return True
    return lowered in _SENSITIVE_FILES


def default_sensitive(path: str) -> bool:
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if parts and is_sensitive_name(parts[-1]):
        return True
    return any(part.lower() in _SENSITIVE_DIRS for part in parts)


def _any_case(name: str) -> str:
    """A shell glob matching ``name`` in any letter case."""
    return "".join(
        f"[{ch.lower()}{ch.upper()}]" if ch.isalpha() else ("[" + ch + "]" if ch in "*?[" else ch)
        for ch in name
    )


def check_name(name: Any) -> str:
    """A new entry's name: one path component, never a way out of its folder."""
    text = str(name or "").strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text or "\x00" in text:
        raise WorkspaceError(400, "Choose a name without slashes")
    if len(text.encode("utf-8")) > MAX_NAME_BYTES:
        raise WorkspaceError(400, "That name is too long")
    return text


def _path_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise WorkspaceError(400, "A path is required")
    if len(text) > MAX_PATH_CHARS:
        raise WorkspaceError(400, "That path is too long")
    return text


def _snippet(line: str, start: int, length: int) -> dict[str, Any]:
    """The matching line, trimmed around the match, and where the match sits in it."""
    line = line.rstrip("\r\n").replace("\t", " ")
    if len(line) <= SNIPPET_CHARS:
        return {"text": line, "matchStart": start, "matchLength": length}
    lead = max(0, min(start - SNIPPET_CHARS // 3, len(line) - SNIPPET_CHARS))
    text = line[lead : lead + SNIPPET_CHARS]
    prefix = "…" if lead > 0 else ""
    suffix = "…" if lead + SNIPPET_CHARS < len(line) else ""
    return {
        "text": prefix + text + suffix,
        "matchStart": start - lead + len(prefix),
        "matchLength": length,
    }


def copy_name(name: str, taken: Callable[[str], bool], keep_name: bool = False) -> str:
    """``report copy.md``, then ``report copy 2.md``: the first name not taken.
    With ``keep_name`` (a copy into another folder), the name itself first."""
    if keep_name and not taken(name):
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    else:
        ext = "." + ext
    for number in range(1, 1000):
        candidate = f"{stem} copy{ext}" if number == 1 else f"{stem} copy {number}{ext}"
        if not taken(candidate):
            return candidate
    raise WorkspaceError(409, "Too many copies of this file already")
