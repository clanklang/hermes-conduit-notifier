"""Text a call shows: outcome notes and ring events."""

from __future__ import annotations

import logging
from typing import Any

from ... import (  # ty: ignore[import-not-found]
    session_titles,
)
from ...events import push_event  # ty: ignore[import-not-found]
from . import calls

logger = logging.getLogger("hermes.plugins.conduit_push")


def outcome_note(session_id: str) -> str | None:
    """What this turn of ``session_id`` should know about calls the user
    declined or didn't answer since its last turn, once. Never raises: a
    hook calls this."""
    if not session_id:
        return None
    try:
        store = calls._store(calls.get_hermes_home())
        taken = store.take_outcomes(session_id)
        now = store.clock()
        return "\n".join(_outcome_line(entry, now) for entry in taken) or None
    except Exception:
        logger.warning("Conduit could not read call outcomes for this turn", exc_info=True)
        return None


def _outcome_line(entry: dict[str, Any], now: float) -> str:
    ago = _ago(now - entry["at"])
    if entry["outcome"] == "declined":
        what = f"the user declined the phone call you placed {ago}"
    else:
        what = f"the phone call you placed {ago} went unanswered"
    if entry["reason"]:
        what += f' (you were calling to say: "{_quoted(entry["reason"])}")'
    elif entry["title"]:
        what += f' (about "{_quoted(entry["title"])}")'
    elif entry["kind"] == "approval":
        what += " (about an approval you were waiting for)"
    elif entry["kind"] == "question":
        what += " (about a question you asked them)"
    return f"[Conduit: {what}. They haven't heard what you called about; if it still matters, tell them.]"


# What a reason or title can't carry into the note: it can't close the quote
# or the bracket around it.
_QUOTED = str.maketrans({'"': "'", "[": "(", "]": ")"})


def _quoted(text: str) -> str:
    return "".join(char for char in text.translate(_QUOTED) if char.isprintable())


def _ago(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 2:
        return "just now"
    if minutes < 90:
        return f"{minutes} minutes ago"
    return f"about {int(minutes / 60 + 0.5)} hours ago"


def call_event(
    watch: dict[str, Any], outcome: str, *, session_id: str, profile: str
) -> dict[str, Any]:
    title = str(watch.get("title") or "")
    reason = str(watch.get("reason") or "")
    subject = f"“{title}”" if title else "Your job"
    given = session_titles.bot_name()
    name = session_titles.shown_name(given, profile)
    if outcome in ("approval", "question"):
        lead = (
            f"{name} needs your OK" if outcome == "approval" else f"{name} has a question for you"
        )
        body = f"{lead}: {reason}" if reason else f"{lead}."
    elif watch.get("origin") == "alert":
        body = f"{name} ran into a problem with your request."
    else:
        # What Hermes said it calls about, else how the job ended.
        body = (
            reason
            or {
                "done": f"{subject} finished.",
                "failed": f"{subject} failed.",
                "stopped": f"{subject} stopped before finishing.",
            }[outcome]
        )
    call = {"id": watch["id"], "kind": outcome, "title": title, "session_ids": watch["session_ids"]}
    if reason:
        call["reason"] = reason
    if watch.get("origin") == "alert":
        call["origin"] = "alert"
    return push_event(
        "call.requested",
        # From the watch: a resend of this call is the same event to the relay.
        identifier=f"call:{watch['id']}",
        session_id=session_id,
        profile=profile,
        profile_name=given,
        title=calls.CALL_TITLE.format(name=name),
        title_label="call.requested",
        body=body,
        call=call,
    )


def call_delivery(answer: Any) -> str:
    """Where the relay says a call went, for the host's log: a call that
    rang nowhere is told apart from one that rang, without the phone's trace."""
    answer = answer if isinstance(answer, dict) else {}
    if answer.get("duplicate") is True:
        # A retry of a request the relay already sent: it went the first time.
        return "already sent (a retry of the same call)"
    if answer.get("delivered") is False:
        return "not sent: the paired iPhone turned off notifications of this kind"
    if answer.get("rang") is not True:
        return (
            'sent as a "Hermes wants to talk" notification: the relay didn\'t ring the paired iPhone '
            "(Ring like a phone call is off, Conduit hasn't registered it, or Apple refused the ring; "
            "the relay's log says which)"
        )
    if answer.get("watch") is True:
        return "rang the paired iPhone, and sent the ring to its Apple Watch (the relay's log says if Apple refused it)"
    if answer.get("watch") is False:
        return "rang the paired iPhone; no Apple Watch rings for it"
    return "rang the paired iPhone"
