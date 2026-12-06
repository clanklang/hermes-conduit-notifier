"""Normalize values using the subset of JSON Schema shared with clients."""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

_INVALID = object()
# No spaces, quotes, brackets or parentheses: a URL also lands inside a
# Markdown link, where any of them could end it early.
_URI = re.compile(r"^https?://[^\s()<>\[\]{}\"'`\\]+$", re.IGNORECASE)


def _note(notes: list[str] | None, text: str) -> None:
    if notes is not None:
        notes.append(text)


_BLANK = "\u2013"


def _cell(value: Any) -> str:
    if isinstance(value, str):
        return value if clean_text(value) else _BLANK
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _BLANK
    if isinstance(value, float) and not math.isfinite(value):
        return _BLANK
    if abs(value) >= 1e15:
        return _BLANK
    if isinstance(value, int) or value.is_integer():
        return str(int(value))
    return repr(value)


def _normalize(
    schema: dict[str, Any], value: Any, path: str = "", notes: list[str] | None = None
) -> Any:
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            _note(notes, f"{path}: not an object")
            return _INVALID
        required = set(schema.get("required", []))
        result: dict[str, Any] = {}
        for key, inner in schema.get("properties", {}).items():
            if key not in value or value[key] is None:
                if key in required:
                    _note(notes, f"{path}.{key}: missing")
                    return _INVALID
                continue
            clean = _normalize(inner, value[key], f"{path}.{key}", notes)
            if clean is _INVALID:
                if key in required:
                    return _INVALID
                _note(notes, f"{path}.{key}: left out")
                continue
            result[key] = clean
        return result
    if kind == "array":
        if not isinstance(value, list):
            _note(notes, f"{path}: not a list")
            return _INVALID
        limit = schema.get("maxItems")
        items = []
        for index, raw in enumerate(value):
            if limit is not None and len(items) == limit:
                _note(notes, f"{path}: at most {limit} items, the rest were left out")
                break
            item = _normalize(schema["items"], raw, f"{path}[{index}]", notes)
            if item is not _INVALID:
                items.append(item)
            else:
                _note(notes, f"{path}[{index}]: left out")
        if len(items) < schema.get("minItems", 0):
            _note(notes, f"{path}: needs at least {schema['minItems']} valid items")
            return _INVALID
        return items
    if kind == "string":
        if not isinstance(value, str):
            _note(notes, f"{path}: not text")
            return _INVALID
        if schema.get("format") == "line":
            # A line of code or text keeps its spaces: never trimmed.
            text = _clean_line(value)
            limit = schema.get("maxLength")
            if not text:
                _note(notes, f"{path}: empty")
                return _INVALID
            if limit is not None and len(text) > limit:
                _note(notes, f"{path}: cut to {limit} characters")
                text = text[:limit]
            return text
        text = clean_text(value)
        if not text:
            _note(notes, f"{path}: empty")
            return _INVALID
        limit = schema.get("maxLength")
        if schema.get("format") == "uri":
            if not _URI.match(text) or (limit is not None and len(text) > limit):
                _note(notes, f"{path}: not a link (http or https, no spaces, quotes or brackets)")
                return _INVALID
            return text
        if limit is not None and len(text) > limit:
            _note(notes, f"{path}: cut to {limit} characters")
            text = text[:limit].rstrip()
        if "enum" in schema:
            for option in schema["enum"]:
                if option.lower() == text.lower():
                    return option
            _note(notes, f"{path}: not one of {', '.join(schema['enum'])}")
            return _INVALID
        return text
    if kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _note(notes, f"{path}: not a number")
            return _INVALID
        if isinstance(value, float) and not math.isfinite(value):
            _note(notes, f"{path}: not a number")
            return _INVALID
        if kind == "integer" and isinstance(value, float):
            if not value.is_integer():
                _note(notes, f"{path}: not a whole number")
                return _INVALID
            value = int(value)
        if "minimum" in schema and value < schema["minimum"]:
            _note(notes, f"{path}: below {schema['minimum']:g}")
            return _INVALID
        if "maximum" in schema and value > schema["maximum"]:
            _note(notes, f"{path}: above {schema['maximum']:g}")
            return _INVALID
        return value
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        _note(notes, f"{path}: not true or false")
        return _INVALID
    return _INVALID


# Invisible characters that can make text read differently from what it
# holds (Trojan Source): the bidi embeddings, overrides and isolates, and the
# zero-width space, word joiner and BOM. ZWJ and ZWNJ stay (emoji, Persian
# and Indic spelling need them), and so do the plain marks LRM, RLM and ALM.
_HIDDEN = frozenset(
    chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200B, 0x2060, 0xFEFF)
)


def clean_text(text: str) -> str:
    """Control characters become spaces and hidden ones are dropped; trimmed."""
    return _cleaned(text, "").strip()


def _clean_line(text: str) -> str:
    """Control characters become spaces; a hidden one becomes \ufffd, so a
    line of code shows where one was and a copied patch doesn't hide it."""
    return _cleaned(text, "\ufffd")


def _cleaned(text: str, hidden: str) -> str:
    return "".join(
        " " if unicodedata.category(char) == "Cc" else hidden if char in _HIDDEN else char
        for char in text
    )


def _is_https(url: str) -> bool:
    return url[:8].lower() == "https://"
