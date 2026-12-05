"""Validate linked room file references and chunk envelopes."""

from __future__ import annotations

import base64
import binascii
import math
import ntpath
import os
import re
from typing import Any

VERSION = 1

CHUNK, GOT = "room.file", "room.file_got"

KINDS = (CHUNK, GOT)

# Raw bytes in one envelope: base64 in a JSON body under a room page's (room_copies.PAGE_BYTES), sealed.
CHUNK_BYTES = 96 * 1024

# Hermes' own data URL cap; a larger file stays on the home (Conduit names it).
MAX_FILE_BYTES = 16 * 1024 * 1024

# An upload's folder and name as dashboard/api/rooms.py writes them.
_FOLDER = re.compile(r"^\d{8}-[0-9a-f]{32}\Z")

# What an upload's name never holds (dashboard/api/rooms.py _ROOM_FILE_UNSAFE), so no carried name does
# either: a drive (``D:report.txt``) would leave the upload folder on a Windows home.
_UNSAFE_NAME = re.compile(
    r"[\\/\x00-\x1f\x7f\x85\u2028\u2029:*?\"'`<>|\u200b-\u200f\u202a-\u202e\u2066-\u2069]"
)

_DIGEST = re.compile(r"^[0-9a-f]{64}\Z")

# An `@file:` reference, quoted as Hermes quotes one (format_reference_value) or bare.
_REFERENCE = re.compile(r"@file:(?:`([^`\r\n]+)`|\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s`\"'<>]+))")

# Either separator: a Windows home names its uploads with backslashes.
_TAIL = re.compile(r"[/\\]conduit[/\\]room-files[/\\](\d{8}-[0-9a-f]{32})[/\\]([^/\\]+)\Z")


def _name_ok(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate JSON let through
        return False
    return (
        0 < size <= 255
        and name not in (".", "..")
        and not _UNSAFE_NAME.search(name)
        and not ntpath.splitdrive(name)[0]
        and not os.path.isabs(name)
    )


def references(text: Any) -> list[tuple[str, str, str]]:
    """Each ``@file:`` reference in ``text`` to a room file, as (the path it names, its upload folder, name)."""
    if not isinstance(text, str) or "@file:" not in text:
        return []
    found = []
    for match in _REFERENCE.finditer(text):
        path = next(group for group in match.groups() if group is not None)
        tail = _TAIL.search(path)
        if tail is not None and _name_ok(tail.group(2)):
            found.append((path, tail.group(1), tail.group(2)))
    return found


def _quoted(path: str) -> str:
    """A path as Hermes' format_reference_value quotes one (dashboard/api/rooms.py _room_file_reference)."""
    if not re.search(r"[\s\[\](){}'\"`]", path):
        return path
    for quote in ("`", '"', "'"):
        if quote not in path:
            return quote + path + quote
    return path


def _chunk_from(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("v") != VERSION:
        return None
    room_id, folder, name, digest = (
        value.get("room_id"),
        value.get("folder"),
        value.get("name"),
        value.get("sha"),
    )
    size, index, count, data = (
        value.get("size"),
        value.get("index"),
        value.get("count"),
        value.get("data"),
    )
    if (
        not isinstance(room_id, str)
        or not room_id
        or not isinstance(folder, str)
        or not _FOLDER.match(folder)
        or not _name_ok(name)
        or not isinstance(digest, str)
        or not _DIGEST.match(digest)
    ):
        return None
    if (
        type(size) is not int
        or not 0 <= size <= MAX_FILE_BYTES
        or type(count) is not int
        or count != max(1, math.ceil(size / CHUNK_BYTES))
        or type(index) is not int
        or not 0 <= index < count
    ):
        return None
    if not isinstance(data, str):
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    expected = min(CHUNK_BYTES, size - index * CHUNK_BYTES)
    if len(raw) != expected:
        return None
    return {
        "room_id": room_id,
        "folder": folder,
        "name": name,
        "sha": digest,
        "size": size,
        "index": index,
        "count": count,
        "data": raw,
    }
