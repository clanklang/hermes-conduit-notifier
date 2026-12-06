"""Read and format calendar fields for Pulse proposals."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from pathlib import Path
from typing import Any

from ...phone_store import PhoneStore  # ty: ignore[import-not-found]
from . import pulse_proposals as _runtime
from . import pulse_report as report


def _parsed(value: Any, zone: Any = None) -> date | datetime | None:
    """A field's date, or its time (in ``zone`` when that's known). The
    fields are the phone store's, so a time has its offset ("Z" is
    "+00:00" by then)."""
    if not isinstance(value, str):
        return None
    try:
        moment = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError:
        return None
    if zone is not None and isinstance(moment, datetime) and moment.tzinfo is not None:
        return moment.astimezone(zone)
    return moment


def _when(moment: date | datetime | None) -> str:
    if isinstance(moment, datetime):
        return moment.strftime("%a %d %b, %H:%M")
    return moment.strftime("%a %d %b") if moment is not None else ""


def _span(begins: date | datetime | None, ends: date | datetime | None) -> str:
    if begins is None:
        return ""
    if ends is None or ends == begins:
        return _when(begins)
    if isinstance(begins, datetime) and isinstance(ends, datetime) and ends.date() == begins.date():
        return f"{_when(begins)} to {ends:%H:%M}"
    return f"{_when(begins)} to {_when(ends)}"


def expires_at(checked: dict, now: float) -> float:
    """When a suggestion runs out: when its event starts or its reminder is
    due (a day's, at the end of that day in the phone's time zone), or after
    KEEP_S, whichever comes first."""
    fields = checked["fields"]
    moment = _parsed(fields.get("start") if checked["kind"] == "add_event" else fields.get("due"))
    zone = _zone(checked.get("time_zone"))
    if isinstance(moment, datetime):
        at = (moment if moment.tzinfo else moment.replace(tzinfo=zone)).timestamp()
    elif isinstance(moment, date):
        at = datetime.combine(moment + timedelta(days=1), clock(), zone).timestamp()
    else:
        return now + _runtime.KEEP_S
    return min(now + _runtime.KEEP_S, at)


def _zone(name: Any, unknown: Any = UTC) -> Any:
    """The phone's time zone, or ``unknown`` when it names none this host
    knows (phone_tool._zone, which is always UTC then)."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name) if isinstance(name, str) and name else unknown
    except Exception:
        return unknown


def phone_home(home: Path, profile: str) -> Path | None:
    """The Hermes home whose phone store a suggestion goes to: Pulse's own,
    or a profile beside it (pulse_report.profile_homes)."""
    home = Path(home)
    if profile in ("", _runtime.profile_name(home)):
        return home
    return next((path for name, path in report.profile_homes(home) if name == profile), None)


def memory_title(text: Any) -> str:
    """A reminder's title from a memory item's words, "" when they aren't
    "the user will ..."."""
    found = _runtime._DOER.match(" ".join(str(text or "").split()))
    if not found:
        return ""
    rest = found.group("rest").rstrip(" .")
    return (rest[:1].upper() + rest[1:])[:120] if rest else ""


def _words(text: Any) -> set[str]:
    return {
        word
        for word in _runtime._WORD.findall(str(text or "").lower())
        if word not in _runtime._STOP
    }


def _on_phone(phone: PhoneStore, title: str, due_at: float) -> bool:
    """Whether an open reminder or an entry near ``due_at`` shares the
    title's words: the user has it already."""
    wanted = _words(title)
    if not wanted:
        return True

    def near(words):
        return len(wanted & words) >= min(2, len(wanted))

    with phone.reader("reminders") as opened:
        if opened is not None:
            db, device = opened
            found, _ = phone.reminders(db, device["id"], limit=200)
            if any(near(_words(item.get("title"))) for item in found):
                return True
    with phone.reader("events") as opened:
        if opened is not None:
            db, device = opened
            found, _ = phone.events(
                db, device["id"], int(due_at - 86400 * 1.5), int(due_at + 86400 * 1.5), limit=200
            )
            if any(near(_words(event.get("title"))) for event in found):
                return True
    return False
