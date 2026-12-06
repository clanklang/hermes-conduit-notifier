"""Shared Pulse ledger values and record decoding."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

# An attempt's states (designs/proactivity.md 6.4.1). Only Hermes's rows move
# an attempt past ``submitted``; ``refused`` is inject_message saying False.
SUBMITTED = "submitted"


REFUSED = "refused"


NOT_ADMITTED = "not_admitted"


QUEUED = "queued"


RUNNING = "running"


DELIVERED = "delivered"


FAILED = "failed"


IN_FLIGHT = (SUBMITTED, QUEUED, RUNNING)


FINAL = (REFUSED, NOT_ADMITTED, DELIVERED, FAILED)


# Where memory has read each chat to: ``watermarks`` for chats as they
# happen, ``backfill_marks`` for a backfill of older history (same shape, plus
# the start of the window each mark belongs to: a mark from another window,
# say one written as a backfill was cancelled, counts as no mark).
MARKS = ("watermarks", "backfill_marks")


def _check_marks(marks: str) -> None:
    if marks not in MARKS:  # named into SQL
        raise ValueError(f"unknown marks table {marks!r}")


# A report's item on its own card (pulse_learning.add_noticed_cards).
NOTICED = "noticed"


# A lesson that forgets what learning holds about something (pulse_learning.reset).
RESET = "reset"


# A thumbs down's reason that says only the timing was wrong
# (pulse_learning.WRONG_TIME): its card keeps no thumb signal.
WRONG_TIME = "wrong_time"


# Why an item memory learned after its time had passed is closed (pulse_memory.LATE_S).
LATE_BY = "expiry: learned after its time had passed"


# The level of a card held for a moment (pulse_places): off the Pulse screen
# until it comes up.
MOMENT = "moment"


ITEM_COLUMNS = (
    "profile",
    "chat_id",
    "message_id",
    "kind",
    "text",
    "evidence",
    "explicit",
    "due",
    "due_at",
    "mentioned_at",
    "recorded_at",
    "valid_from",
    "every_year",
    "occasion",
    "from_inbox",
    "sender",
    "place_words",
    "place_on",
)

CARD_COLUMNS = (
    "kind",
    "item_id",
    "level",
    "title",
    "quote",
    "news",
    "why",
    "profile",
    "chat_id",
    "chat_title",
    "message_id",
    "topic",
    "brief",
    "created_at",
    "learned",
    "place",
    "band",
    "looked",
    "proposal",
    "moment",
    "look",
    "subject",
)


# The suggestion columns a tap moves (PulseStore.swap_proposal).
_PROPOSAL_MOVES = ("state", "change_id", "undo_id", "decided_at", "asked_at", "undo_at")


LESSON_COLUMNS = ("kind", "what", "value", "profile", "chat_id", "card_id", "cause", "created_at")


CANDIDATE_COLUMNS = (
    "origin",
    "item_id",
    "kind",
    "profile",
    "chat_id",
    "source",
    "area",
    "due_at",
    "actionable",
    "value",
    "bring_up",
    "skip",
    "text",
    "why",
    "decision",
    "rank",
    "asked",
    "band",
    "place",
    "score",
    "factor",
    "floor",
    "level",
    "ref",
    "pick",
    "subject",
)


# Who closed a card's item when the user marked it Done (pulse_learning.DONE_BY's "user").
USER = "user"


# Who marked a card done when a chat showed it done (card_done's done_by).
PULSE = "pulse"


# Who closed a card when a later pick said its incident was over (pulse_picks:
# the job recovered, the parcel came): not the user's Done, and not a sign
# the same words are dealt with, so the next incident's card can say them.
INCIDENT = "incident"


def _listed(conn: Any, key: str) -> list[str]:
    """A list setting's entries, as strings ([] when unset or not a list)."""
    found = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    value = json.loads(found["value_json"]) if found else None
    return [str(entry) for entry in value] if isinstance(value, list) else []


# text_sha of an attempt whose whole text was gone before digests were kept.
UNKNOWN_DIGEST = "unknown"


def text_digest(text: str) -> str:
    """An attempt's whole text as ``text_sha`` keeps it (room_memory reads it),
    without the whitespace around it: Hermes hands a provider the person's last
    message stripped (notifier #652)."""
    return hashlib.sha256(text.strip().encode("utf-8", "surrogatepass")).hexdigest()


def _check_columns(row: dict, allowed: tuple) -> None:
    unknown = set(row) - set(allowed)
    if unknown:  # named into SQL
        raise ValueError(f"unknown columns {sorted(unknown)!r}")


def close_time(value: Any) -> float:
    """An item's ``closed_at`` as a number: 0.0 for none, or for one stored
    as text (something outside Pulse wrote one on a host; Eric, 2026-11-08),
    which counts as long ago rather than failing whatever reads it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _same_host(a: Any, b: Any) -> bool:
    """Whether two lease owners (``host:pid``) name the same host."""
    return str(a).rpartition(":")[0] == str(b).rpartition(":")[0]


def _proposal(row: sqlite3.Row) -> dict:
    proposal = dict(row)
    try:
        fields = json.loads(proposal["fields"])
    except (TypeError, ValueError):
        fields = {}
    proposal["fields"] = fields if isinstance(fields, dict) else {}
    return proposal


def card_moment(card: dict) -> dict[str, Any]:
    """What a card held for a moment waits for (cards.moment, pulse_places):
    {"place_id", "place", "kind", "on", "until"}; once a moment reached it,
    "reached_at" and "at" (when the user got there or left); once its turn
    is on its way, "attempt". {} for a card that waits for nothing."""
    try:
        value = json.loads(card.get("moment") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def looked_labels(value: Any) -> list[str]:
    """A stored list of what a Pulse turn looked up (attempts.looked,
    cards.looked); [] for none or one that can't be read."""
    try:
        labels = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    return [label for label in labels if isinstance(label, str)] if isinstance(labels, list) else []
