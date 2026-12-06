"""Match saved places and enrich events with relevant Pulse memories."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from datetime import datetime, tzinfo
from datetime import time as clock
from pathlib import Path
from typing import Any

from . import pulse_dates
from . import pulse_followup as followup
from . import pulse_memory as memory
from . import pulse_places as _runtime
from . import pulse_report as report

# A place's kind, by the words people use for it. Only "the" and "a" are
# left out before matching, so "her place" isn't the user's home.
KIND_WORDS = {
    "home": ("home", "my place", "my house", "house", "my flat", "my apartment"),
    "work": ("work", "office", "my office", "workplace", "my work"),
    "gym": ("gym", "my gym"),
    "school": ("school", "my school"),
}


# Words a place's name match leaves out.
_SKIP = frozenset({"the", "a", "an", "my", "our", "at", "to", "in", "on", "of", "and", "&"})


_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


_QUOTES = str.maketrans(
    {"\N{RIGHT SINGLE QUOTATION MARK}": "'", "\N{LEFT SINGLE QUOTATION MARK}": "'", "`": "'"}
)


# What a saved place's kind is called, to look up what Pulse remembers about it.
KIND_KEYS = {
    "home": ("home", "house", "flat", "apartment"),
    "work": ("work", "office", "workplace"),
    "gym": ("gym",),
    "school": ("school",),
}


# What a morning brief or a moment brings along at most.
MAX_RELATED = 5


# A word in this share of what Pulse remembers (and in RARE_MIN items at
# least) is too common to relate an item by itself, unless it's a name.
RARE_SHARE = 0.1


RARE_MIN = 5


MAX_EVENTS = 40


_KEY = re.compile(r"[^\W\d_][^\W_]{2,}")


_LETTERS = re.compile(r"[^\W\d_]+")


# Words of three letters or more that name nothing: Hermes is in every
# promise, and dates and meetings in most items and events. Stemmed, so
# their other forms go too ("Mondays"; memory's stem takes one ending, so
# "meetings" is listed).
_COMMON = frozenset(
    memory.stem(word)
    for word in (
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "onto",
        "about",
        "this",
        "that",
        "these",
        "those",
        "your",
        "you",
        "our",
        "ours",
        "their",
        "them",
        "they",
        "his",
        "her",
        "hers",
        "its",
        "are",
        "was",
        "were",
        "will",
        "would",
        "can",
        "could",
        "should",
        "may",
        "might",
        "must",
        "not",
        "but",
        "all",
        "any",
        "some",
        "out",
        "off",
        "over",
        "under",
        "then",
        "than",
        "when",
        "what",
        "who",
        "how",
        "why",
        "where",
        "there",
        "here",
        "has",
        "have",
        "had",
        "get",
        "got",
        "via",
        "per",
        "new",
        "next",
        "last",
        "mine",
        "user",
        "hermes",
        "day",
        "today",
        "tomorrow",
        "tonight",
        "week",
        "weekend",
        "month",
        "year",
        "morning",
        "mornings",
        "afternoon",
        "evening",
        "evenings",
        "night",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "january",
        "february",
        "march",
        "april",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "meeting",
        "meetings",
        "call",
        "sync",
        "standup",
        "appointment",
        "event",
    )
)


def _phrase(text: Any) -> str:
    """Lower case, curly quotes made straight, "the" and "a" left out."""
    words = _WORD.findall(str(text or "").translate(_QUOTES).casefold())
    return " ".join(word for word in words if word not in ("the", "a", "an"))


def _tokens(text: Any) -> frozenset:
    """A name's words, possessives without their 's, leaving out _SKIP."""
    words = (
        re.sub(r"'s?$", "", word)
        for word in _WORD.findall(str(text or "").translate(_QUOTES).casefold())
    )
    return frozenset(word for word in words if word and word not in _SKIP)


def matcher(place: dict[str, Any]) -> Callable[[Any], bool]:
    """Whether the place words said for an item name ``place`` ({"name",
    "kind"}): its name, its kind's words ("the office" for work), or a name
    whose words all appear in the other ("Costco" and "Costco Wholesale").
    A kind's words name only a place of that kind, or one named just that:
    "home" isn't Home Depot. The place's own words are read once, for a
    moment's many items."""
    name, theirs = _phrase(place.get("name")), _tokens(place.get("name"))
    own = KIND_WORDS.get(str(place.get("kind") or ""), ())

    def match(words: Any) -> bool:
        said = _phrase(words)
        if not said:
            return False
        if said == name or said in own:
            return True
        if any(said in kind_words for kind_words in KIND_WORDS.values()):
            return False
        mine = _tokens(words)
        return bool(mine) and bool(theirs) and (mine <= theirs or theirs <= mine)

    return match


def matches(words: Any, place: dict[str, Any]) -> bool:
    """Whether ``words`` name ``place`` (``matcher``)."""
    return matcher(place)(words)


def saved(found: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The saved places in ``found`` (``view``) Pulse may name: never a private one."""
    places = (found or {}).get("places") or {}
    return [
        place for place in places.values() if isinstance(place, dict) and not place.get("private")
    ]


def place_for(words: Any, places: Sequence[dict[str, Any]]) -> str | None:
    """The name of the first saved place the words match, or None."""
    return next((str(place.get("name") or "") for place in places if matches(words, place)), None)


def waiting(pulse_store: Any, event: str = "") -> list[dict]:
    """Open items that wait for a place (pulse_followup.waits_for_place),
    for ``event`` ("arrive" or "leave") when given."""
    return [
        item
        for kind in followup.PLACE_KINDS
        for item in pulse_store.open_items(kind)
        if followup.waits_for_place(item)
        and (not event or (item.get("place_on") or "arrive") == event)
    ]


def key_words(text: Any) -> frozenset:
    """The words of three letters or more in ``text`` that name something,
    as memory stems them (pulse_memory.stem), so "Dan's" meets "Dan"."""
    words = (
        memory.stem(word) for word in _KEY.findall(str(text or "").translate(_QUOTES).casefold())
    )
    return frozenset(word for word in words if word not in _COMMON)


def title_names(title: Any) -> frozenset:
    """The names in an event's title: its capitalized words after the
    first ("Lunch with Dan", "Dinner at Mum's"), when a word in lower case
    shows it isn't written in Title Case ("Design Review" names nothing)."""
    words = _LETTERS.findall(str(title or "").translate(_QUOTES))
    if not any(word[0].islower() for word in words):
        return frozenset()
    return key_words(" ".join(word for word in words[1:] if word[0].isupper()))


def event_keys(event: dict) -> tuple[frozenset, frozenset]:
    """What a calendar event is about: the words of its title and location,
    and of these the names (``Memories.related``): the people in it, when
    the phone shares them, and the names in its title."""
    people = " ".join(
        str(person.get("name") or "")
        for person in event.get("attendees") or []
        if isinstance(person, dict)
    )
    names = key_words(people) | title_names(event.get("title"))
    return key_words(f"{event.get('title') or ''} {event.get('location') or ''}") | names, names


_KIND_KEYS = key_words(" ".join(word for words in KIND_KEYS.values() for word in words))


def place_keys(name: Any, kind: Any) -> tuple[frozenset, frozenset]:
    """What a saved place is called: its name's words and its kind's, and
    of these the names (``Memories.related``): its name's words but a
    kind's ("Mum's": mum; "Home": none)."""
    names = key_words(name) - _KIND_KEYS
    return key_words(" ".join(KIND_KEYS.get(str(kind or ""), ()))) | names, names


class Memories:
    """What Pulse remembers, each item's words read once (``key_words``), to
    look up what relates to an event or a place."""

    def __init__(self, items: Sequence[dict]) -> None:
        self.items = [(item, key_words(f"{item['text']} {item['evidence']}")) for item in items]
        self.counts = Counter(word for _, words in self.items for word in words)
        self.rare = max(RARE_MIN, int(len(self.items) * RARE_SHARE))

    def related(
        self,
        keys: Collection[str],
        names: Collection[str] = (),
        *,
        exclude: Collection[int] = (),
        limit: int = MAX_RELATED,
    ) -> list[dict]:
        """The items sharing a name with ``keys`` (``names``: a person, a
        place), or a word rare among what Pulse remembers, so a word many
        items share ("lunch", "review") relates nothing by itself, but Dan
        does however often he comes up. The rarest words shared first (as
        a search engine weighs them), then the most recently mentioned."""
        keys, names = frozenset(keys), frozenset(names)
        found = []
        for item, words in self.items:
            shared = words & keys
            if item["id"] not in exclude and (
                shared & names or any(self.counts[word] < self.rare for word in shared)
            ):
                weight = sum(math.log(len(self.items) / self.counts[word]) for word in shared)
                found.append((weight, item))
        found.sort(key=lambda pair: (-pair[0], -pair[1]["mentioned_at"], -pair[1]["id"]))
        return [item for _, item in found[:limit]]


def memories(pulse_store: Any, now: float) -> Memories:
    """What a brief or a moment may bring along: the open items, facts and
    interests among them, but those the report leaves out for now: rated
    "no", put away lately (pulse_report.remembered_items), or past their
    date."""
    rated = report.rated_not_useful(pulse_store)
    put_away = pulse_store.resting_items(now, report.DISMISS_REST_S)
    return _runtime.Memories(
        [
            item
            for item in pulse_store.open_items(
                limit=memory.MAX_OPEN, stale_before=now - memory.EXPIRE_S
            )
            if item["mentioned_at"]
            > max(rated.get(item["id"], -1.0), put_away.get(item["id"], -1.0))
        ]
    )


def today_events(home: Path, zone: tzinfo, now: float) -> list[dict]:
    """The timed events on the phone's calendar from now to the end of the
    day, soonest first: not all-day, cancelled or declined ones. None when
    Conduit shares no calendar or it can't be read."""
    try:
        from ...phone_store import store_for  # ty: ignore[import-not-found]

        phone = store_for(home)[0]
        if not phone.exists():
            return []
        end = datetime.combine(
            datetime.fromtimestamp(now, zone).date(), clock.max, tzinfo=zone
        ).timestamp()
        with phone.reader("events") as opened:
            if opened is None:
                return []
            db, device = opened
            found, _ = phone.events(db, device["id"], int(now), int(end), limit=MAX_EVENTS)
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse couldn't read today's events", exc_info=True)
        return []
    return [
        event
        for event in found
        if not event.get("all_day")
        and event.get("status") != "canceled"
        and event.get("my_status") != "declined"
    ]


RELATED_TITLE = (
    "## Related to today's events (what Pulse remembers that shares a name or a rare word with one)"
)


def today_related(
    pulse_store: Any, home: Path, zone: tzinfo, now: float, *, leave_out: Collection[int] = ()
) -> str:
    """The brief's "Related to today's events": for each timed event left
    today, soonest first, what Pulse remembers that relates to it
    (``Memories.related``), each item once and none of ``leave_out``, at
    most MAX_RELATED in all; "" when nothing does."""
    events = _runtime.today_events(home, zone, now)
    if not events:
        return ""
    found, lines, taken = memories(pulse_store, now), [], set(leave_out)
    for event in events:
        when = _event_when(event, zone)
        for item in found.related(
            *event_keys(event), exclude=taken, limit=MAX_RELATED - len(lines)
        ):
            taken.add(item["id"])
            said = datetime.fromtimestamp(float(item["valid_from"]), zone)
            lines.append(
                f"- {when + ' ' if when else ''}{_clip(event.get('title'), 80) or 'Untitled'}: "
                f"#{item['id']} [{item['kind']}] {_clip(item['text'], 200)} "
                f'({memory.said_where(item)} {said.day} {said:%b}: "{_clip(item["evidence"], 120)}")'
            )
        if len(lines) >= MAX_RELATED:
            break
    return RELATED_TITLE + "\n" + "\n".join(lines) if lines else ""


def _event_when(event: dict, zone: tzinfo) -> str:
    """An event's start in ``zone`` ("13:00"), with where it was set when its
    own clock differs ("13:00, event set in Asia/Tokyo", notifier#1159), or
    "" when it can't be read."""
    moved = pulse_dates.in_zone(event.get("start"), zone)
    if moved is not None:
        made_in = pulse_dates.elsewhere(event.get("start"), moved, event.get("time_zone"))
        return moved.strftime("%H:%M") + (f" (event set in {made_in})" if made_in else "")
    text = str(event.get("start") or "").strip()
    try:
        return datetime.fromisoformat(text).strftime(
            "%H:%M"
        )  # a floating time: the same clock everywhere
    except ValueError:
        return ""


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
