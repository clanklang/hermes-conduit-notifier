"""Collect coordination signals and track delivery in workstreams."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import work_store
from .coord_text import _short
from .coord_turns import hermes_own

logger = logging.getLogger(__name__)


REPORT_ITEMS = 4
# Messages to one workstream in an hour from turns the Bot Chat started
# itself: past it, two models answering each other are stopped and the user
# is told.
OWN_SENDS_PER_HOUR = 8
DELIVERY_WATCH_S = 6 * 3600.0
# The outbox rows whose words are the plugin's or the Bot Chat's, never the
# user's: a workstream's brief, what the Bot Chat or another bot sent, and
# the plugin's own continue and screen messages.
_OURS = ("start", "send", "answer", "continue", "screen")
_APP_TAPPED = "The user tapped "
_WORDS_AT = "words_at:"
_STEER_OPEN = re.compile(r"\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]")
_STEER_CLOSE = "[/OUT-OF-BAND USER MESSAGE]"


def reports(args: dict) -> bool:
    """Whether the call gave anything to report: a line with words in it."""
    for kind in ("found", "assumes", "changed"):
        raw = args.get(kind)
        if any(
            isinstance(item, str) and item.strip()
            for item in (raw if isinstance(raw, list) else [raw])[:REPORT_ITEMS]
        ):
            return True
    return False


def report(
    store: work_store.Store, work: work_store.Work, args: dict, session_id: Any
) -> tuple[int, str]:
    """Keeps a worker's found, assumes and changed lines (work_progress).
    Each is a line or a list of lines; a line it already reported isn't
    kept twice. How many were new, and what to say back when something was
    wrong with them."""
    kept = 0
    given: list[tuple[str, list]] = []
    for kind in ("found", "assumes", "changed"):  # all read before any is kept
        raw = args.get(kind)
        if raw is None or raw == "":
            continue
        items = raw if isinstance(raw, list) else [raw]
        if not all(isinstance(item, str) for item in items):
            return (
                0,
                f"{kind} takes a line of text, or a list of lines. Nothing was kept, and the checklist is as it was.",
            )
        given.append((kind, items))
    for kind, items in given:
        for item in items[:REPORT_ITEMS]:
            text = _short(item, work_store.EVENT_CHARS)
            if not text:
                continue
            key = f"{kind}:{work.ref}:{hashlib.sha1(text.lower().encode()).hexdigest()[:16]}"
            if store.event_add(
                work.ref, kind, "worker", text, source=f"session:{session_id}", key=key
            ):
                kept += 1
    return kept, ""


def read_user_words(home: Path, store: work_store.Store, work: work_store.Work) -> int:
    """Reads the user's own words from a workstream's saved messages into
    the ledger: its user rows since the last read, less everything the
    plugin put there (the outbox has each of those texts). Hermes joins a
    steer or a queued message to another sent at the same moment, so the
    plugin's words are taken out of a row rather than rows skipped. Rows
    with a display kind other than a steer aren't the user's, nor is an
    inactive copy of a queued message."""
    if not work.session_id or work.kind != "workstream":
        return 0
    path = Path(home) / "state.db"
    if not path.exists():
        return 0
    try:
        cursor = int(store.get_meta(_WORDS_AT + work.ref) or 0)
    except ValueError:
        cursor = 0
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return 0
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        active = " AND active = 1" if "active" in columns else ""
        kind = "display_kind" if "display_kind" in columns else "NULL"
        stamp = "timestamp" if "timestamp" in columns else "0"
        rows = db.execute(
            f"SELECT id, content, {kind}, {stamp} FROM messages WHERE session_id = ? AND "
            f"role = 'user'{active} AND id > ? ORDER BY id LIMIT 200",
            (work.session_id, cursor),
        ).fetchall()
    except sqlite3.Error:
        return 0
    finally:
        db.close()
    if not rows:
        return 0
    ours = [
        row["text"]
        for sent_kind in _OURS
        for row in store.outbox_rows(work.ref, sent_kind)
        if row["text"]
    ]
    ours += [
        row["text"]
        for row in store.outbox_rows(work.ref, "user_send")
        if row["text"].startswith(_APP_TAPPED)
    ]
    ours.sort(
        key=len, reverse=True
    )  # a brief sent again with words after it, before those words alone
    kept = 0
    for row_id, content, display_kind, stamp in rows:
        if not isinstance(content, str) or display_kind not in (None, "steer"):
            continue
        if display_kind != "steer" and hermes_own(content):
            continue  # a steer is the user's, whatever it starts with
        text = content
        if display_kind == "steer":
            text = _STEER_OPEN.sub("", text).replace(_STEER_CLOSE, "")
        for own in ours:
            text = text.replace(own, "\n")
        words = " ".join(text.split())
        if not words:
            continue
        at = float(stamp) if isinstance(stamp, (int, float)) and stamp else time.time()
        # By its words and when it was written: a compaction that copies the
        # row under a new id doesn't bring it up again.
        key = f"user:{work.ref}:{int(at)}:{hashlib.sha1(words.encode()).hexdigest()[:16]}"
        if store.event_add(
            work.ref,
            "user",
            "user",
            _short(words, work_store.EVENT_CHARS),
            source=f"message:{row_id}",
            key=key,
            at=at,
        ):
            kept += 1
    store.set_meta(_WORDS_AT + work.ref, str(rows[-1][0]))
    return kept


def sent(
    store: work_store.Store, work: work_store.Work, text: str, item: str, outcome: str, own: bool
) -> None:
    said = {
        "started": "it started a turn with it",
        "redirected": "it interrupted its turn for it",
        "steered": "added to the turn it was working on",
        "queued": "queued behind its turn",
        "answered": "taken as the answer to its question",
    }.get(outcome, outcome)
    try:
        store.event_add(
            work.ref,
            "sent",
            "coordinator",
            _short(text, work_store.EVENT_CHARS),
            source=f"outbox:{item}" + (":own" if own else ""),
            key=f"sent:{item}" if item else "",
            detail=said,
        )
    except sqlite3.Error:
        logger.debug("conduit_push: couldn't keep a send in the ledger", exc_info=True)


def check_deliveries(
    home: Path,
    store: work_store.Store,
    work: work_store.Work,
    in_transcript: Callable[[Path, str, str], bool],
) -> None:
    """Marks the sends Hermes took that now show in the workstream's saved
    messages. Hermes saves a steer after the tool batch it landed behind and
    a queued message when its turn starts, so this is asked again later."""
    if not work.session_id:
        return
    for row in store.outbox_undelivered(work.ref, time.time() - DELIVERY_WATCH_S):
        sessions = {row["target"], work.session_id} - {""}
        if any(in_transcript(home, session, row["text"]) for session in sessions):
            store.outbox_delivered(row["id"])


def too_many_own_sends(store: work_store.Store, ref: str) -> int:
    """How many messages turns the Bot Chat started itself sent this
    workstream in the last hour, when that's the limit; else 0."""
    count = store.own_sends_since(ref, time.time() - 3600.0)
    return count if count >= OWN_SENDS_PER_HOUR else 0
