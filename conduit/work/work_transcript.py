"""Read Hermes transcripts for workstream display and delivery checks."""

import logging
import sqlite3
from contextlib import suppress
from pathlib import Path

from ... import hermes_store  # ty: ignore[import-not-found]
from .work_text import _cut

logger = logging.getLogger("hermes.plugins.conduit_push")

READ_MESSAGES = 12
READ_MESSAGE_CHARS = 1500


def _messages(home: Path, session_id: str) -> list[dict]:
    try:
        db = hermes_store.open_store(home)
    except Exception:
        return []
    try:
        rows = db.get_messages(session_id) or []
    except Exception:
        logger.debug("conduit_push: couldn't read a workstream's messages", exc_info=True)
        rows = []
    finally:
        with suppress(Exception):
            db.close()
    shown = []
    for row in rows:
        role = row.get("role") if isinstance(row, dict) else None
        content = row.get("content") if isinstance(row, dict) else None
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            shown.append({"role": role, "text": _cut(content, READ_MESSAGE_CHARS)})
    return shown[-READ_MESSAGES:]


def _asked_in(home: Path, session_id: str) -> bool | None:
    """Whether the session holds any message from the user; None when that
    can't be read."""
    path = Path(home) / "state.db"
    if not session_id or not path.exists():
        return None
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        row = db.execute(
            "SELECT 1 FROM messages WHERE session_id = ? AND role = 'user' LIMIT 1", (session_id,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return row is not None


def _in_transcript(home: Path, session_id: str, text: str) -> bool:
    """Whether this message is in the session's transcript, as its own
    message or inside one: Hermes joins what's steered into a turn into one
    row, in its own wrapper, and what's queued behind a turn into one
    message (seen on v0.23.0). The copy Hermes keeps of a message while it
    waits in the queue is inactive, and isn't the turn that ran with it.
    Only a whole part counts: a longer message that starts with the same
    words is another message."""
    path = Path(home) / "state.db"
    if not path.exists() or not text:
        return False
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return False
    try:
        active = (
            "AND active = 1 "
            if any(row[1] == "active" for row in db.execute("PRAGMA table_info(messages)"))
            else ""
        )
        rows = db.execute(
            f"SELECT content FROM messages WHERE session_id = ? AND role = 'user' {active}"
            "AND instr(content, ?) > 0 ORDER BY rowid DESC LIMIT 500",
            (session_id, text),
        ).fetchall()
    except sqlite3.Error:
        return False
    finally:
        db.close()
    return any(_whole_part(row[0], text) for row in rows)


def _whole_part(content, text: str) -> bool:
    """Whether the message is a whole part of this saved row, not the start
    of a longer message that begins with the same words. Queued messages
    are joined by a blank line, so there the part ends at one or at the
    row's end; what's steered in is joined line to line inside Hermes'
    wrapper, so there a line's end is enough."""
    if not isinstance(content, str):
        return False
    steered = content.startswith("[OUT-OF-BAND")
    at = content.find(text)
    while at >= 0:
        end = at + len(text)
        after = content[end : end + 2]
        if (at == 0 or content[at - 1] == "\n") and (
            not after or after == "\n\n" or (steered and after[0] == "\n")
        ):
            return True
        at = content.find(text, at + 1)
    return False
