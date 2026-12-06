"""Resolve the Pulse report timezone and delivery slots."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from . import pulse_quiet as quiet
from . import pulse_report as _runtime
from . import pulse_store as store


def known_zone(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(name)
        return True
    except Exception:
        return False


def zone_for(name: str | None) -> tzinfo:
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or UTC


def window_start(pulse_store: store.PulseStore, now: float, zone: tzinfo | None = None) -> float:
    """Where the next report's look back starts: the last delivered report,
    at least MIN_WINDOW_S ago and at most WINDOW_S, or further back over the
    quiet days just before (``look_back_limit``)."""
    limit = look_back_limit(pulse_store, now, zone)
    delivered = [
        row["created_at"]
        for row in pulse_store.attempts_since("report", limit)
        if row["state"] == store.DELIVERED
    ]
    return min(now - _runtime.MIN_WINDOW_S, max(delivered, default=limit))


def look_back_limit(pulse_store: store.PulseStore, now: float, zone: tzinfo | None = None) -> float:
    """How far back a report may look: WINDOW_S, plus each quiet day in
    between (notifier#1189). No report runs on a quiet day, so without this
    the first one after a quiet weekend would start on Sunday morning and
    nothing would ever read Friday evening to Sunday. Quiet is "don't
    notify me", not "don't read what came in". A quiet spell set with
    ``quiet_until`` doesn't stretch it: its start isn't kept, and a report
    after a vacation shouldn't read the whole vacation."""
    quiet_days = set(quiet.days(pulse_store))
    zone = zone or zone_for(pulse_store.get("time_zone"))
    limit = now - _runtime.WINDOW_S
    for _ in range(len(quiet.DAYS)):
        day = datetime.fromtimestamp(limit, zone)
        if day.weekday() not in quiet_days:
            break
        limit = (day - timedelta(days=1)).timestamp()  # a day further back for each quiet one
    return limit


def _clock(text: str) -> tuple[int, int] | None:
    try:
        hour, minute = (int(part) for part in text.strip().split(":", 1))
    except ValueError:
        return None
    return (hour, minute) if 0 <= hour < 24 and 0 <= minute < 60 else None


def report_times(value: Any) -> list[tuple[int, int]]:
    """``"08:00,13:00"`` -> the day's report times, sorted; the defaults
    when nothing in it is a time."""
    times = {clock for part in str(value or "").split(",") if (clock := _clock(part))}
    return sorted(times) or report_times(_runtime.DEFAULT_TIMES)


def parse_times(value: str) -> str | None:
    """``"8:00, 17:00,12:30"`` -> ``"08:00,12:30,17:00"``; None unless every
    part is a time."""
    times = [_clock(part) for part in value.split(",")]
    if any(clock is None for clock in times):
        return None
    return ",".join(
        f"{hour:02d}:{minute:02d}"
        for hour, minute in sorted({clock for clock in times if clock is not None})
    )


def clock_text(value: Any) -> str:
    return ", ".join(f"{hour:02d}:{minute:02d}" for hour, minute in report_times(value))


def _slots(now: float, zone: tzinfo, value: Any, days: range) -> list[float]:
    # On a spring-forward day a time in the gap resolves an hour off; once a year, harmless.
    local = datetime.fromtimestamp(now, zone)
    return sorted(
        (local + timedelta(days=day))
        .replace(hour=hour, minute=minute, second=0, microsecond=0)
        .timestamp()
        for day in days
        for hour, minute in report_times(value)
    )


def last_slot(now: float, zone: tzinfo, value: Any) -> tuple[float, float]:
    """The latest report time at or before now, and the one before it."""
    *_, previous, latest = [at for at in _slots(now, zone, value, range(-2, 1)) if at <= now]
    return latest, previous


def next_time(now: float, zone: tzinfo, value: Any) -> float:
    return next(at for at in _slots(now, zone, value, range(0, 2)) if at > now)


def slot_on(now: float, zone: tzinfo, value: Any, day: int) -> float:
    """The first of ``value``'s times (a time or a list, like the brief's or
    the report's) ``day`` days from today."""
    return _slots(now, zone, value, range(day, day + 1))[0]


def phone_zone(home: Path) -> str | None:
    """The time zone of the phone that synced last, if Conduit shares one."""
    try:
        from ...phone_store import store_for as phone_store_for  # ty: ignore[import-not-found]

        phone = phone_store_for(home)[0]
        if not phone.exists():
            return None
        with phone.reader("any") as opened:
            return opened[1].get("time_zone") if opened is not None else None
    except Exception:
        return None
