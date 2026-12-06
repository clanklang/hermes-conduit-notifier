"""Normalize structured pick facts and calendar references."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ... import card_schema  # ty: ignore[import-not-found]
from . import pulse_picks as _runtime

REPEAT_SHARE = 0.6


# Fewer words than this (stop words aside): dropped only when every one is in the line.
SHORT_DETAIL = 5


_PLAIN_NUMBER = re.compile(r"[+-]?(\d+|\d{1,3}(,\d{3})+)(\.\d+)?")


def _number(value: Any) -> float | int | None:
    """A finite number, or a string that's only one ("91", "1,204.5"), as
    an int when it's whole; None otherwise. A comma is read only as a
    thousands mark between groups of three: "1.204,50" could be 1204.5 or
    1.2045, so it's no number here rather than a wrong one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not _PLAIN_NUMBER.fullmatch(value.strip()):
            return None
        value = float(value.strip().replace(",", ""))
    if not isinstance(value, (int, float)):
        return None
    try:
        # A whole number too big for a float is no number a card can show.
        if not math.isfinite(float(value)):
            return None
    except OverflowError:
        return None
    return int(value) if float(value).is_integer() and abs(value) < 1e15 else float(value)


def _facts(shape: str, facts: Any, drawn_types: Sequence[str]) -> tuple[dict | None, str]:
    """``facts`` checked for ``shape``: (the facts kept, "") or (None, why
    they don't hold up)."""
    if shape == _runtime.PLAIN:
        return {}, ""
    if shape in _runtime.GATED_SHAPES and shape not in drawn_types:
        return None, "shape_not_drawn"
    if not isinstance(facts, dict):
        return None, "no_facts"
    if shape == "date":
        day = _runtime._day(facts.get("day"))
        if not day:
            return None, "bad_day"
        whose = _runtime._text(facts.get("whose"), _runtime.FACT_LIMIT)
        # "your" or "the user" names nobody: the tile shows only a name.
        return {
            "day": day,
            "what": _runtime._text(facts.get("what"), _runtime.FACT_LIMIT),
            "whose": ""
            if re.sub(r"['\u2019]s$", "", whose.lower().strip(" .")) in _runtime.NOBODY
            else whose,
        }, ""
    if shape == "due":
        due = _runtime._day(facts.get("due"), clock=True)
        if not due:
            return None, "bad_due"
        noticed = _runtime._day(facts.get("noticed"))
        # Noticed the day it's due, a bar from it to the due day says nothing.
        return {"due": due, **({"noticed": noticed} if noticed and noticed < due[:10] else {})}, ""
    if shape == "runs":
        results = facts.get("results")
        if (
            not isinstance(results, list)
            or not results
            or any(r not in _runtime.RUN_RESULTS for r in results)
        ):
            return None, "bad_runs"
        return {
            "job": _runtime._text(facts.get("job"), _runtime.FACT_LIMIT),
            "results": list(results[-_runtime.MAX_RUNS :]),
        }, ""
    if shape == "promise":
        said = _runtime._text(facts.get("said"), _runtime.SAY_LIMIT)
        if not said:
            return None, "no_words"
        return {
            "said": said,
            **{
                key: _runtime._text(facts.get(key), _runtime.FACT_LIMIT)
                for key in ("person", "where", "when")
            },
        }, ""
    if shape == "status":
        label, state = _runtime._text(facts.get("label"), _runtime.FACT_LIMIT), facts.get("state")
        if not label or state not in _runtime.STATES:
            return None, "bad_status"
        return {"label": label, "state": state}, ""
    if shape == "steps":
        names, at = facts.get("names"), facts.get("at")
        if (
            not isinstance(names, list)
            or not 2 <= len(names) <= _runtime.MAX_STEPS
            or not all(isinstance(n, str) and n.strip() for n in names)
            or not isinstance(at, int)
            or isinstance(at, bool)
            or not 0 <= at < len(names)
        ):
            return None, "bad_steps"
        return {"names": [_runtime._text(n, 40) for n in names], "at": at}, ""
    if shape == _runtime.NUMBER:
        label, value = (
            _runtime._text(facts.get("label"), _runtime.FACT_LIMIT),
            _number(facts.get("value")),
        )
        if not label or value is None:
            return None, "bad_number"
        kept: dict[str, Any] = {
            "label": label,
            "value": value,
            "unit": _runtime._text(facts.get("unit"), _runtime.UNIT_LIMIT),
        }
        for key in ("was", "limit"):
            if (number := _number(facts.get(key))) is not None:
                kept[key] = number
        if facts.get("better") in _runtime.BETTER:
            kept["better"] = facts["better"]
        return kept, ""
    if shape == _runtime.WAITING:
        person, what = (
            _runtime._text(facts.get("person"), _runtime.FACT_LIMIT),
            _runtime._text(facts.get("what"), _runtime.FACT_LIMIT),
        )
        if not person or not what:
            return None, "bad_waiting"
        since = _runtime._day(facts.get("since"))
        return {"person": person, "what": what, **({"since": since} if since else {})}, ""
    if shape == _runtime.FOUND:
        found = {
            key: _runtime._text(facts.get(key), _runtime.FACT_LIMIT)
            for key in ("asked", "answer", "where")
        }
        if not all(found.values()):
            return None, "bad_found"
        return found, ""
    if shape == _runtime.DRAWN:
        body = facts.get("body")
        kind = body.get("type") if isinstance(body, dict) else None
        if kind not in _runtime.DRAWN_TYPES or kind not in drawn_types:
            return None, "body_type"
        card = card_schema.normalize_card(body)
        card = card_schema.without_actions(card) if card is not None else None
        if card is None:
            return None, "bad_body"
        card.pop("live", None)
        return {"body": card}, ""
    return None, "unknown_shape"


def _url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if (
        not url
        or len(url) > 2000
        or not url.startswith(card_schema.OPEN_SCHEMES)
        or card_schema._OPEN_BANNED.search(url)
    ):
        return ""
    return url


# A calendar entry's key as the model gives it (pulse_report.phone_context)
# and as a card keeps it (pulse_candidates.EVENT), and the button words
# that would put it on, or check it against, the calendar it came from.
# Moving or cancelling it is a real step and stays.
_CALENDAR_SUBJECT = re.compile(r"v\d+")


CALENDAR_CARD_SUBJECT = "event:"


_ONTO_CALENDAR = re.compile(r"\b(?:calendar|schedule)\b|\bblock\b.*\btime\b", re.IGNORECASE)


# A reminder for the user (the entry has its own alerts), never one for
# someone else, such as a draft "Remind Mara to confirm". A keep-word in it
# ("Remind me to reschedule it") is still a reminder.
_REMINDER = re.compile(r"\bremind(?:ed|ing)? (?:me|us)\b|\breminders?\b", re.IGNORECASE)


_KEEPS_STEP = re.compile(
    r"\b(?:reschedul\w*|cancel\w*|mov(?:e|es|ed|ing)|shift\w*)\b", re.IGNORECASE
)


def _onto_calendar(action: Mapping[str, Any]) -> bool:
    if action.get("does") == _runtime.OPEN:  # a link to the entry only shows it
        return False
    # A draft's text is a message to someone else: their calendar, or a
    # reminder they're asked for, isn't the user's entry.
    words = " ".join(str(action.get(key) or "") for key in ("label", "say"))
    # A draft is a message to someone else: "Send Mara a reminder" is theirs.
    if action.get("does") != _runtime.DRAFT and _REMINDER.search(words):
        return True
    return bool(_ONTO_CALENDAR.search(words)) and not _KEEPS_STEP.search(words)


def from_calendar(subject: Any, event: Any = "") -> bool:
    """Whether a pick or card is about a calendar entry: by the model's key
    ("v1", as its subject or event) or by a card's "event:" subject."""
    for key in (subject, event):
        key = str(key or "").strip().lower()
        if _CALENDAR_SUBJECT.fullmatch(key) or key.startswith(CALENDAR_CARD_SUBJECT):
            return True
    return False


def off_calendar(actions: Any) -> list:
    """``actions`` without a button to put a calendar entry on the calendar
    it was read from."""
    return (
        [
            action
            for action in actions
            if not (isinstance(action, Mapping) and _onto_calendar(action))
        ]
        if isinstance(actions, list)
        else []
    )


# A meeting's join link in a calendar entry's link, place or notes: Teams,
# Zoom, Google Meet, Webex (Eric, 2026-12-03: a meeting card's Do it had
# nothing to do; Join does).
_MEETING_LINK = re.compile(
    r"https://(?:[\w-]+\.)?(?:teams\.microsoft\.com/l/meetup-join/|teams\.live\.com/meet/|zoom\.us/[jw]/|"
    r"meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}|[\w-]+\.webex\.com/(?:meet|join|[\w.-]+/j\.php))[^\s\"'<>]*",
    re.IGNORECASE,
)


JOIN = "Join"


def calendar_event_id(subject: Any) -> str:
    """The entry id in a card's "event:<id>:<day>" subject, "" for another."""
    text = str(subject or "")
    if not text.startswith(CALENDAR_CARD_SUBJECT):
        return ""
    rest = text[len(CALENDAR_CARD_SUBJECT) :]
    head, _, day = rest.rpartition(":")
    return head if head and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else rest


def meeting_link(event: Mapping[str, Any] | None) -> str:
    """The first join link in a calendar entry, "" when it has none."""
    if not event:
        return ""
    for key in ("url", "location", "notes"):
        found = _MEETING_LINK.search(str(event.get(key) or ""))
        if found:
            return _url(found.group(0).rstrip(".,;)>]"))
    return ""


def calendar_look(shown: dict, event: Mapping[str, Any] | None) -> dict:
    """A calendar entry's card as the feed shows it (Eric, 2026-12-03:
    calendar cards are reminders). With no named step (an ask), it's
    "reminder": the apps offer no Do it, only Done and Not now, since
    there's nothing to do but go; with a join link and room for a button,
    Join opens it."""
    actions = list(shown.get("actions") or [])
    if not any(
        action.get("does") == _runtime.ASK for action in actions if isinstance(action, Mapping)
    ):
        shown = {**shown, "reminder": True}
    link = meeting_link(event)
    if (
        link
        and len(actions) < _runtime.MAX_ACTIONS
        and not any(
            isinstance(action, Mapping) and action.get("does") == _runtime.OPEN
            for action in actions
        )
    ):
        shown = {
            **shown,
            "actions": [*actions, {"label": JOIN, "does": _runtime.OPEN, "url": link}],
        }
    return shown


JOB_SUBJECT = "job:"


FAILING_STATES = ("warn", "fail")


def unbacked_failing(subject: Any, pick: Any, health: Mapping[str, str]) -> str:
    """Why a pick's failing status or runs can't stand, "" when it can.

    ``health`` is what the report's job list said of each job it showed, by
    the job's lasting subject ("job:<profile>:<id>", pulse_report.cron_jobs):
    "" for one running fine, its ``job_health`` words for one that fails, and
    nothing for a job the list didn't show. A pick that names one as "warn" or
    "fail" while the list shows it fine read a failed tool call in a chat as a
    failing job — a read at a wrong path fails while the file is there.
    """
    if not isinstance(pick, Mapping):
        return ""
    facts = pick.get("facts")
    if not isinstance(facts, Mapping):
        return ""
    if pick.get("shape") == "status":
        failing = facts.get("state") in FAILING_STATES
    elif pick.get("shape") == "runs":
        # Runs that end in a failure say the job is failing now; ones that
        # end "ok" (a recovery) are fine against a healthy list.
        results = facts.get("results")
        failing = isinstance(results, list) and bool(results) and results[-1] == "fail"
    else:
        return ""
    if not failing:
        return ""
    key = str(subject or "")
    if not key.startswith(JOB_SUBJECT) or key not in health:
        return ""  # not a job the report listed: nothing to check it against
    return "" if health[key] else "unbacked_status"
