"""Pulse as data, for Conduit's Settings > Pulse page and the CLI alike:
its state, the settings a tester changes, and the backfill's steps. Nothing
here prints; a step Pulse won't take raises Refused with a code that each
caller words its own way."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import (
    pulse,
    pulse_ahead,
    pulse_delivery,
    pulse_followup,
    pulse_hours,
    pulse_learning,
    pulse_memory,
    pulse_places,
    pulse_proposals,
    pulse_push,
    pulse_quiet,
    pulse_spots,
)
from . import pulse_candidates as pulse_candidates
from . import pulse_claims as pulse_claims
from . import pulse_hermes as pulse_hermes
from . import pulse_host as host  # noqa: F401
from . import pulse_picks as pulse_picks
from . import pulse_report as pulse_report
from .control_backfill import _backfills as _backfills
from .control_backfill import _number as _number
from .control_backfill import _window as _window
from .control_backfill import backfill_cancel as backfill_cancel
from .control_backfill import backfill_estimate as backfill_estimate
from .control_backfill import backfill_start as backfill_start
from .control_backfill import backfill_state as backfill_state
from .control_backfill import backfill_stop as backfill_stop
from .control_backfill import daily_tokens as daily_tokens
from .control_backfill import days_value as days_value
from .control_backfill import stored_days as stored_days
from .control_cards import ITEMS as ITEMS
from .control_cards import _card_events as _card_events
from .control_cards import _do_it_elsewhere as _do_it_elsewhere
from .control_cards import _learning as _learning
from .control_cards import _proposal as _proposal
from .control_cards import acted as acted
from .control_cards import add_proposal as add_proposal
from .control_cards import dismiss as dismiss
from .control_cards import dismiss_proposal as dismiss_proposal
from .control_cards import done as done
from .control_cards import feed as feed
from .control_cards import followups as followups
from .control_cards import rate as rate
from .control_cards import see as see
from .control_cards import undo_proposal as undo_proposal
from .control_left_out import LEFT_OUT as LEFT_OUT
from .control_left_out import LEFT_OUT_ORDER as LEFT_OUT_ORDER
from .control_left_out import LEFT_OUT_ROWS as LEFT_OUT_ROWS
from .control_left_out import LEFT_OUT_S as LEFT_OUT_S
from .control_left_out import LOOK_AHEAD as LOOK_AHEAD
from .control_left_out import REPORT as REPORT
from .control_left_out import _chat_title as _chat_title
from .control_left_out import _left_out_since as _left_out_since
from .control_left_out import _on_the_way as _on_the_way
from .control_left_out import bring_up as bring_up
from .control_left_out import left_out as left_out
from .control_left_out import set_level as set_level
from .control_left_out import undo as undo
from .control_settings import EXCLUDED_LIMIT as EXCLUDED_LIMIT
from .control_settings import MAX_DAILY_TOKENS as MAX_DAILY_TOKENS
from .control_settings import MIN_DAILY_TOKENS as MIN_DAILY_TOKENS
from .control_settings import NOTE_LIMIT as NOTE_LIMIT
from .control_settings import PROFILE_NAME_LIMIT as PROFILE_NAME_LIMIT
from .control_settings import SETTINGS as SETTINGS
from .control_settings import _encodes as _encodes
from .control_settings import _model as _model
from .control_settings import _quiet_until as _quiet_until
from .control_settings import _toggled as _toggled
from .control_settings import update as update

RECENT = 5
MAX_DAYS = 365


class Refused(Exception):
    """A step Pulse won't take now. ``code`` says why:

    - ``reading``: a backfill is already reading (``from``).
    - ``paused``: an unfinished backfill carries on first (``from``).
    - ``already_read``: memory has read back ``days`` already.
    - ``memory_off``: memory is off.
    - ``pulse_off``: Pulse is off.
    - ``no_home_chat``: Pulse has no home chat (``problem``).
    - ``unreadable``: Hermes's chats couldn't be read (``error``).
    - ``not_running`` / ``nothing_to_cancel``: no backfill to stop or cancel.
    - ``changed``: the backfill, or the list of profiles a setting picks
      one from, changed meanwhile; try again.
    - ``invalid``: a setting's value isn't one Pulse takes (``field``).
    - A suggestion's (pulse_proposals.ProposalError): ``already_added``,
      ``dismissed``, ``expired``, ``not_found``, ``not_added``,
      ``already_undone``, or the phone store's code with its ``note``.
    """

    def __init__(self, code: str, **data: Any) -> None:
        super().__init__(code)
        self.code = code
        self.data = data


def request_report(pulse_store: Any) -> None:
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    pulse_store.set("report_requested", True)


def forget(pulse_store: Any, item_id: Any) -> bool:
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id < 1:
        raise Refused("invalid", field="id")
    return pulse_store.close_item(item_id, status="cancelled", closed_by="user")


def items(pulse_store: Any, kind: str = "", home: Any = None) -> list[dict[str, Any]]:
    """Open memory items, most recently mentioned first. A fact about a date
    that comes back every year has its month and day in ``every_year``
    ("MM-DD", or "YYYY-MM-DD" with the year it began) and what it is in
    ``occasion`` (pulse_dates); "" for the rest. A deadline memory kept from
    the Shortcuts inbox has ``from_inbox`` true, ``sender`` (who its event
    is from) and ``logged_at`` (when it was logged), and no chat. A
    commitment or promise said for a place has ``place``: {"words" as said,
    "on" ("arrive" or "leave"), "saved": the name of the saved place they
    match on the location ``home`` reads, or null for none}; null for the
    rest."""
    if kind and kind not in pulse_memory.ALL_KINDS:
        raise Refused("invalid", field="kind")
    found = pulse_store.open_items(kind, limit=ITEMS)
    saved = (
        pulse_places.saved(pulse_places.view(Path(home) if home is not None else None))
        if any(pulse_followup.waits_for_place(item) for item in found)
        else []
    )
    return [
        {
            "id": item["id"],
            "kind": item["kind"],
            "text": item["text"],
            "evidence": item["evidence"],
            "explicit": bool(item["explicit"]),
            "due": item["due"],
            "due_at": item["due_at"],
            "mentioned_at": item["mentioned_at"],
            "profile": item["profile"],
            "chat_id": item["chat_id"],
            "every_year": item["every_year"],
            "occasion": item["occasion"],
            "from_inbox": bool(item["from_inbox"]),
            "sender": item["sender"],
            "asked": item.get("asked") or "",
            "logged_at": item["valid_from"] if item["from_inbox"] else None,
            "place": {
                "words": item["place_words"],
                "on": item["place_on"] or "arrive",
                "saved": pulse_places.place_for(item["place_words"], saved),
            }
            if pulse_followup.waits_for_place(item)
            else None,
        }
        for item in found
    ]


def ask(pulse_store: Any, home: Any, what: Any, when: Any = None, at: Any = None) -> dict[str, Any]:
    """Something the user asks Pulse to bring up later, from the Pulse
    screen (pulse_asks.add): {"id", "text", "due", "due_at", "at"}. ``when``
    is in Pulse's zone; ``at`` (epoch seconds) is a moment, over ``when``; Refused ``invalid`` (``field``), ``past``,
    ``too_far``, ``pulse_off`` or ``reminders_off``."""
    from . import pulse_asks

    try:
        item = pulse_asks.add(
            pulse_store,
            Path(home),
            what=what,
            when=when if at is None else at,
            source=pulse_asks.SCREEN,
        )
    except pulse_asks.Refused as refused:
        raise Refused(refused.code, **refused.data) from None
    return {key: item[key] for key in ("id", "text", "due", "due_at", "at")}


def learned(pulse_store: Any, home: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """What ratings taught Pulse, newest first, each kind's loudness, and
    what learning holds about each thing it has votes for, strongest first
    (pulse_prefs' Learned.preferences), a chat's with its profile, id and
    title, as What Pulse left out names it (``_chat_title``). A reset
    lesson about a chat carries the same."""
    found = pulse_store.learned(time.time() if now is None else now).preferences()
    for entry in found:
        if entry["scope"] == "place":
            entry.update(_chat_of(pulse_store, home, entry["value"]))
    lessons = [
        _reset_entry(pulse_store, home, lesson) for lesson in pulse_learning.learned(pulse_store)
    ]
    return {"lessons": lessons, "levels": pulse_learning.levels(pulse_store), "preferences": found}


def _reset_entry(pulse_store: Any, home: Path | None, lesson: dict) -> dict:
    """A lesson as `learned` lists it: a reset about a chat with the chat's
    profile, id and title, and its text naming the chat."""
    if (
        lesson["what"] == pulse_learning.RESET
        and lesson["kind"] == "place"
        and lesson["value"].startswith("chat:")
    ):
        lesson.update(_chat_of(pulse_store, home, lesson["value"]))
        lesson["text"] = pulse_learning.describe(lesson)
    return lesson


def _chat_of(pulse_store: Any, home: Path | None, place: str) -> dict[str, str]:
    """A chat place's profile, id and title (pulse_prefs.place); {} for
    another place, or one that names no chat."""
    parts = place.split(":", 2)
    if parts[0] != "chat" or len(parts) != 3:
        return {}
    _, profile, chat_id = parts
    return {
        "profile": profile,
        "chat_id": chat_id,
        "chat_title": _chat_title(pulse_store, home, profile, chat_id) if chat_id else "",
    }


def reset(
    pulse_store: Any,
    scope: Any,
    value: Any = "",
    now: float | None = None,
    home: Path | None = None,
) -> dict:
    """Forgets what learning holds about one thing, or everything
    (pulse_learning.reset); the lesson, which Undo takes back. Refused
    while Pulse is off, as a rating is."""
    if not pulse_store.get("enabled"):
        raise Refused("pulse_off")
    lesson = _learning(
        lambda: pulse_learning.reset(pulse_store, scope, value, time.time() if now is None else now)
    )
    return _reset_entry(pulse_store, home, pulse_learning.lesson_entry(lesson))


def state(pulse_store: Any, home: Path, now: float | None = None) -> dict[str, Any]:
    """Everything Settings > Pulse shows, as data. Times are epoch seconds."""
    now = time.time() if now is None else now
    chat, problem = pulse.home_chat(pulse_store, Path(home), looks_elsewhere=True)
    ticked = pulse_store.get("last_tick_at")
    running = _number(ticked) and now - ticked <= pulse.STALE_TICK_S
    lease = pulse_store.get(pulse_delivery.store.LEADER)
    zone = pulse.report_zone(pulse_store, Path(home), now)
    trouble = pulse.turn_trouble(pulse_store, zone) if pulse_store.get("enabled") else None
    usage = pulse_store.get("memory_usage")
    usage = usage if isinstance(usage, dict) else {}
    day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
    used, _ = pulse._spent_today(pulse_store, "memory", day)
    follow_used, follow_cap = pulse._spent_today(pulse_store, "followup", day)
    profiles = pulse_store.get("report_profiles")
    others = [name for name, _ in pulse.report.profile_homes(Path(home))]
    left_out = set(pulse_store.excluded_profiles())
    follow_usage = pulse_store.get("followup_usage")
    follow_usage = follow_usage if isinstance(follow_usage, dict) else {}
    return {
        "enabled": bool(pulse_store.get("enabled")),
        "running": bool(running),
        "stale_build": bool(running and pulse.lease_on_older_build(lease)),
        # Why this dashboard can't run it, as Settings says it (notifier#513).
        "host_problem": "" if running else pulse.host_problem(),
        "home_chat": {"id": chat.chat_id, "title": chat.title, "pinned": bool(chat.pinned)}
        if chat
        else None,
        # Its turns failing in a row (pulse.turn_trouble) is said here too, so
        # every Settings > Pulse that shows the chat's problem shows it.
        "home_problem": "\n".join(
            part for part in (problem, (trouble or {}).get("line", "")) if part
        ),
        "turn_trouble": trouble,
        "home_title": pulse_store.get("home_title") or "Pulse",
        # The profile Pulse runs in: Set up Pulse makes the chat there (issue 1681).
        "profile": pulse_proposals.profile_name(Path(home)),
        "model": pulse.turn_model(pulse_store),
        # What "Default" runs on: the model Pulse's own chat is set to; None, Hermes's main model.
        "default_model": pulse.chat_model(Path(home), chat.chat_id) if chat else None,
        "checks": pulse_store.counts(pulse.PROBE),
        "recent": [
            {
                "at": row["created_at"],
                "kind": row["kind"],
                "state": row["state"],
                "detail": row.get("detail") or "",
            }
            for row in pulse_store.recent(RECENT)
        ],
        "daily_report": bool(pulse_store.get("daily_report")),
        "report_times": [
            f"{hour:02d}:{minute:02d}"
            for hour, minute in pulse.report.report_times(pulse_store.get("report_time"))
        ],
        "time_zone": str(zone),
        "time_zone_set": pulse_store.get("time_zone") or "",
        "next_report_at": pulse.report.next_time(now, zone, pulse_store.get("report_time"))
        if pulse_store.get("daily_report")
        else None,
        "report_profiles": "all" if profiles == "all" else "this",
        # The other profiles it reads, and the ones left out by name that
        # are there now (issue 3241); a plugin without the second can't leave any out.
        "other_profiles": [name for name in others if name not in left_out]
        if profiles == "all"
        else [],
        "excluded_profiles": [name for name in others if name in left_out],
        "memory": bool(pulse_store.get("memory")),
        "memory_counts": pulse_store.item_counts(),
        "followups": bool(pulse_store.get("followups")),
        # Follow-ups run with memory, which finds the promises: off without it.
        "followups_active": bool(
            pulse_store.get("enabled")
            and pulse_store.get("followups")
            and pulse_store.get("memory")
        ),
        "followup_counts": pulse_store.followup_counts(),
        # The daily look ahead (pulse_ahead): runs with memory, like follow-ups.
        "look_ahead": pulse_ahead.enabled(pulse_store),
        # Deadlines from the Shortcuts inbox (pulse_memory.read_inbox): read with memory too.
        "inbox_deadlines": pulse_memory.inbox_on(pulse_store),
        # Whether Pulse's turns may look things up first (pulse_tools).
        "look_first": pulse.looks_first(pulse_store),
        # Where you are (pulse_places), and whether the phone shares its
        # location in the background, which it needs.
        "where": pulse_places.on(pulse_store),
        "where_ready": pulse_places.background(pulse_places.view(Path(home)), now),
        # Hide private reminders on the Lock Screen (pulse_push).
        "private_pushes": pulse_push.hides_private(pulse_store),
        # Walking past (pulse_spots): with Where you are, the phone watches shops.
        "spots": pulse_spots.on(pulse_store),
        "followup_usage": {
            key: int(follow_usage.get(key, 0) or 0) for key in ("checks", "tokens", "failed")
        },
        "followup_daily_tokens": follow_cap,
        "followup_tokens_today": follow_used,
        # Whether the budget was set, or comes with the nudge level.
        "followup_daily_tokens_set": _number(pulse_store.get("followup_daily_tokens")),
        "nudge": pulse_learning.nudge(pulse_store),
        "note": pulse.report.note(pulse_store),
        "levels": pulse_learning.levels(pulse_store),
        "unseen_cards": pulse_store.unseen_cards(),
        "brief_time": pulse.report.clock_text(
            pulse_store.get("brief_time") or pulse.brief.DEFAULT_TIME
        ),
        # Quiet times (pulse_quiet): the weekdays, the spell set, and whether it's quiet now and until when.
        "quiet_days": pulse_quiet.days(pulse_store),
        "quiet_until": pulse_quiet.until(pulse_store),
        "quiet_now": pulse_quiet.why(pulse_store, zone, now),
        "quiet_ends_at": pulse_quiet.ends_at(pulse_store, zone, now),
        # The night (pulse_hours): ["22:00", "07:00"], or [] for none; and whether it's night now.
        "night": pulse_hours.night_text(pulse_store),
        "night_now": pulse_hours.is_night(pulse_store, zone, now),
        "held_cards": pulse_store.held_count(),
        "memory_chunks": int(usage.get("chunks", 0) or 0),
        "memory_tokens": int(usage.get("tokens", 0) or 0),
        "daily_tokens": daily_tokens(pulse_store),
        "tokens_today": used,
        "backfill": backfill_state(pulse_store),
        "backfill_days": stored_days(pulse_store),
        "ratings": {
            kind: {"yes": yes, "no": no}
            for kind, (yes, no) in pulse.rating_counts(pulse_store).items()
        },
    }
