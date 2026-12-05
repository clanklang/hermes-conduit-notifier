"""Checking and clipping what callers hand the calls store."""

from __future__ import annotations

from typing import Any

from .store_limits import (
    _PLACE_ID,
    _SESSION_KEY_CONTROL,
    MAX_AVOID_PLACES,
    MAX_REASON_CHARS,
    MAX_RULES_CHARS,
    MAX_TITLE_CHARS,
    MAX_WATCH_SESSIONS,
    SESSION_KEY_MAX_BYTES,
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _clip(value: Any, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _session_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("session_ids must be a list")
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _session_key(item.strip()):
            raise ValueError("session_ids must be session ids")
        if item.strip() not in ids:
            ids.append(item.strip())
    if not ids:
        raise ValueError("session_ids must name the job's session")
    return ids[:MAX_WATCH_SESSIONS]


def _session_key(value: Any) -> str:
    """``value`` unchanged when it is a session key, else "" (events.session_key)."""
    if not isinstance(value, str) or not value or _SESSION_KEY_CONTROL.search(value):
        return ""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return ""
    return value if size <= SESSION_KEY_MAX_BYTES else ""


def _seconds(value: Any, name: str, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be a whole number of seconds from 0 to {maximum}")
    return value


def _title(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:MAX_TITLE_CHARS]


def _reason(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:MAX_REASON_CHARS]


def _rules(value: Any) -> str | None:
    """The user's call rules as kept: lines trimmed, blank lines and control
    characters dropped. None when ``value`` isn't text or is too long."""
    if not isinstance(value, str):
        return None
    lines = (
        "".join(char for char in line if char.isprintable()).strip() for line in value.splitlines()
    )
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= MAX_RULES_CHARS else None


def _place_ids(value: Any) -> list[str] | None:
    """Saved place ids, deduplicated in order. None when malformed."""
    if not isinstance(value, list) or len(value) > MAX_AVOID_PLACES:
        return None
    if any(not isinstance(item, str) or not _PLACE_ID.match(item) for item in value):
        return None
    return list(dict.fromkeys(value))
