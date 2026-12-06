"""Validate and update settings exposed by Pulse control."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import (
    pulse,
    pulse_claims,
    pulse_hours,
    pulse_learning,
    pulse_memory,
    pulse_quiet,
)
from . import pulse_control as _runtime
from . import pulse_host as host

# The most profiles left out by name, and a name's length (pulse_report.profile_homes clips them to it).
EXCLUDED_LIMIT = 64


PROFILE_NAME_LIMIT = 40


SETTINGS = (
    "enabled",
    "memory",
    "followups",
    "daily_report",
    "report_profiles",
    "excluded_profiles",
    "exclude_profile",
    "include_profile",
    "report_times",
    "time_zone",
    "brief_time",
    "model",
    "nudge",
    "memory_daily_tokens",
    "followup_daily_tokens",
    "note",
    "quiet_days",
    "quiet_until",
    "night",
    "look_ahead",
    "inbox_deadlines",
    "look_first",
    "where",
    "private_pushes",
    "spots",
)


# What a daily token budget may be set to.
MIN_DAILY_TOKENS = 10_000


MAX_DAILY_TOKENS = 5_000_000


# How long the user's note to Pulse may be: a few paragraphs, and a bounded
# share of every prompt it goes into.
NOTE_LIMIT = 1_500


def _toggled(excluded: list[str], field: str, name: str) -> list[str]:
    """``excluded`` with ``name`` left out ("exclude_profile") or read again."""
    kept = [each for each in excluded if each != name]
    return [*kept, name] if field == "exclude_profile" else kept


def _encodes(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def update(pulse_store: Any, body: Any, home: Any = None) -> None:
    """Applies the settings in ``body`` (any of SETTINGS). Every value is
    checked before any is written, so a bad one changes nothing; any other
    key is refused too. Values: booleans for "enabled", "memory", "followups", "daily_report", "look_ahead"
    (the daily look ahead, pulse_ahead), "inbox_deadlines" (memory keeps
    deadlines from the Shortcuts inbox, pulse_memory.read_inbox),
    "look_first" (Pulse's turns may look things up, pulse_tools), "where"
    (Pulse reads where the user is, pulse_places), "private_pushes" (Hide
    private reminders on the Lock Screen, pulse_push) and "spots" (the
    phone watches shops for what waits for one, pulse_spots); "all" or "this"
    for "report_profiles"; a list of at most EXCLUDED_LIMIT profile names
    for "excluded_profiles", the other profiles "all" leaves out (the whole
    list; a name kept for a profile that isn't there now stays, when
    ``home`` can tell); one profile name for "exclude_profile" or
    "include_profile", which leaves it out or reads it again and keeps the
    rest of the stored list as it is, so a pick from a page read before
    another device changed the list drops nothing (hermes-conduit issue
    3269); a list of "HH:MM" for "report_times"; an IANA
    name, or "" for the phone's, for "time_zone"; {"provider", "model"} for
    "model" (the model Pulse's turns run on), or null for the chat's own;
    "gentle", "balanced" or "eager" for "nudge"; a whole number of tokens,
    MIN_DAILY_TOKENS to MAX_DAILY_TOKENS, for "memory_daily_tokens" and
    "followup_daily_tokens" (null for follow-ups: the nudge level's); a
    string of at most NOTE_LIMIT characters for "note", what the user asked
    of Pulse in their own words ("" clears it); a list of weekdays (Monday
    0 to Sunday 6) for "quiet_days", when Pulse keeps to itself; null,
    "today", a day (YYYY-MM-DD) or epoch seconds for "quiet_until", when a
    quiet spell ends, in the user's time zone (``home`` finds it); two
    "HH:MM" (from, to) for "night", when nothing pushes (pulse_hours), or
    [] for none."""
    if not isinstance(body, dict):
        raise _runtime.Refused("invalid", field="")
    for field in body:
        if field not in SETTINGS:
            raise _runtime.Refused("invalid", field=str(field)[:64])
    changes: dict[str, Any] = {}
    for field in (
        "enabled",
        "memory",
        "followups",
        "daily_report",
        "look_ahead",
        "inbox_deadlines",
        "look_first",
        "where",
        "private_pushes",
        "spots",
    ):
        if field in body:
            if not isinstance(body[field], bool):
                raise _runtime.Refused("invalid", field=field)
            changes[field] = body[field]
    if "report_profiles" in body:
        if body["report_profiles"] not in ("all", "this"):
            raise _runtime.Refused("invalid", field="report_profiles")
        changes["report_profiles"] = body["report_profiles"]
    if "excluded_profiles" in body:
        names = body["excluded_profiles"]
        if (
            not isinstance(names, list)
            or len(names) > EXCLUDED_LIMIT
            or not all(
                isinstance(name, str)
                and name
                and len(name) <= PROFILE_NAME_LIMIT
                and _encodes(name)
                for name in names
            )
        ):
            raise _runtime.Refused("invalid", field="excluded_profiles")
        # The app sends the profiles it listed. A name left out earlier whose
        # profile isn't there now (a folder moved away, a disk not mounted)
        # stays left out for when it's back.
        there = (
            {name for name, _ in pulse.report.profile_homes(Path(home))}
            if home is not None
            else None
        )
        gone = [
            name
            for name in pulse_store.excluded_profiles()
            if there is not None and name not in there
        ]
        kept = list(dict.fromkeys(names + gone))
        if len(kept) > EXCLUDED_LIMIT:  # never a kept name dropped quietly
            raise _runtime.Refused("invalid", field="excluded_profiles")
        changes["report_excluded"] = kept
    toggle: tuple[str, str] | None = None  # (field, name): one name in or out
    for field in ("exclude_profile", "include_profile"):
        if field not in body:
            continue
        name = body[field]
        if (
            "excluded_profiles" in body
            or toggle is not None
            or not (
                isinstance(name, str)
                and name
                and len(name) <= PROFILE_NAME_LIMIT
                and _encodes(name)
            )
        ):
            raise _runtime.Refused("invalid", field=field)
        toggle = (field, name)
    if "report_times" in body:
        times = body["report_times"]
        parsed = (
            pulse.report.parse_times(",".join(times))
            if isinstance(times, list)
            and 0 < len(times) <= 12
            and all(isinstance(value, str) and len(value) <= 5 for value in times)
            else None
        )
        if parsed is None:
            raise _runtime.Refused("invalid", field="report_times")
        changes["report_time"] = parsed
    if "brief_time" in body:
        value = body["brief_time"]
        parsed = (
            pulse.report.parse_times(value) if isinstance(value, str) and len(value) <= 5 else None
        )
        if parsed is None or "," in parsed:
            raise _runtime.Refused("invalid", field="brief_time")
        changes["brief_time"] = parsed
    if "time_zone" in body:
        zone = body["time_zone"]
        if (
            not isinstance(zone, str)
            or len(zone) > 64
            or (zone and not pulse.report.known_zone(zone))
        ):
            raise _runtime.Refused("invalid", field="time_zone")
        changes["time_zone"] = zone
    if "model" in body:
        changes[pulse.MODEL] = _model(body["model"])
    if "nudge" in body:
        if not isinstance(body["nudge"], str) or body["nudge"] not in pulse_learning.NUDGES:
            raise _runtime.Refused("invalid", field="nudge")
        changes["nudge"] = body["nudge"]
    for field in ("memory_daily_tokens", "followup_daily_tokens"):
        if field in body:
            value = body[field]
            if value is None and field == "followup_daily_tokens":
                changes[field] = None
            elif (
                isinstance(value, int)
                and not isinstance(value, bool)
                and MIN_DAILY_TOKENS <= value <= MAX_DAILY_TOKENS
            ):
                changes[field] = value
            else:
                raise _runtime.Refused("invalid", field=field)
    if "note" in body:
        value = body["note"].strip() if isinstance(body["note"], str) else None
        # Prose only: no control characters but line breaks and tabs, and
        # nothing UTF-8 can't carry (an unpaired surrogate from JSON).
        if (
            value is None
            or len(value) > NOTE_LIMIT
            or any(ord(ch) < 32 and ch not in "\n\t" for ch in value)
            or not _encodes(value)
        ):
            raise _runtime.Refused("invalid", field="note")
        changes["note"] = value
    if "quiet_days" in body:
        value = body["quiet_days"]
        if (
            not isinstance(value, list)
            or len(value) > len(pulse_quiet.DAYS)
            or any(
                isinstance(day, bool)
                or not isinstance(day, int)
                or not 0 <= day < len(pulse_quiet.DAYS)
                for day in value
            )
        ):
            raise _runtime.Refused("invalid", field="quiet_days")
        changes["quiet_days"] = sorted(set(value))
    if "quiet_until" in body:
        changes["quiet_until"] = _quiet_until(pulse_store, body["quiet_until"], home)
    if "night" in body:
        night = pulse_hours.parse_night(body["night"])
        if night is None:
            raise _runtime.Refused("invalid", field="night")
        changes[pulse_hours.SETTING] = night
    if toggle is not None:
        # Changed against the list as it is when written, so two devices
        # picking at once both keep their pick. First, so a refusal here
        # leaves the request's other settings unwritten too.
        for _ in range(8):
            raw = pulse_store.get("report_excluded")
            value = _toggled(pulse_store.excluded_profiles(), *toggle)
            if len(value) > EXCLUDED_LIMIT:
                raise _runtime.Refused("invalid", field=toggle[0])
            if pulse_store.swap("report_excluded", raw, value):
                break
        else:
            # Lost to other writers every time: the pick is never dropped without a word.
            raise _runtime.Refused("changed")
    for key, value in changes.items():
        pulse_store.set(key, value)
    if changes.get("inbox_deadlines") is False:
        pulse_memory.stop_inbox(pulse_store)  # off forgets what it kept from the inbox
    if changes.get("where") is False or changes.get("enabled") is False:
        # Off keeps nothing of where the user was: no tick runs to prune it.
        pulse_store.clear_moments()
    if changes.get("spots") is False:
        pulse_store.clear_spot_entries()  # off forgets the shops come near
    if changes.get("enabled") is False:
        pulse_claims.stop(pulse_store)  # the ledger stops recording


def _quiet_until(pulse_store: Any, value: Any, home: Any) -> float | None:
    """When a quiet spell ends: None clears it; "today" is the end of
    today, or the spell already set when that ends later (Quiet for today
    never shortens a vacation); a day (YYYY-MM-DD) is its start; a number
    is epoch seconds. In the user's zone, ahead of now by at most
    pulse_quiet.MAX_AHEAD_S."""
    if value is None:
        return None
    now = time.time()
    zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
    if value == "today":
        end = pulse_quiet.next_midnight(zone, now)
        current = pulse_quiet.until(pulse_store)
        return current if current is not None and current > end else end
    if isinstance(value, str):
        at = pulse_quiet.day_start(zone, value)
    else:
        at = pulse_quiet.seconds(value)
    if at is None or not now < at <= now + pulse_quiet.MAX_AHEAD_S:
        raise _runtime.Refused("invalid", field="quiet_until")
    return at


def _model(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"provider", "model"}:
        raise _runtime.Refused("invalid", field="model")
    name, provider = value.get("model"), value.get("provider", "")
    if (
        not isinstance(name, str)
        or not isinstance(provider, str)
        or not name.strip()
        or len(name) > 200
        or len(provider) > 100
        or not host.plain_flag_value(name)
        or (provider and not host.plain_flag_value(provider))
    ):
        raise _runtime.Refused("invalid", field="model")
    return {"provider": provider, "model": name}
