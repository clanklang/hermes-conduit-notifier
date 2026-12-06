"""Shared presentation limits and value normalization."""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

FILE_NAME = "conduit-present.json"
VERSION = 1

STATES = ("waiting", "confirmed", "declined", "edit", "expired", "cancelled")
# What a phone reports for a prompt the user answered, and how.
OUTCOMES = ("confirmed", "declined", "edit")
# "auto": Conduit opened Apple Maps for a navigate prompt itself, because the
# user was in that chat with Conduit open.
VIAS = ("tap", "voice", "auto")
# How a computer's ask answered in its own dialog reads: not a phone's tap.
PC_VIA = "computer"
# What a navigate prompt (conduit_maps navigate) carries: where to and how.
# Conduit opens Apple Maps with these when the user says go.
MAPS_MODES = ("driving", "walking", "transit", "cycling")
# What a Conduit that opens Apple Maps for a navigate prompt says it can do.
# Only such a Conduit gets one, and only its answer counts: another would show
# it as a plain confirm, and its yes would never open Maps.
NAVIGATE_FEATURE = "maps-navigate"
MAX_MAPS_TO_CHARS = 200
# How many capability names a device's exchange keeps. Each Conduit feature
# that changes what the host sends adds one, so the bound leaves room for
# years of them: iOS build 284 sent 19 and 16 dropped the last three
# (placed-boards, Pulse looks), issue 1147. Names past it are dropped, so keep
# it well above the longest list Conduit sends (tests/test_present.py).
MAX_FEATURES = 64
# A room's ask (room_asks, Ask me first): an agent in a room with other
# people's agents asks its owner before it shares something. Only a Conduit
# that says it shows them gets one, and only its answer counts: another would
# show it as a plain confirm, whose Edit opens the room's hidden session.
ROOM_ASK_FEATURE = "room-asks"
ROOM_ASK_TTL_MINUTES = 24 * 60
# A room's work ask (work_tool, Linked Rooms' Run work): an agent asks its
# owner before it starts work for a room with other people's agents, or sends
# running work more. Only a Conduit that says it shows them gets one (Start,
# Change it, Don't start), and only its answer counts: a room's-asks Conduit
# would offer Share and Say instead.
ROOM_WORK_FEATURE = "room-work"
MAX_ROOM_ASKS_WAITING = 3
ROOM_ASKS_PER_HOUR = 6
ROOM_ASKS_ALL_PER_HOUR = 12
MAX_ROOM_ASKS_SHOWN = 40
MAX_ROOM_BUDGETS = 64
MAX_ROOM_ANSWERS_KEPT = 10
MAX_ROOM_ANSWERS_KEPT_ALL = 60
MAX_ROOM_ID_CHARS = 128
MAX_ROOM_NAME_CHARS = 80
# A Link's ask (link_asks, N9): a linked person's Hermes asks this one, and its
# owner answers. Only a Conduit that says it shows them gets one, and only its
# answer counts. ``link.share`` says whether there's an answer to share (a
# question has none: only Say instead and Don't share). It waits with a room's
# asks, under their caps; link_asks keeps each Link's budget.
LINK_ASK_FEATURE = "link-asks"
MAX_LINK_ID_CHARS = 48
# A computer's ask (pc_control_tool, Control from Hermes): a chat's first
# action on the user's computer asks whether that chat may drive it, on the
# computer and on every Conduit that exchanges here, and the first answer
# counts (settle_pc). Only a Conduit that says it shows them gets one (Allow,
# Don't Allow, no Edit); on the computer it's about, Conduit leaves it to its
# own dialog.
PC_ASK_FEATURE = "pc-asks"
PC_ASK_TTL_MINUTES = 3
MAX_PC_ID_CHARS = 64

MAX_TITLE_CHARS = 80
MAX_PREVIEW_CHARS = 2000
MAX_ACTION_LABEL_CHARS = 24
MAX_SPOKEN_YES = 5
MAX_SPOKEN_YES_CHARS = 40
MAX_EDIT_TEXT_CHARS = 2000
MAX_DEVICE_NAME_CHARS = 60
MAX_DEVICES = 8
MAX_WAITING = 20
MAX_PROMPTS = 50
MAX_RESULTS = 40
# Cards conduit_show puts on a call's screen: how long a phone may still pick
# one up, how many are kept, and how many Hermes may show an hour.
CARD_TTL_S = 10 * 60
MAX_CARDS = 20
CARDS_PER_HOUR = 60
MAX_CARD_TITLE_CHARS = 80
MAX_CARD_MARKDOWN_CHARS = 8000
# What a phone that shows cards says it can do, and how recently it must have
# exchanged for Hermes to count on it (a phone in a voice conversation
# exchanges at least every reply).
SHOW_FEATURE = "show-cards"
SHOW_DEVICE_RECENT_S = 6 * 3600
# What a Conduit that draws cards in chats says. Cards a feature names
# (info-cards…) stay in a chat's history, which any of the user's Conduits may
# open, so they need every Conduit that draws cards and exchanged within this
# long to say it draws them.
CHAT_CARDS_FEATURE = "chat-cards"
CARD_DEVICE_RECENT_S = 30 * 24 * 3600
# A feature every Conduit must say (board-cards, room-boards…) counts only the
# Conduits used this recently, so an old install left on a drawer iPad doesn't
# hold back boards on the phone in use (Eric, 2026-11-04: three days).
FEATURE_DEVICE_RECENT_S = 3 * 24 * 3600
# How often an unchanged phone's last-seen time is refreshed.
SEEN_REFRESH_S = 60
DEFAULT_TTL_MINUTES = 30
MAX_TTL_MINUTES = 24 * 60
# Answered, expired and cancelled prompts are kept a week so the next chat can
# still tell what happened.
FINISHED_TTL_S = 7 * 24 * 3600
# Prompts Hermes may show per hour, as settings changes. Advisory: the
# dashboard's auth and the route's own limiter are the boundary.
PER_HOUR = 20
HOUR_S = 3600
# A device not seen for this long is forgotten.
DEVICE_TTL_S = 60 * 24 * 3600

_INSTALLATION = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_PROMPT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
# A Hermes session key, kept whole: one with a control character or over this
# many UTF-8 bytes is dropped, never cut. The same rule as the plugin's
# events.session_key; this module imports nothing from the plugin package.
SESSION_KEY_MAX_BYTES = 512
_SESSION_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# What the phone needs to show a prompt; the rest stays on this host.

StateLock = Callable[[], AbstractContextManager[dict[str, Any]]]


class PresentError(ValueError):
    """A prompt this store won't keep; ``code`` is a short machine word."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _session_key(value: Any) -> str:
    """``value`` unchanged when it is a session key, else "" (events.session_key)."""
    if not isinstance(value, str) or not value or _SESSION_KEY_CONTROL.search(value):
        return ""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return ""
    return value if size <= SESSION_KEY_MAX_BYTES else ""


def _line(value: Any, limit: int) -> str:
    """One line of printable text, trimmed; empty when ``value`` isn't text."""
    if not isinstance(value, str):
        return ""
    # Line breaks, tabs and other controls become spaces, not glue.
    text = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    return text[:limit]


def _text(value: Any, limit: int) -> str:
    """Multi-line printable text (Markdown keeps its line breaks), trimmed."""
    if not isinstance(value, str):
        return ""
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = [
        "".join(char if char.isprintable() else " " for char in line).rstrip() for line in lines
    ]
    return "\n".join(kept).strip("\n").strip()[:limit]


def first_line(preview: str) -> str:
    """The preview's first non-empty line, trimmed: the wake's body."""
    return next((line.strip() for line in preview.split("\n") if line.strip()), "")
