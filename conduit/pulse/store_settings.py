"""Pulse store defaults and setting keys."""

from __future__ import annotations

from typing import Any

DB_NAME = "conduit-pulse.db"


# How long the store waits on another process's write before giving up.
BUSY_TIMEOUT_S = 5.0


DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "home_title": "Pulse",
    "probe_interval_hours": 6.0,
    "probe_requested": False,
    # A session key chosen with `pulse home`, over the chat found by title.
    "home_session_key": "",
    # Settings > Pulse's model ({"provider", "model"}): Pulse's chat stays on
    # it, put back before each Pulse turn. None leaves the chat's own.
    "turn_model": None,
    # When the gateway's loop last ran with Pulse on (time.time()).
    "last_tick_at": None,
    # The shadow report: on while Pulse is, at these local times, in the
    # phone's time zone unless one is set here.
    "daily_report": True,
    "report_time": "08:00,13:00,18:00",
    "time_zone": "",
    "report_requested": False,
    # "all": the report and memory also read every other profile's chats,
    # memories and cron jobs (Bot Mode's bots are profiles); "this": only
    # this profile.
    "report_profiles": "all",
    # Under "all", the other profiles left out by name (issue 3241): Pulse
    # reads none of their chats, memories or cron jobs.
    "report_excluded": [],
    # Memory (pulse_memory): on while Pulse is. It reads chats written after
    # ``memory_since`` (set when it first runs), at most every few minutes.
    "memory": True,
    # Follow-ups (pulse_followup): Pulse checks on what Hermes promised and
    # brings the news to the home chat. On while Pulse and memory are.
    "followups": True,
    # The morning brief (pulse_brief): every day at this local time, an hour
    # before the first report by default so the two don't arrive together.
    "brief_time": "07:00",
    # The look ahead (pulse_ahead): once a day before the brief, the next two
    # weeks' dates and plans. On while Pulse memory is.
    "look_ahead": True,
    "ahead_requested": False,  # `pulse ahead now`
    # Deadlines from the Shortcuts inbox (pulse_memory.read_inbox): memory
    # also reads what the phone's automations log and keeps deadlines, like a
    # trial ending or a bill due. On while Pulse memory is.
    "inbox_deadlines": True,
    # Looking things up first (pulse_tools): a report, follow-up or brief turn
    # may read the calendar, contacts and Maps before it speaks. On with Pulse.
    "look_first": True,
    # Where you are (pulse_places): Pulse reads the location Conduit shares
    # in the background, for what waits for a place and for its look-ups.
    # Off until the user turns it on.
    "where": False,
    # Walking past (pulse_spots): with Where you are, the phone watches a few
    # shops near the user for what the look ahead held for one. On with it.
    "spots": True,
    # Hide private reminders on the Lock Screen (pulse_push): a push about a
    # gift, a surprise, someone's day, health or money says only "Pulse has
    # something for you". On until the user turns it off.
    "private_pushes": True,
    # Quiet times (pulse_quiet): the weekdays Pulse keeps to itself (Monday
    # 0 to Sunday 6) and when a quiet spell ends (epoch seconds), in the
    # user's time zone.
    "quiet_days": [],
    "quiet_until": None,
    # The night (pulse_hours): from and to, "HH:MM" in the user's time zone;
    # nothing pushes in it unless it can't wait. [] for none.
    "night": ["22:00", "07:00"],
    "memory_since": None,
    "memory_run_at": 0.0,
    "memory_requested": False,
    "followups_now_requested": None,  # when `pulse followups now` asked (pulse_followup)
    # Memory stops for the day once its model calls used this many tokens.
    "memory_daily_tokens": 300_000,
    # Follow-up checks have their own day, so a backfill that spends
    # memory's can't keep promises and to-dos from being checked.
    "followup_daily_tokens": None,  # None: the nudge level's
    "followup_today": None,  # {"day", "tokens"}
    "nudge": "balanced",  # gentle, balanced or eager: pulse_learning.NUDGES
    # A backfill of older history: {"from", "to", "days", "active", "done"},
    # read after the chats as they happen (pulse_memory.run).
    "memory_backfill": None,
    "memory_backfill_days": 30,  # what `pulse memory backfill start` reads
    "memory_backfill_unreadable": [],  # profiles the backfill couldn't read on its last run
}


# Which process runs the loop: {"owner": "host:pid", "until": time.time(), "build": pulse.build_stamp()}.
LEADER = "leader"


# Whether Pulse memory reads the Shortcuts inbox for deadlines (DEFAULTS), and
# where it read to (pulse_memory.read_inbox): [received_at, device, event id]
# of the last event it read.
INBOX_SETTING = "inbox_deadlines"


INBOX_MARK = "inbox_mark"


# Whether Pulse's turns may look things up first (DEFAULTS, pulse_tools).
LOOK_SETTING = "look_first"


# Whether Pulse reads where the user is (DEFAULTS, pulse_places).
WHERE_SETTING = "where"


# How long a moment is kept (pulse_places).
MOMENTS_KEEP_S = 86400.0


# A deadline from the inbox is deleted this long after it's done, forgotten,
# replaced or expired (pulse_memory.forget_inbox): Undo works that long.
INBOX_FORGET_S = 86400.0


# The report attempts split into such cards, newest last: their typed
# ratings aren't read, so an item isn't counted twice.
SPLIT_REPORTS = "split_reports"


# The items_json of a split report's ratings row: it holds no ratings and takes none.
SPLIT_ITEMS = '"split"'
