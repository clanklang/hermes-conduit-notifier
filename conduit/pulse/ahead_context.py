"""Gather and render calendar and reminder context for the look ahead."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from . import pulse_ahead as _runtime
from . import pulse_candidates as candidates
from . import pulse_dates
from . import pulse_places as places
from . import pulse_report as report
from . import pulse_spots as spots
from . import pulse_store as store
from .ahead_dates import _day_end, _remembered


@dataclass
class Looked:
    """What a look ahead reads: its text, the yearly dates in it by key
    (D1...), those at a lead time today and not decided yet (``due``), the
    remembered items it shows by id, whether anything lies ahead at all
    (without anything, nothing is asked), the saved places a pick may wait
    for (pulse_places.saved; none without Where you are), and whether one
    may wait for a kind of shop the user walks past (pulse_spots.reads)."""

    text: str
    dates: dict[str, pulse_dates.Coming]
    due: list[pulse_dates.Coming]
    items: dict[int, dict]
    ahead: bool
    places: list[dict] = field(default_factory=list)
    spots: bool = False
    # The calendar entries it lists, by key (v1...), which an "ahead" entry may name.
    events: dict[str, dict] = field(default_factory=dict)
    # Every calendar entry it read, listed or not, which an unkeyed one may name by its title.
    upcoming: list[dict] = field(default_factory=list)
    # The reminders it lists, by key (r1...), which an "ahead" entry may name.
    reminders: dict[str, dict] = field(default_factory=dict)


def context(
    pulse_store: store.PulseStore,
    home: Path,
    *,
    zone: tzinfo,
    now: float,
    coming: Sequence[pulse_dates.Coming],
    due_now: Sequence[pulse_dates.Coming],
) -> Looked:
    """What the look ahead reads (``Looked``), every section that has
    something in it: the time, the yearly dates and the deadlines in the
    next DAYS days (``coming``, the yearly first), the phone's calendar and
    the reminders due in them, what Pulse remembers that's due in them or
    has no date (a plan, an interest, a fact), and what Pulse brought up
    lately."""
    keyed = {f"D{n}": entry for n, entry in enumerate(coming, 1)}
    due_refs = {entry.ref for entry in due_now}
    lines = {
        key: _date_line(key, entry, entry.stage != "" and entry.ref in due_refs, zone)
        for key, entry in keyed.items()
    }
    yearly = [
        line for key, line in lines.items() if keyed[key].date.occasion != pulse_dates.DEADLINE
    ]
    due_by = [
        line for key, line in lines.items() if keyed[key].date.occasion == pulse_dates.DEADLINE
    ]
    dated = (
        ("## Dates that come back every year, the next two weeks\n" + "\n".join(yearly))
        if yearly
        else ""
    )
    deadlines = (
        ("## Deadlines in the next two weeks, from what the phone logged\n" + "\n".join(due_by))
        if due_by
        else ""
    )
    events: dict[str, dict] = {}
    upcoming: list[dict] = []
    reminders: dict[str, dict] = {}
    phone, phoned = calendar_section(home, zone, now, events, upcoming, reminders)
    listed, shown = report.remembered_lines(_remembered(pulse_store, zone, now), zone)
    started = datetime.fromtimestamp(now, zone)
    saved = held_places(pulse_store, home, now)
    named = (
        (
            _runtime.PLACES_TITLE
            + "\n"
            + "\n".join(
                f"- {_runtime._clip(place.get('name'), 80)}"
                + (f" ({place['kind']})" if place.get("kind") in places.KIND_WORDS else "")
                for place in saved
            )
        )
        if saved
        else ""
    )
    sections = [
        f"## Now\n{started:%A} {started.day} {started:%B %Y}, {started:%H:%M} ({zone})",
        dated,
        deadlines,
        phone,
        listed,
        named,
        candidates.recent_section(pulse_store, zone, now),
    ]
    return Looked(
        text="\n\n".join(section for section in sections if section),
        dates=keyed,
        due=list(due_now),
        items={item["id"]: item for item in shown},
        ahead=bool(coming or phoned or any(item["due_at"] is not None for item in shown)),
        places=saved,
        spots=spots.reads(pulse_store, now, home),
        events=events,
        upcoming=upcoming,
        reminders=reminders,
    )


def held_places(pulse_store: store.PulseStore, home: Path, now: float) -> list[dict]:
    """The saved places a pick may wait for: those Pulse may name
    (pulse_places.saved), while it reads where the user is (Where you are
    on and the phone sharing in the background); none otherwise."""
    if not places.on(pulse_store):
        return []
    found = places.view(Path(home))
    return places.saved(found) if places.background(found, now) else []


def _date_line(key: str, entry: pulse_dates.Coming, due_now: bool, zone: tzinfo) -> str:
    found = entry.date
    if isinstance(found, pulse_dates.Deadline):
        logged = datetime.fromtimestamp(found.item["valid_from"], zone)
        sender = (
            f" from {_runtime._clip(found.item['sender'], 80)}" if found.item.get("sender") else ""
        )
        due = str(found.item.get("due") or "")
        what = (
            f"{_runtime._clip(found.item['text'], 200)}{f' at {due[11:16]}' if 'T' in due else ''} (logged{sender}, "
            f'{logged.day} {logged:%b %Y}: "{_runtime._clip(found.item["evidence"], _runtime.QUOTE_LIMIT)}")'
        )
    elif found.item is None:
        what = (
            f"{found.who}'s birthday ({found.relation + ', ' if found.relation else ''}"
            f"one of the people the user picked in Conduit)"
        )
    else:
        said = datetime.fromtimestamp(found.item["valid_from"], zone)
        what = (
            f'{_runtime._clip(found.item["text"], 200)} (the user said: "{_runtime._clip(found.item["evidence"], _runtime.QUOTE_LIMIT)}", '
            f"{said.day} {said:%b %Y})"
        )
    when = (
        "today" if entry.days == 0 else "tomorrow" if entry.days == 1 else f"in {entry.days} days"
    )
    line = f"{key} [{found.occasion}] {what}: {pulse_dates.day_words(entry.on)}, {when}{pulse_dates.years_words(entry)}."
    return line + (
        f" Bring it up today: {pulse_dates.STAGE_WORDS[entry.stage]}." if due_now else ""
    )


def calendar_section(
    home: Path,
    zone: tzinfo,
    now: float,
    events: dict[str, dict] | None = None,
    upcoming: list[dict] | None = None,
    reminders: dict[str, dict] | None = None,
) -> tuple[str, bool]:
    """The phone's calendar for the next DAYS days, each entry with its
    day, and the open reminders due in them; and whether either has
    anything. Empty when Conduit shares neither. With ``events``, each entry
    listed gets a key ("v1"), and ``events`` maps it to the entry; with
    ``upcoming``, every entry in those days goes in it, listed or past the
    budget, for an unkeyed pick to be matched by its title; with
    ``reminders``, each reminder listed gets a key ("r1") the same way."""
    try:
        from ...phone_store import store_for as phone_store_for  # ty: ignore[import-not-found]
    except Exception:
        return "", False
    phone = phone_store_for(home)[0]
    if not phone.exists():
        return "", False
    parts, anything = [], False
    today = pulse_dates.local_today(zone, now)
    last = today + timedelta(days=_runtime.DAYS)
    try:
        with phone.reader("events") as opened:
            if opened is not None:
                db, device = opened
                found, more = phone.events(
                    db, device["id"], int(now), int(_day_end(last, zone)), limit=_runtime.MAX_EVENTS
                )
                lines, used, full = [], 0, False
                for event in found:
                    if event.get("status") == "canceled" or event.get("my_status") == "declined":
                        continue
                    if upcoming is not None and event.get("id"):
                        upcoming.append(event)
                    if full:
                        continue  # past the budget: matched by its title only
                    key = f"v{len(events) + 1}" if events is not None and event.get("id") else ""
                    line = _event_line(event, key, zone)
                    if used + len(line) > _runtime.CALENDAR_BUDGET:
                        more = full = True
                        continue
                    if key and events is not None:
                        events[key] = event
                    lines.append(line)
                    used += len(line) + 1
                anything = bool(lines)
                parts.append(
                    f"## Calendar, the next two weeks (phone synced {_runtime._ago(device.get('last_seen'), now)})\n"
                    + ("\n".join(lines) or "Nothing on the calendar.")
                    + ("\n(and more)" if more else "")
                )
        with phone.reader("reminders") as opened:
            if opened is not None:
                db, device = opened
                found, more = phone.reminders(
                    db, device["id"], due_by=(last.isoformat(), None), limit=_runtime.MAX_REMINDERS
                )
                lines = []
                for item in found:
                    if str(item.get("due") or "")[:10] < today.isoformat():
                        continue
                    key = (
                        f"r{len(reminders) + 1}" if reminders is not None and item.get("id") else ""
                    )
                    if key and reminders is not None:
                        reminders[key] = item
                    lines.append(
                        f"- {key + ' ' if key else ''}{_runtime._clip(item.get('title'), 100)} "
                        f"(due {_due_words(item['due'], zone, bool(item.get('due_all_day')))})"
                    )
                anything = anything or bool(lines)
                parts.append(
                    "## Open reminders due in the next two weeks\n"
                    + ("\n".join(lines) or "None.")
                    + ("\n(and more)" if more else "")
                )
    except Exception as error:
        parts.append(f"## Phone\nCouldn't read the phone sync ({type(error).__name__}).")
    return "\n\n".join(parts), anything


def _moment(value: Any) -> datetime | None:
    text = value.strip() if isinstance(value, str) else ""
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None


def _due_words(value: Any, zone: tzinfo | None = None, all_day: bool = False) -> str:
    """A reminder's due time in ``zone``, as event starts are told, "Thu 15
    Oct 09:00", with where it was set when its own clock differs (", set in
    UTC+09:00)", notifier#1159); its day alone for an all-day one."""
    text = str(value or "")
    moment = _moment(text) if "T" in text and not all_day else None
    if moment is not None:
        moved = pulse_dates.in_zone(text, zone)
        made_in = pulse_dates.elsewhere(text, moved, None)
        moment = moved or moment
        return f"{moment:%a} {moment.day} {moment:%b} {moment:%H:%M}" + (
            f", set in {made_in}" if made_in else ""
        )
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return _runtime._clip(text, 40)
    return f"{day:%a} {day.day} {day:%b}"


def _event_line(event: dict, key: str = "", zone: tzinfo | None = None) -> str:
    """ "- v1 Sat 8 Nov, all day, to Sun 16 Nov: Kyoto (Work calendar)", in ``zone`` (the
    phone's local time): an event made in another zone is told in this one and says so."""
    title = _runtime._clip(event.get("title"), 100) or "Untitled"
    start, end = _moment(event.get("start")), _moment(event.get("end"))
    key = f"{key} " if key else ""
    if start is None:
        return f"- {key}{title}"
    all_day = bool(event.get("all_day"))
    made_in = ""
    moved = (
        None if all_day else pulse_dates.in_zone(event.get("start"), zone)
    )  # an all-day entry is a date
    if moved is not None:
        start, end = moved, pulse_dates.in_zone(event.get("end"), zone) or end
        made_in = pulse_dates.elsewhere(event.get("start"), moved, event.get("time_zone"))
    when = f"{start:%a} {start.day} {start:%b}" + (", all day" if all_day else f" {start:%H:%M}")
    if made_in:
        when += f" (event set in {made_in})"
    if end is not None:
        # An all-day entry ends at midnight after its last day, or just before it.
        last = (end - timedelta(seconds=1)).date() if all_day else end.date()
        if last > start.date():
            when += f", to {last:%a} {last.day} {last:%b}"
    calendar = _runtime._clip(event.get("calendar"), 60)
    return f"- {key}{when}: {title}" + (f" ({calendar} calendar)" if calendar else "")
