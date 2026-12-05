"""Limits and lifetimes of what the calls store keeps."""

from __future__ import annotations

import re
from typing import Any

FILE_NAME = "conduit-calls.json"


VERSION = 1


DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    # Call when the user asked for it ("call me when it's done").
    "when_asked": True,
    # Hermes may call on its own judgment (the conduit_call_user tool).
    "decides": False,
    # Call when Hermes waits on the user's approval or answer, or a turn fails.
    "alerts": False,
    # An alert about a turn the user follows on a screen (Hermes Desktop, the
    # dashboard, a terminal, or its chat open in Conduit) waits longer, and a
    # failed one there sends its notification (calls.py, notifier #474).
    "quiet_at_screen": True,
    "min_gap_s": 120,
    "per_hour": 6,
    "per_day": 20,
    # The user's own words on what's worth a call Hermes decides to make
    # ("only if production is down"): Hermes reads them before such a call
    # (call_tool). Empty: the skill's rule alone.
    "rules": "",
    # Saved places (Conduit's ids, location sharing) where the phone must
    # not ring: a call then sends the usual notification.
    # avoid_unknown_place: also hold calls while Conduit can't say where the
    # user is (no recent location, or sharing paused or off).
    "avoid_places": [],
    "avoid_unknown_place": False,
}


BOOL_SETTINGS = (
    "enabled",
    "when_asked",
    "decides",
    "alerts",
    "quiet_at_screen",
    "avoid_unknown_place",
)


MAX_AVOID_PLACES = 20


_PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}\Z")


MAX_RULES_CHARS = 500


# Inclusive bounds. per_day stops at the relay's own daily ceiling.
INT_BOUNDS: dict[str, tuple[int, int]] = {
    "min_gap_s": (30, 3600),
    "per_hour": (1, 30),
    "per_day": (1, 60),
}


OUTCOMES = ("done", "failed", "stopped")


# What an alert calls about: Hermes waits on the user.
ALERT_KINDS = ("approval", "question")


# Who asked for the watch: Conduit (the user, in a call), Hermes' tool, or an
# alert.
ORIGINS = ("conduit", "tool", "alert")


# An approval or question the user hasn't answered in this long calls.
ALERT_DELAY_S = 60


MAX_REASON_CHARS = 200


WATCH_TTL_S = 24 * 3600


MAX_WATCHES = 20


MAX_WATCH_SESSIONS = 4


MAX_TITLE_CHARS = 120


# A hold covers a running call between Conduit's renewals.
MAX_HOLD_S = 600


# Turn ends remembered so a watch that arrives just after its job ended still
# calls (the user hung up as the job finished). Only kept while calls are on.
RECENT_END_TTL_S = 30 * 60


MAX_RECENT_ENDS = 64


# Call times kept for the limits: no more than the highest daily limit allows.
MAX_HISTORY = INT_BOUNDS["per_day"][1]


HOUR_S = 3600


DAY_S = 24 * 3600


# Failed turns' decisions by seeded call id, for a replayed hook: kept as long
# as the relay remembers an event id.
MAX_SEEDED = 64


# How a call that rang ended without the user answering, as Conduit reports
# it: declined, or missed (rang out, silenced by Do Not Disturb, or reached a
# phone that was offline).
CALL_OUTCOMES = ("declined", "missed")


# What a call is about (the call request's kind).
CALL_KINDS = (*OUTCOMES, *ALERT_KINDS)


# Outcomes waiting for their session's next turn: older ones say nothing
# worth saying.
OUTCOME_TTL_S = 24 * 3600


MAX_OUTCOMES = 20


# Calls whose outcome a turn has taken, so a late retry of the report isn't
# heard twice: kept as long as an outcome could still arrive.
MAX_TOLD = 64


# What Hermes waits on in a chat: Conduit's "Needs you" list reads every
# one (``waiting_list``, issue 1705), and while an alert can call about it,
# a call answered on the Apple Watch, with no chat open, can read the
# choices or the command and answer them (hermes-conduit
# designs/hermes-call-clarify.md). Only a wait kept with alert calls on is
# ``followed``, so only those are a call's to read or answer. Gone once
# answered anywhere.
# As long as Hermes' longest clarify wait (clarify_loop's day), so a question
# still waiting stays listed; the list itself drops one Hermes gave up on
# sooner (``waiting_list``'s ``max_age``).
WAITING_TTL_S = 24 * 3600


# A call reads and answers a followed wait for as long as it always could, so
# an approval's follower still ends once its wait is that old.
FOLLOWED_TTL_S = 2 * 3600


# The choices a question's card shows, the first ones offered (events.MAX_BATCH_CHOICES).
CARD_MAX_CHOICES = 8


# Every chat waiting at once, in one profile.
MAX_WAITING = 32


# The list's line for a wait: an approval's description, a question's text.
MAX_WAITING_SUMMARY_CHARS = 240


MAX_WAITING_TITLE_CHARS = 120


MAX_WAITING_QUESTIONS = 8


MAX_WAITING_CHOICES = 12


MAX_WAITING_TEXT_CHARS = 600


MAX_WAITING_CHOICE_CHARS = 200


MAX_WAITING_COMMAND_CHARS = 600


MAX_WAITING_ANSWER_CHARS = 2000


# A kept answer: a multi-select's JSON list of choices can outgrow the
# words' limit, and a cut list would reach Hermes as broken JSON.
MAX_WAITING_KEPT_ANSWER_CHARS = MAX_WAITING_ANSWER_CHARS + MAX_WAITING_CHOICES * (
    2 * MAX_WAITING_CHOICE_CHARS + 4
)


APPROVAL_CHOICES = ("once", "deny")


# How a call's answer to an approval fared, so the call says so: sent (on
# its way), claimed (the agent's process is passing it on), resolved (Hermes
# took it), missed (no pending request was the one the call read out:
# answered on its card, or timed out), withdrawn (nothing picked it up in
# time, so it was taken back and the user answers in Conduit).
DELIVERY_STATES = ("sent", "claimed", "resolved", "missed", "withdrawn")


DELIVERY_TTL_S = 10 * 60


MAX_DELIVERED = 32


# Calls kept for Conduit on a computer, which hears of them by asking
# (GET /calls/rings), not from the relay: long enough for a few missed polls,
# short enough that a computer waking up never rings for an old call.
RING_TTL_S = 2 * 60


MAX_RINGS = 16


# Conduit on a computer asks for rings every few seconds while it runs. With
# no iPhone paired, a call rings a computer that asked within COMPUTER_LISTENS_S,
# and the call tool shows while one asked within COMPUTER_KNOWN_S (Hermes keeps
# a tool's availability for the whole process, so it can't follow the minute).
COMPUTER_LISTENS_S = 2 * 60


COMPUTER_KNOWN_S = 30 * DAY_S


# A computer's asks are noted at most this often: no write every few seconds.
COMPUTER_NOTE_EVERY_S = 30


RING_KINDS = ("done", "failed", "stopped", "approval", "question")


# Where a ring stands: still ringing, or settled by the device that acted on
# it (a call started on any device answers it; a decline or a missed call
# reported from any device settles it so). A computer stops ringing for one
# settled anywhere.
RING_STATES = ("ringing", "answered", "declined", "missed")


# A call started this soon after a ring answers it, whichever device still
# rang or declined: longer than the iPhone and a computer ring.
RING_ANSWER_WINDOW_S = 60


# How long a call waits to hear how its approval answer fared: longer than
# the agent's process takes to pass it on (calls.APPROVAL_ANSWER_POLL_S and
# APPROVAL_MATCH_TRIES), well within the Watch relay's wait.
APPROVAL_DELIVERY_WAIT_S = 10.0


# A Hermes session key, kept whole: one with a control character or over this
# many UTF-8 bytes is dropped, never cut. The same rule as the plugin's
# events.session_key; this module imports nothing from the plugin package.
SESSION_KEY_MAX_BYTES = 512


_SESSION_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


# The shape the call event carries (events.sanitize_call).
_WATCH_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")


# A group room's id, as events.py checks it.
_ROOM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


NOT_READY_KEPT = 64
