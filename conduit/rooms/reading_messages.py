"""Render messages read from room logs for the room reader."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import room_posts

MESSAGES = ("message.user", "message.member")
PASS = "(pass)"
YOU = "you"
MAX_TEXT_CHARS = 4000
MAX_ATTACHMENTS = 8  # Hermes' own cap on a room message's attachments
MAX_NAME_CHARS = 80  # a room or agent name another Hermes gives, as the agent reads it


def _person(name: Any) -> str:
    """A person's name as a Link gives it, never one that reads as the user's ("you")."""
    shown = room_posts.poster(name)
    letters = "".join(char for char in shown.casefold() if char.isalnum())
    return room_posts.GUEST if letters in (YOU, "yours") else shown


def _message(event: Any) -> bool:
    return isinstance(event, dict) and event.get("kind") in MESSAGES and _text(event) is not None


def _text(event: dict[str, Any]) -> str | None:
    """A message's text, with a line naming the files it carries as Hermes' room attachments (Conduit sends
    pictures and files that way since issue 2035): the files themselves aren't read here. A message of files
    alone is read too."""
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return None
    text = payload.get("text")
    text = text if isinstance(text, str) else ""
    if text.strip() == PASS:
        return None
    names = _attached(payload)
    if names:
        line = f"[attached: {', '.join(names)}]"
        if not text.strip():
            return line
        # Cut here rather than in _shown, so a long message keeps its names.
        room = MAX_TEXT_CHARS - len(line) - 1
        if len(text) > room:
            text = text[: room - 1] + "…"
        return f"{text}\n{line}"
    return text if text.strip() else None


def _attached(payload: dict[str, Any]) -> list[str]:
    """The names of a message's room attachments, as the agent reads them (Hermes takes up to 8)."""
    attachments = payload.get("attachments")
    if not isinstance(attachments, list):
        return []
    items = [item for item in attachments if isinstance(item, dict)][:MAX_ATTACHMENTS]
    return [plain(item.get("name")) or "a file" for item in items]


def _agent_name(member: dict[str, Any]) -> str:
    return plain(member.get("display_name") or member.get("handle")) or "an agent"


def plain(name: Any) -> str:
    """A name another Hermes gives, as the agent reads it: one line, no double quotes or control characters, at
    most MAX_NAME_CHARS; empty when nothing's left."""
    text = "".join(" " if not char.isprintable() else char for char in str(name or "")).replace(
        '"', "'"
    )
    return " ".join(text.split())[:MAX_NAME_CHARS].strip()


def _unnamed(text: str, name: str) -> str:
    """A post's text without the "Name: " the home put on each of its lines (room_posts._named)."""
    prefix = f"{name}: "
    return "\n".join(
        line[len(prefix) :] if line.startswith(prefix) else line for line in text.split("\n")
    )


def _shown(event: dict[str, Any], who: str, text: str) -> dict[str, Any]:
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1] + "…"
    at = event.get("created_at")
    try:  # the home's to set: a time that can't be shown is left out
        when = (
            datetime.fromtimestamp(float(at)).astimezone().isoformat(timespec="minutes")
            if isinstance(at, (int, float))
            else None
        )
    except (OverflowError, OSError, ValueError):
        when = None
    return {
        "seq": event["seq"],
        "at": when,
        "from": who,
        "text": text,
        "created_at": float(at) if isinstance(at, (int, float)) else 0.0,
    }
