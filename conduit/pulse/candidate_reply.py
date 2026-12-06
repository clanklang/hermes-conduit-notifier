"""Ground model reply entries in items, reminders and events Pulse read."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from typing import Any

from . import pulse_candidates as _runtime
from . import pulse_dates as dates
from . import pulse_picks
from . import pulse_report as report


def parse(reply: Any, gathered: report.Gathered, drawn: Sequence[str] = ()) -> list[dict]:
    """The candidates the model's ``reply`` gives, as journal rows
    (pulse_store.CANDIDATE_COLUMNS) not yet decided, in its order: the
    remembered items it answered for, one each; those it was shown and said
    nothing about (UNANSWERED); what else it found, up to MAX_FOUND; then
    the remembered items that rest (RESTING), never shown to it."""
    reply = reply if isinstance(reply, dict) else {}
    shown = {item["id"]: item for item in gathered.shown}
    rows, answered = [], set()
    for entry in _entries(reply.get("remembered")):
        item = shown.get(_ref(entry.get("ref")))
        if item is None or item["id"] in answered:
            continue
        answered.add(item["id"])
        rows.append(
            with_pick(
                remembered_row(item, entry),
                entry,
                jobs=gathered.jobs,
                drawn=drawn,
                health=gathered.jobs_health,
            )
        )
    rows += [
        {**remembered_row(item, {}), "decision": _runtime.UNANSWERED}
        for item in gathered.shown
        if item["id"] not in answered
    ]
    found = [
        with_pick(
            row, entry, jobs=gathered.jobs, drawn=drawn, shown=shown, health=gathered.jobs_health
        )
        for row, entry in (
            (found_row(entry, gathered.chats, gathered.zone, follows=gathered), entry)
            for entry in _entries(reply.get("found"))
        )
        if row
    ]
    rows += found[: _runtime.MAX_FOUND]
    rows += [
        {**remembered_row(item, {}), "skip": why, "decision": _runtime.RESTING}
        for item, why in gathered.resting
    ]
    return rows


def subject_of(
    row: dict,
    entry: dict,
    *,
    jobs: dict[str, str] | None = None,
    shown: dict[int, dict] | None = None,
) -> str:
    """A candidate's lasting subject (pulse_picks): its remembered item
    ("item:<id>"), its reminder or calendar entry (its ref), the scheduled
    job its "job" (or "subject") key names, or a remembered item a found
    entry's "#n" names among those shown; "" for none (never a guess)."""
    if row.get("origin") == _runtime.MEMORY and row.get("item_id") is not None:
        return f"item:{row['item_id']}"
    ref = str(row.get("ref") or "")
    if ref.startswith((REMINDER, EVENT)):
        return ref
    for key in (entry.get("job"), entry.get("subject")):
        key = str(key or "").strip().lower()
        if key in (jobs or {}):
            return (jobs or {})[key]
    said = _ref(str(entry.get("subject") or "").lstrip("#"))
    if said is not None and said in (shown or {}):
        return f"item:{said}"
    return ""


def with_pick(
    row: dict,
    entry: dict,
    *,
    jobs: dict[str, str] | None = None,
    drawn: Sequence[str] = (),
    shown: dict[int, dict] | None = None,
    health: dict[str, str] | None = None,
) -> dict:
    """``row`` with its subject and, when the model brings it up or wrote it
    a line, its pick (pulse_picks.parse, its words the row's), as the
    journal keeps them: what learning brings up that the model didn't is
    drawn from its pick too. A pick that calls a job failing while ``health``
    (the report's job list, by lasting subject) shows it fine is left out
    (``skip``), not brought up (pulse_picks.unbacked_failing)."""
    row["subject"] = subject_of(row, entry, jobs=jobs, shown=shown)
    if row.get("bring_up") or pulse_picks.clip(entry.get("line"), pulse_picks.LINE_LIMIT):
        if pulse_picks.from_calendar(row["subject"]) and isinstance(entry.get("actions"), list):
            # Matched to a calendar entry by its title too, not only its key:
            # its buttons are filtered before the cap, as parse does by key.
            entry = {**entry, "actions": pulse_picks.off_calendar(entry["actions"])}
        pick, why = pulse_picks.parse(entry, drawn_types=drawn, line=str(row.get("text") or ""))
        if pick is not None:
            pick["line"] = (
                pulse_picks.clip(str(row.get("text") or ""), pulse_picks.LINE_LIMIT) or pick["line"]
            )
            if why:
                pick["dropped"] = why
            unbacked = pulse_picks.unbacked_failing(row["subject"], pick, health or {})
            if unbacked:
                # The report's own record shows the job running fine. A failed
                # tool call in a chat is not a failing job, and a card saying
                # otherwise asks the user to fix what isn't broken.
                row["skip"] = unbacked
                return row
            row["pick"] = pulse_picks.dumps(pick)
    return row


def _entries(value: Any) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def remembered_row(item: dict, entry: dict) -> dict:
    """A remembered item as a journal row not yet decided, with what the
    model said about it (``entry``, {} for nothing). A deadline from the
    Shortcuts inbox comes from there, whatever its area, as the look ahead
    has it (pulse_ahead.date_row), so what Pulse learns about one counts
    for the rest."""
    inbox = bool(item.get("from_inbox"))
    return {
        "origin": _runtime.MEMORY,
        "item_id": item["id"],
        "kind": item["kind"],
        "profile": item["profile"],
        "chat_id": item["chat_id"],
        "source": "inbox" if inbox else "chat",
        "area": "" if inbox else _choice(entry.get("area"), _runtime.AREAS),
        "due_at": item["due_at"],
        "actionable": _flag(entry.get("actionable")),
        "value": _value(entry.get("value")),
        "bring_up": entry.get("bring_up") is True,
        "skip": _skip(entry.get("skip")),
        "text": _line(entry.get("line"), ref=item["id"])
        or _runtime._clip(item["text"], _runtime.TEXT_LIMIT),
        "why": _runtime._clip(entry.get("why"), _runtime.WHY_LIMIT),
        "asked": None,
    }


def found_row(
    entry: dict,
    chats: dict[str, tuple[str, str]],
    zone: tzinfo | None = None,
    *,
    follows: report.Gathered | None = None,
    events: dict[str, dict] | None = None,
    upcoming: Sequence[dict] = (),
    reminders: dict[str, dict] | None = None,
) -> dict | None:
    """Something else the model found (``entry``) as a journal row not yet
    decided, its chat looked up by key in ``chats``; None when it gives
    nothing to say. A next step (pulse_report.NEXT) is kept only when its
    "after" names an item ``follows`` lists as done (its #number) or an
    event it lists as ended (its key): its "ref" says which, and one after
    an item points at that item's chat when it names none. Any other one
    about an open reminder ``follows`` (or ``reminders``) lists (its "reminder" key) has that
    reminder's REMINDER ref; else one about a calendar entry, by its "event"
    key among those ``follows`` (or ``events``) lists or by the entry's
    title in what it says (``upcoming``, the next two weeks), that entry's
    EVENT ref."""
    text = _line(entry.get("line"))
    if not text:
        return None  # nothing it would say
    kind = str(entry.get("kind") or "").strip().lower()
    where = chats.get(str(entry.get("chat") or "").strip().lower())
    profile, chat_id = where or ("", "")
    source = "chat" if where else _choice(entry.get("source"), _runtime.SOURCES)
    ref, on = "", None
    if kind == report.NEXT:
        after = _after(entry.get("after"), follows)
        if after is None:
            return None  # it follows nothing listed: a tip, not a next step
        ref, done = after
        if done is not None and not where and done["chat_id"]:
            profile, chat_id, source = done["profile"], done["chat_id"], "chat"
        elif done is None and not where:
            source = "calendar"
    elif follows is not None or reminders:
        listed_reminders = follows.reminders if follows is not None else reminders or {}
        # A pick names it as its "subject" too (pulse_picks.PICK_RULES).
        reminder = listed_reminders.get(
            str(entry.get("reminder") or entry.get("subject") or "").strip().lower()
        ) or (
            _reminder_named(listed_reminders, text, entry.get("why"))
            if source == "reminders"
            else None
        )
        if reminder is not None and str(reminder.get("id") or ""):
            ref, source = reminder_ref(reminder), "reminders"
            on = _phone_due(reminder.get("due"), zone)
    if not ref and kind != report.NEXT:
        if follows is not None:
            events, upcoming = follows.events, follows.upcoming
        listed = events or {}
        event = listed.get(str(entry.get("event") or entry.get("subject") or "").strip().lower())
        if event is not None:
            source = source if where else "calendar"  # a chat it named stays its source
        else:  # by its title: the model's source stands
            event = _event_named(
                [*listed.values(), *upcoming],
                _due(entry.get("due"), zone),
                zone,
                text,
                entry.get("why"),
            )
        if event is not None:
            ref = event_ref(event)
            on = _due(dates.event_day(event, zone), zone)
    # An entry's day, as its ref says; a reminder's due as the phone has it.
    due = on if ref.startswith(EVENT) or on is not None else _due(entry.get("due"), zone)
    row = {
        "origin": _runtime.MODEL,
        "item_id": None,
        "kind": kind if kind in report.LIST_KINDS else "other",
        "profile": profile,
        "chat_id": chat_id,
        "source": source,
        "area": _choice(entry.get("area"), _runtime.AREAS),
        "due_at": due,
        "actionable": _flag(entry.get("actionable")),
        "value": _value(entry.get("value")),
        "bring_up": entry.get("bring_up") is True,
        "skip": _skip(entry.get("skip")),
        "text": text,
        "why": _runtime._clip(entry.get("why"), _runtime.WHY_LIMIT),
        "asked": _flag(entry.get("asked")),
    }
    if ref:
        row["ref"] = ref
    return row


def _reminder_named(reminders: dict[str, dict], *said: Any) -> dict | None:
    """The one listed reminder whose title ``said`` has in it, for an entry
    from the reminders that gave no key (or one not listed); None for none
    or more than one."""
    words = " ".join(str(part or "") for part in said).casefold()
    named = [
        reminder
        for reminder in reminders.values()
        if str(reminder.get("title") or "").strip()
        and str(reminder["title"]).strip().casefold() in words
    ]
    return named[0] if len(named) == 1 else None


def _event_named(
    events: Sequence[dict], due: float | None, zone: tzinfo | None, line: str, *said: Any
) -> dict | None:
    """The one calendar entry whose title's words (at least two) are all in
    the ``line`` and what else is ``said``, on the day the line is due
    (``due``), or, when it gives no day, with the title at least half the
    line's words; the occurrence on that day, else the soonest. None for
    none or more than one entry."""
    words = set(_words(" ".join(str(part or "") for part in (line, *said))))
    day = datetime.fromtimestamp(due, zone or UTC).date().isoformat() if due is not None else ""
    named: dict[str, list[dict]] = {}
    for event in events:
        title = _words(event.get("title"))
        if (
            len(title) >= 2
            and sum(map(len, title)) >= 6
            and set(title) <= words
            and event.get("id")
        ):
            named.setdefault(str(event["id"]), []).append(event)
    if day:
        named = {
            key: [event for event in found if dates.event_day(event, zone or UTC) == day]
            for key, found in named.items()
        }
        named = {key: found for key, found in named.items() if found}
    else:
        size = len(_words(line))
        named = {
            key: found
            for key, found in named.items()
            if 2 * len(_words(found[0].get("title"))) >= size
        }
    if len(named) != 1:
        return None
    return sorted(next(iter(named.values())), key=lambda event: str(event.get("start") or ""))[0]


def _words(text: Any) -> list[str]:
    return re.findall(r"\w+(?:'\w+)?", str(text or "").casefold().replace("\u2019", "'"))


def reminder_ref(reminder: dict) -> str:
    """A phone reminder's REMINDER ref."""
    return f"{REMINDER}{_runtime._clip(str(reminder['id']), 200)}"


def event_ref(event: dict) -> str:
    """A calendar entry's EVENT ref: its id and its day, so each occurrence
    of a repeating one is its own."""
    return f"{EVENT}{_runtime._clip(str(event['id']), 200)}:{str(event.get('start') or '')[:10]}"


# A next step's "ref" (the journal's): what it follows.
AFTER_ITEM, AFTER_EVENT = "after:item:", "after:event:"


# Any other found candidate's: the phone's open reminder or calendar entry
# it's about. One
# reminder gets one card, however often it's moved: none again within
# REMINDER_AGAIN_S of the last, and none while it's open once the user put
# its card away for good or rated it not useful (``decide``). Those it was
# put away for are kept by ref (REMINDERS_AWAY, the last AWAY_KEPT added), so
# the journal's and the cards' pruning don't bring it back.
REMINDER = "reminder:"


# A calendar entry is the same (Eric, 2026-10-29: three cards for one
# birthday on the calendar): one card, none again within REMINDER_AGAIN_S.
EVENT = "event:"


REMINDER_AGAIN_S = 7 * 86400.0


# A thing whose card is still open comes up again only on its day (still_open).
DUE_AGAIN_S = 86400.0


REMINDERS_AWAY = "reminders_away"


AWAY_KEPT = 500


def _after(value: Any, follows: report.Gathered | None) -> tuple[str, dict | None] | None:
    """What a next step's "after" names among what ``follows`` lists: an
    item done (#12, or 12) or an event that ended (e1), as its journal ref
    and the done item (None for an event); None when it names neither, or
    an event with no id to name."""
    if follows is None:
        return None
    key = str(value or "").strip().lower().lstrip("#")
    event = follows.ended.get(key)
    if event is not None:
        event_id = _runtime._clip(str(event.get("id") or ""), 200)
        return (f"{AFTER_EVENT}{event_id}", None) if event_id else None
    number = _ref(value)
    done = follows.done.get(number) if number is not None else None
    return (f"{AFTER_ITEM}{number}", done) if done is not None else None


_DUE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?")


def _phone_due(value: Any, zone: tzinfo | None) -> float | None:
    """When a phone reminder is due, from its "due" as the sync keeps it
    (an ISO time with its offset, or a day, due at its end); None for none."""
    text = str(value or "").strip()
    if len(text) <= 10:
        return _due(text, zone)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=zone or UTC)).timestamp()


def _due(value: Any, zone: tzinfo | None) -> float | None:
    """When a found candidate is due, from the model's "YYYY-MM-DD" (the end
    of that day) or "YYYY-MM-DDTHH:MM", local to ``zone``; None for
    anything else."""
    text = value.strip() if isinstance(value, str) else ""
    if not _DUE.fullmatch(text):
        return None
    try:
        when = datetime.strptime(
            text.replace(" ", "T"), "%Y-%m-%dT%H:%M" if len(text) > 10 else "%Y-%m-%d"
        )
    except ValueError:
        return None
    if len(text) == 10:
        when = when.replace(hour=23, minute=59)
    return when.replace(tzinfo=zone or UTC).timestamp()


def _ref(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() and 0 <= value < 1e9 else None
    text = str(value or "").strip().lstrip("#")
    return int(text) if text.isdecimal() and len(text) <= 9 else None


def _value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = math.floor(float(value) + 0.5)  # half up: 2.5 is 3, as 3.5 is 4
    except (ValueError, OverflowError):
        return None
    return number if 1 <= number <= 5 else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _skip(value: Any) -> str:
    word = _runtime._clip(value, 40).lower().strip(" .")
    return word if word in _runtime.SKIPS else "other" if word else ""


def _choice(value: Any, options: Sequence[str]) -> str:
    word = _runtime._clip(value, 40).lower()
    return word if word in options else ""


# "1. [date] text #12": a model may write the line as a report line anyway.
_NUMBER = re.compile(r"^(?:[-*•]\s+)?(?:\d{1,2}[.)]\s+)?")


_KIND = re.compile(r"^\[([A-Za-z -]{1,20})\]\s*")


def _line(value: Any, *, ref: int | None = None) -> str:
    """What the model would say, as one clean line: without a list number
    or a leading [kind], and for a remembered item (``ref``) without the
    "#n" the report line adds back."""
    text = _NUMBER.sub("", _runtime._clip(value, _runtime.TEXT_LIMIT), count=1)
    kind = _KIND.match(text)
    if kind and kind.group(1).strip().lower() in report.KINDS:
        text = text[kind.end() :]
    if ref is not None:
        text = re.sub(rf"\s*#{ref}\W*$", "", text)
    return text.strip()
