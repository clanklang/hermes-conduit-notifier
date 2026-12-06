"""Parse and normalize date and deadline entries from the look-ahead reply."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, tzinfo
from datetime import time as clock
from typing import TYPE_CHECKING, Any

from . import pulse_ahead as _runtime
from . import pulse_candidates as candidates
from . import pulse_dates, pulse_picks
from . import pulse_places as places
from . import pulse_report as report
from . import pulse_spots as spots
from . import pulse_store as store

if TYPE_CHECKING:
    from .ahead_context import Looked


def _remembered(pulse_store: store.PulseStore, zone: tzinfo, now: float) -> list[dict]:
    """What Pulse remembers that the look ahead reads, as the report's list
    has it (pulse_report.remembered_items): the items due in the next DAYS
    days, then those with no date. Not the facts about a yearly date, nor
    the deadlines from the inbox: those are the dates' own sections."""
    today = pulse_dates.local_today(zone, now)
    start = datetime.combine(today, clock(), tzinfo=zone).timestamp()
    end = _day_end(today + timedelta(days=_runtime.DAYS), zone)
    return [
        item
        for item in report.remembered_items(pulse_store, now)[0]
        if not item.get("every_year")
        and not item.get("from_inbox")
        and (item["due_at"] is None or start <= item["due_at"] <= end)
    ]


def _day_end(day: date, zone: tzinfo) -> float:
    return datetime.combine(day, clock(23, 59), tzinfo=zone).timestamp()


def parse(reply: Any, looked: Looked, *, zone: tzinfo, drawn: Sequence[str] = ()) -> list[dict]:
    """The look ahead's candidates, as journal rows (pulse_store.
    CANDIDATE_COLUMNS) not yet decided: every date at a lead time today, in
    the model's words where it answered for one (``reply``) and in code's
    where it didn't; then what else it found, up to MAX_AHEAD, a remembered
    item by its number. One the model held for a saved place Pulse offered
    carries it as "moment" (``_held``), for ``decide``."""
    reply = reply if isinstance(reply, dict) else {}
    due_now = {entry.ref: entry for entry in looked.due}
    rows, answered = [], set()
    for entry in _entries(reply.get("dates")):
        found = looked.dates.get(str(entry.get("ref") or "").strip().upper())
        if found is None or found.ref not in due_now or found.ref in answered:
            continue
        answered.add(found.ref)
        rows.append(
            _held(date_pick(date_row(found, entry, zone), found, entry, zone), entry, looked)
        )
    rows += [
        date_pick(date_row(found, {}, zone), found, {}, zone)
        for found in looked.due
        if found.ref not in answered
    ]
    others, items = [], set()
    for entry in _entries(reply.get("ahead")):
        item = looked.items.get(_number(entry.get("ref")))
        if item is not None:
            if item["id"] in items:
                continue
            items.add(item["id"])
            row: dict | None = candidates.remembered_row(item, entry)
        else:
            row = candidates.found_row(
                entry,
                {},
                zone,
                events=looked.events,
                upcoming=looked.upcoming,
                reminders=looked.reminders,
            )
        if row is not None:
            row = candidates.with_pick(row, {**entry, "incident": None}, drawn=drawn)
            others.append(_held(row, entry, looked))
    return rows + others[: _runtime.MAX_AHEAD]


def date_pick(row: dict, entry: pulse_dates.Coming, said: dict, zone: tzinfo) -> dict:
    """A yearly date's or a deadline's row with its pick, drawn from what
    Pulse knows of it (a calendar tile for a date, a bar to its day for a
    deadline) whatever the model said, with the model's words and buttons
    when it gave them; its subject is the date itself."""
    found = entry.date
    if isinstance(found, pulse_dates.Deadline):
        logged = found.item.get("valid_from")
        noticed = (
            datetime.fromtimestamp(logged, zone).date().isoformat()
            if isinstance(logged, (int, float)) and not isinstance(logged, bool)
            else ""
        )
        shape = {
            "shape": "due",
            "facts": {"due": entry.on.isoformat(), **({"noticed": noticed} if noticed else {})},
        }
    else:
        shape = {
            "shape": "date",
            "facts": {
                "day": entry.on.isoformat(),
                "what": found.occasion if found.occasion != pulse_dates.OTHER else "",
                "whose": found.who,
            },
        }
    pick, _ = pulse_picks.parse(
        {**said, **shape, "incident": None}, line=str(row.get("text") or "")
    )
    if pick is not None:
        pick["line"] = (
            pulse_picks.clip(str(row.get("text") or ""), pulse_picks.LINE_LIMIT) or pick["line"]
        )
        row["pick"] = pulse_picks.dumps(pick)
    row["subject"] = found.key
    return row


def _held(row: dict, entry: dict, looked: Looked) -> dict:
    """``row``, with the place the model held it for ("moment": the saved
    place, pulse_places.held_place, and "on") when it named one Pulse
    offered (``Looked.places``) and getting there or leaving, or the kind
    of shop (pulse_spots.held_spot) when Pulse may watch one
    (``Looked.spots``)."""
    moment = entry.get("moment")
    if not isinstance(moment, dict):
        return row
    if looked.places and moment.get("on") in ("arrive", "leave"):
        place = places.held_place(moment.get("place"), looked.places)
        if place is not None:
            row["moment"] = {**place, "on": moment["on"]}
            return row
    if looked.spots and moment.get("spot"):
        spot = spots.held_spot(
            moment.get("spot"), looked.places, moment.get("intent"), moment.get("radius_m")
        )
        if spot is not None:
            row["moment"] = {**spot, "on": "arrive"}
    return row


def date_row(entry: pulse_dates.Coming, said: dict, zone: tzinfo) -> dict:
    """A yearly date or a deadline at its lead time as a journal row not yet
    decided: a floor (pulse_candidates.DATE) unless the model said it's
    done, covered or raised lately (DATE_SKIPS); in the model's words
    (``said``, {} for none), else code's, picked at value 4. Its Why? is
    code's: where Pulse knows it from, and its lead times. A yearly date is
    learned about by its area, not the chat a fact was said in, which the
    card points at (``card_row``); a deadline by its kind and its source,
    the inbox, and the row carries it, so its card's Done closes it."""
    found = entry.date
    if isinstance(found, pulse_dates.Deadline):
        return _deadline_row(entry, said, zone)
    base = {"bring_up": True, "value": 4, **said, "kind": "date"}
    # A line with nothing left to say once cleaned (a number, "[date]") is code's.
    row = (
        candidates.found_row({**base, "line": said.get("line")}, {}, zone)
        or candidates.found_row({**base, "line": pulse_dates.line(entry)}, {}, zone)
        or {}
    )
    item = found.item
    said_on = ""
    if item is not None:
        at = datetime.fromtimestamp(item["valid_from"], zone)
        said_on = f"{at.day} {at:%B %Y}"
    return {
        **row,
        "origin": candidates.DATE,
        "item_id": None,
        "kind": "date",
        "profile": item["profile"] if item is not None else "",
        "chat_id": "",
        "source": "chat" if item is not None else "people",
        "area": "social" if found.occasion == pulse_dates.BIRTHDAY else "personal",
        "due_at": _day_end(entry.on, zone),
        "actionable": True,
        "skip": row.get("skip") if row.get("skip") in _runtime.DATE_SKIPS else "",
        "text": row.get("text") or pulse_dates.line(entry),
        "why": pulse_dates.why(entry, said_on),
        "asked": None,
        "ref": entry.ref,
    }


def _deadline_row(entry: pulse_dates.Coming, said: dict, zone: tzinfo) -> dict:
    item = entry.date.item
    assert item is not None
    base = {"bring_up": True, "value": 4, **said, "kind": pulse_dates.DEADLINE}
    row = (
        candidates.found_row({**base, "line": said.get("line")}, {}, zone)
        or candidates.found_row({**base, "line": pulse_dates.line(entry)}, {}, zone)
        or {}
    )
    logged = datetime.fromtimestamp(item["valid_from"], zone)
    timed = "T" in str(item.get("due") or "") and item.get("due_at") is not None
    return {
        **row,
        "origin": candidates.DATE,
        "item_id": item["id"],
        "kind": pulse_dates.DEADLINE,
        "profile": item["profile"],
        "chat_id": "",
        "source": "inbox",
        "area": "",
        "due_at": item["due_at"] if timed else _day_end(entry.on, zone),
        "actionable": True,
        "skip": row.get("skip") if row.get("skip") in _runtime.DATE_SKIPS else "",
        "text": row.get("text") or pulse_dates.line(entry),
        "why": pulse_dates.why(entry, f"{logged.day} {logged:%B %Y}"),
        "asked": None,
        "ref": entry.ref,
    }


def _entries(value: Any) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _number(value: Any) -> int | None:
    """A remembered item's number as the model gave it (12, "12" or "#12")."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip().lstrip("#")
    return int(text) if text.isdecimal() and len(text) <= 9 else None
