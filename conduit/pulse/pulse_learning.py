"""What the user's ratings and reasons change (designs/pulse-learning.md).

Everything Pulse brings the user becomes a card (Conduit's Pulse screen
lists them). What the user does with a card changes what Pulse does, in
code, not as a hint to a model:

- A thumbs up or down, Do it and Done are signals (pulse_store's signals):
  pulse_prefs learns from them which kinds, chats and timings are worth
  bringing up and how loudly, slowly and fading, and the report's router
  and the follow-ups use what it learned.
- Each kind has a level on the loudness ladder: ``push`` (a push),
  ``screen`` (a card in the Pulse screen, no push), ``brief`` (a card held
  for the morning brief, which stamps ``briefed_at``; until the brief is
  built it waits in the Pulse screen), ``off`` (not checked at all). The
  level is what the user set, or "too often" set: a ceiling. Learning moves
  things below it, never above.
- A thumbs down can carry a reason, on a follow-up or a report card alike,
  and it acts at once:
  - ``not_relevant``: a rule, "no updates about this": that chat's items are
    closed before Pulse speaks, the report leaves out what comes from it,
    and a follow-up's topic goes to every check;
  - ``already_knew``: checks skip news the user already saw in that chat,
    and the report's list leaves out what its chats show they know;
  - ``too_late``: checks come sooner (half the wait, at most twice), and
    the report counts that kind as due sooner and is told to bring it up
    earlier;
  - ``too_often``: the kind moves to the morning brief at once;
  - ``wrong_time``: the card comes back at a better time
    (pulse_followup.wrong_time_rest), and one that pushed closes the part
    of the day it came in for its kind (``closed_parts``: pulse_hours holds
    its pushes then). It's no thumb: the timing was wrong, not the card.

Each reason's change is a lesson row; the Pulse screen lists them and
undoing one puts Pulse back the way it was for what comes next (promises a
rule already closed stay closed, checks already brought forward stay
sooner). So is a reset (``reset``): it forgets what the signals taught
about one kind, place or timing, a kind's loudness, or everything, and
undoing it counts them again.
"""

from __future__ import annotations

import re
from typing import Any

from ... import compaction_skip as compaction_skip  # ty: ignore[import-not-found]
from . import pulse_dates as dates  # noqa: F401
from . import pulse_hours as hours
from . import pulse_picks as picks  # noqa: F401
from . import pulse_prefs as prefs
from . import pulse_store as store
from .learning_cards import _REPORT_ITEM as _REPORT_ITEM
from .learning_cards import _REPORT_NOTHING as _REPORT_NOTHING
from .learning_cards import NOTICED as NOTICED
from .learning_cards import NOTICED_NEWS_LIMIT as NOTICED_NEWS_LIMIT
from .learning_cards import TURN_KINDS as TURN_KINDS
from .learning_cards import TURN_NEWS_LIMIT as TURN_NEWS_LIMIT
from .learning_cards import add_card as add_card
from .learning_cards import add_noticed_cards as add_noticed_cards
from .learning_cards import add_turn_card as add_turn_card
from .learning_cards import card_entry as card_entry
from .learning_cards import drop_empty_turns as drop_empty_turns
from .learning_cards import empty_turn as empty_turn
from .learning_cards import factor_entry as factor_entry
from .learning_cards import factor_json as factor_json
from .learning_cards import left_out_card as left_out_card
from .learning_cards import looked_json as looked_json
from .learning_feedback import _RESET_PLACE as _RESET_PLACE
from .learning_feedback import ACT_DONE_BY as ACT_DONE_BY
from .learning_feedback import CHECKED_BY as CHECKED_BY
from .learning_feedback import DONE_BY as DONE_BY
from .learning_feedback import HELD_DONE_BY as HELD_DONE_BY
from .learning_feedback import RESET_VALUE_LIMIT as RESET_VALUE_LIMIT
from .learning_feedback import RESTED_DONE_BY as RESTED_DONE_BY
from .learning_feedback import SET as SET
from .learning_feedback import TOLD_BY as TOLD_BY
from .learning_feedback import TOO_OFTEN as TOO_OFTEN
from .learning_feedback import Invalid as Invalid
from .learning_feedback import _lesson as _lesson
from .learning_feedback import _plain as _plain
from .learning_feedback import action_card as action_card
from .learning_feedback import dismiss as dismiss
from .learning_feedback import done as done
from .learning_feedback import lesson_kind as lesson_kind
from .learning_feedback import rate as rate
from .learning_feedback import reset as reset
from .learning_feedback import set_level as set_level
from .learning_feedback import source_chat as source_chat
from .learning_feedback import told as told
from .learning_feedback import undo as undo

LEVELS = prefs.LEVELS
# The kinds whose level the user sets: follow-ups, deadlines from the
# Shortcuts inbox (pulse_memory.read_inbox) and next steps (a report's
# "next", after something got done or an event ended), which start held for
# the morning brief, so none pushes on its own until the user turns them up.
DEFAULT_LEVELS = {"followup": "push", "deadline": "brief", "next": "brief"}
RATINGS = ("up", "down")
WRONG_TIME = store.WRONG_TIME
REASONS = ("not_relevant", "already_knew", "too_late", "too_often", WRONG_TIME)
SOONER = 0.5
MAX_SOONER = 2
# The level lessons that set a ceiling: the user's own, and "too often".
# Before learning, two net thumbs stepped a kind along the ladder as a lesson
# (cause STEPPED); the store retires those once, its thumbs being signals now.
STEPPED = store.STEPPED_CAUSES
LEVEL, RULE, SOONER_LESSON, SEEN = "level", "rule", "sooner", "seen"
# "Wrong time": a part of the day (pulse_hours.PARTS, its value) closed for a kind's pushes.
PART = "part"
PART_WORDS = {
    hours.MORNING: "in the morning",
    hours.MIDDAY: "in the middle of the day",
    hours.EVENING: "in the evening",
    hours.NIGHT: "at night",
}
# A reset: its kind is what it forgets (pulse_prefs.RESET_SCOPES), its
# value which one ("" for everything).
RESET = store.RESET
TOPIC_LIMIT = 200
CARDS = 100

# How much Pulse nudges, the user's own pick (Settings > Pulse, `pulse nudge`):
# reminders a day, how soon checks come round (times the ratings' pace), the
# follow-up token budget when none is set, and how high the report's bar is.
NUDGES = {
    "gentle": {"reminders": 1, "pace": 1.5, "followup_tokens": 60_000},
    "balanced": {"reminders": 3, "pace": 1.0, "followup_tokens": 150_000},
    "eager": {"reminders": 6, "pace": 0.5, "followup_tokens": 300_000},
}
DEFAULT_NUDGE = "balanced"

KIND_NAMES = {"followup": "Follow-ups", "deadline": "Deadlines", "next": "Next steps"}
LEVEL_NAMES = {
    "push": "sent with a push",
    "screen": "shown in Pulse without a push",
    "brief": "held for the morning brief",
    "off": "off",
}
# A place's source in words, where its name alone says too little.
SOURCE_NAMES = {"inbox": "the Shortcuts inbox"}


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# A follow-up still open a week on (a watch, a month) with nothing showing it
# happened: the follow-up row keeps this line as its mark (pulse_followup).
STALE_NEWS = "It has been over a week and nothing shows it happened."


def stale_news(text: Any, kind: str = "") -> str:
    """The week-old "still want it?" as its card says it: what was said
    first, so the card stands on its own (Eric, 2026-11-01: "none of them
    really tell me what it is"). ``text``: the item's; a watch waits a
    month."""
    what = _clip(text, 300).rstrip(" .")
    if not what:
        return STALE_NEWS
    span = "month" if kind == "watch" else "week"
    stop = "" if what[-1] in "?!…" else "."
    return f"{what}{stop} That was over a {span} ago, and nothing shows it happened. Still want it?"


def shown_news(pulse_store: store.PulseStore, card: dict) -> str:
    """A card's news as the screen and the brief say it: a week-old ask
    made before it named what it's about says it from its title and its
    item's kind."""
    if card.get("kind") != "followup" or card.get("news") != STALE_NEWS:
        return card.get("news") or ""
    item = pulse_store.item(card["item_id"]) if card.get("item_id") is not None else None
    return stale_news(card.get("title"), (item or {}).get("kind") or "")


def level(pulse_store: store.PulseStore, kind: str) -> str:
    """The kind's level, a ceiling: its newest level lesson still in force
    (the user's, or "too often"), else its default."""
    lessons = [
        lesson
        for lesson in pulse_store.lessons(kind, LEVEL)
        if lesson["value"] in LEVELS and lesson["cause"] not in STEPPED
    ]
    return lessons[-1]["value"] if lessons else DEFAULT_LEVELS.get(kind, "push")


def nudge(pulse_store: store.PulseStore) -> str:
    value = pulse_store.get("nudge")
    return value if isinstance(value, str) and value in NUDGES else DEFAULT_NUDGE


def nudging(pulse_store: store.PulseStore) -> dict[str, Any]:
    return dict(NUDGES[nudge(pulse_store)])


def pace(pulse_store: store.PulseStore, kind: str) -> float:
    """How much of the usual wait a check waits: the nudge level's share,
    less after "too late" ratings."""
    return nudging(pulse_store)["pace"] * SOONER ** min(
        len(pulse_store.lessons(kind, SOONER_LESSON)), MAX_SOONER
    )


def report_pace(pulse_store: store.PulseStore, kind: str) -> float:
    """How much sooner a report kind counts as due after "too late" on its
    cards (pulse_prefs.band's ``pace``): 1, then half, at most a quarter."""
    return SOONER ** min(len(pulse_store.lessons(kind, SOONER_LESSON)), MAX_SOONER)


def report_lessons(pulse_store: store.PulseStore, what: str) -> list[str]:
    """The report kinds with a ``what`` lesson ("already knew": SEEN, "too
    late": SOONER_LESSON) in force, for the report's list to be told."""
    return sorted(
        {
            lesson["kind"]
            for lesson in pulse_store.lessons(what=what)
            if lesson["kind"] != "followup"
        }
    )


def skips_seen(pulse_store: store.PulseStore, kind: str) -> bool:
    return bool(pulse_store.lessons(kind, SEEN))


def closed_parts(pulse_store: store.PulseStore, kind: str) -> set[str]:
    """The parts of the day "wrong time" closed for the kind's pushes."""
    return {
        lesson["value"]
        for lesson in pulse_store.lessons(kind, PART)
        if lesson["value"] in hours.PARTS
    }


def rules(pulse_store: store.PulseStore, kind: str) -> list[dict]:
    return pulse_store.lessons(kind, RULE)


def chat_rules(pulse_store: store.PulseStore) -> list[dict]:
    """Every "not relevant" rule in force: one made on a follow-up and one
    made on a report card both cover their chat for both."""
    return rules(pulse_store, "followup") + rules(pulse_store, NOTICED)


def muted_by(pulse_store: store.PulseStore, kind: str, profile: str, chat_id: str) -> dict | None:
    """The rule that closes this chat's items, if any (``chat_rules``;
    ``kind`` is kept for callers)."""
    return next(
        (
            rule
            for rule in chat_rules(pulse_store)
            if rule["chat_id"] and rule["chat_id"] == chat_id and rule["profile"] == profile
        ),
        None,
    )


def describe(lesson: dict) -> str:
    kind = KIND_NAMES.get(lesson["kind"], lesson["kind"])
    what = lesson["what"]
    if what == LEVEL:
        text = f"{kind}: {LEVEL_NAMES.get(lesson['value'], lesson['value'])}"
    elif what == RULE:
        text = f'{kind}: no updates about "{lesson["value"]}"'
    elif what == SOONER_LESSON:
        text = f"{kind}: check sooner"
    elif what == SEEN:
        text = f"{kind}: skip what you already saw in the chat"
    elif what == PART:
        text = f"{kind}: no pushes {PART_WORDS.get(lesson['value'], lesson['value'])}"
    elif what == RESET:
        return (
            "Forgot everything learned before this"
            if lesson["kind"] == prefs.EVERYTHING
            else f"Forgot what was learned about {preference_words(lesson['kind'], lesson['value'], lesson.get('chat_title'))}"
        )
    else:
        text = f"{kind}: {what}"
    return text + (f" ({lesson['cause']})" if lesson["cause"] and lesson["cause"] != "set" else "")


def preference_words(scope: str, value: str, chat_title: str | None = None) -> str:
    """What a preference or a reset is about, in words for `pulse learned`;
    ``chat_title``: a chat place's title, when it's known."""
    if scope == prefs.LOUD:
        return f"how loudly {KIND_NAMES.get(value, value)} come up"
    if scope == "kind":
        return f"{KIND_NAMES.get(value, value)} items"
    if scope == "timely":
        return prefs.TIMELY_WORDS.get(value, value)
    if scope == "place":
        return (
            f"things from {chat_title or 'a chat'}"
            if value.startswith("chat:")
            else f"things about {value[5:]}"
            if value.startswith("area:")
            else f"things from {SOURCE_NAMES.get(value[7:], value[7:])}"
            if value.startswith("source:")
            else value
        )
    return "what Pulse brings up" if scope == "all" else value


def lesson_entry(lesson: dict) -> dict[str, Any]:
    return {
        "id": lesson["id"],
        "kind": lesson["kind"],
        "what": lesson["what"],
        "value": lesson["value"],
        "chat_id": lesson["chat_id"],
        "profile": lesson["profile"],
        "card_id": lesson["card_id"],
        "cause": lesson["cause"],
        "created_at": lesson["created_at"],
        "text": describe(lesson),
    }


def learned(pulse_store: store.PulseStore) -> list[dict]:
    """The lessons in force, newest first. A level lesson an even newer one
    replaced is left out (undoing that newer one brings it back), and so is
    a two-thumb step from before learning, which ``level`` ignores too."""
    current = {}
    for lesson in pulse_store.lessons(what=LEVEL):
        if lesson["cause"] not in STEPPED:
            current[lesson["kind"]] = lesson["id"]
    return [
        lesson_entry(lesson)
        for lesson in reversed(pulse_store.lessons())
        if lesson["what"] != LEVEL or current.get(lesson["kind"]) == lesson["id"]
    ]


def levels(pulse_store: store.PulseStore) -> dict[str, str]:
    return {kind: level(pulse_store, kind) for kind in DEFAULT_LEVELS}
