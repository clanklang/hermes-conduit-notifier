"""Pulse knows where you are (designs/pulse-where-you-are.md).

With Where you are on (Settings > Pulse, `pulse where on`, PUT /pulse's
"where") and background sharing on in Conduit's Location settings, Pulse
reads the location Conduit shares with this profile (location_store):

- Its look-ups (pulse_tools) may read conduit_location (now, places,
  history, distance_to) and ask Maps from "me" or a saved place. The tool
  logs each read in Location's read log, under the Pulse chat, as it logs
  every read.
- An arrival at or departure from a saved place (never a private one) that
  the location store passes on as it takes the phone's batch is a moment.
  Pulse keeps it a day, and on its next tick makes due what waits for it: a
  commitment or promise memory kept for that place ("next time I'm at
  Costco", "when I leave work"). Its follow-up is checked then, with the
  moment, and its reminder goes at once (pulse_followup), unless it's
  night, a quiet day, a part of the day the user said is the wrong time for
  follow-ups, or the user is in an event or a Focus that holds calls: then
  it waits for the next time.

What Pulse remembers is looked up by what's happening (``Memories``): an
item that shares a name (a person, a place) or a rare word with one of
today's timed events comes with the morning brief ("lunch with Dan at 1: he
started the new job on Monday"), and one that shares one with a place joins
the check of a reminder made due there. A moment with nothing waiting for it
says nothing yet: what it would have brought up is kept with it, for `pulse
where`, to judge before it speaks.

The daily look ahead (pulse_ahead) may hold a pick for a place ("Leaving
work: the anniversary is in three weeks, and she loved Kyoto"): its card
waits off the Pulse screen (level MOMENT) until the first moment there in
its window where Pulse may speak up. That moment starts a Pulse turn of its
own (pulse._maybe_moment), one pick a moment, which may look things up and
pushes; the card then comes on the screen with the turn's words. At its
window's end, with Where you are off, or once the user makes its kind
quieter than a push, it comes on the screen without one.

A pick may also wait for a kind of shop the user passes near or walks into (pulse_spots):
the phone watches the nearest few, and walking into one is a moment at that
shop (kind SPOT), which brings it up the same way.

A place's words match a saved place by its name ("Costco" matches "Costco
Wholesale") or its kind ("home", "work" or "the office", "the gym",
"school"). Words that match no saved place are kept, and match one saved
later.

Off, Pulse reads nothing of where the user is and keeps no moments; the
place words memory kept on an item stay, like the rest of its memory, and
held picks come on the screen.
"""

from __future__ import annotations

import logging
from datetime import tzinfo
from pathlib import Path
from typing import Any

from . import pulse_followup as followup
from . import pulse_hours as hours
from . import pulse_learning as learning
from . import pulse_quiet as quiet
from . import pulse_report as report  # noqa: F401
from . import pulse_store as store
from .place_cards import _ATTEMPT_CARD as _ATTEMPT_CARD
from .place_cards import _PICK_NOTE as _PICK_NOTE
from .place_cards import DID as DID
from .place_cards import ENDED as ENDED
from .place_cards import FIRED as FIRED
from .place_cards import MAX_HELD as MAX_HELD
from .place_cards import MOMENT as MOMENT
from .place_cards import OFF as OFF
from .place_cards import PICK_LOOK_NOTE as PICK_LOOK_NOTE
from .place_cards import PICK_NOTE as PICK_NOTE
from .place_cards import PICK_TEXT as PICK_TEXT
from .place_cards import QUIETER as QUIETER
from .place_cards import REACH as REACH
from .place_cards import SPOT as SPOT
from .place_cards import WORDS_RETRY_S as WORDS_RETRY_S
from .place_cards import _came as _came
from .place_cards import _held_why as _held_why
from .place_cards import _pick_state as _pick_state
from .place_cards import _reach as _reach
from .place_cards import _reason as _reason
from .place_cards import _turn_words as _turn_words
from .place_cards import _until as _until
from .place_cards import attempt_card as attempt_card
from .place_cards import attempt_item_id as attempt_item_id
from .place_cards import bring_up as bring_up
from .place_cards import describe as describe
from .place_cards import held as held
from .place_cards import held_line as held_line
from .place_cards import held_place as held_place
from .place_cards import ids_in as ids_in
from .place_cards import next_pick as next_pick
from .place_cards import pick_text as pick_text
from .place_cards import picks_for as picks_for
from .place_cards import release_picks as release_picks
from .place_cards import sending as sending
from .place_cards import settle_picks as settle_picks
from .place_cards import spot_verbs as spot_verbs
from .place_context import _COMMON as _COMMON
from .place_context import _KEY as _KEY
from .place_context import _KIND_KEYS as _KIND_KEYS
from .place_context import _LETTERS as _LETTERS
from .place_context import _QUOTES as _QUOTES
from .place_context import _SKIP as _SKIP
from .place_context import _WORD as _WORD
from .place_context import KIND_KEYS as KIND_KEYS
from .place_context import KIND_WORDS as KIND_WORDS
from .place_context import MAX_EVENTS as MAX_EVENTS
from .place_context import MAX_RELATED as MAX_RELATED
from .place_context import RARE_MIN as RARE_MIN
from .place_context import RARE_SHARE as RARE_SHARE
from .place_context import RELATED_TITLE as RELATED_TITLE
from .place_context import Memories as Memories
from .place_context import _clip as _clip
from .place_context import _event_when as _event_when
from .place_context import _phrase as _phrase
from .place_context import _tokens as _tokens
from .place_context import event_keys as event_keys
from .place_context import key_words as key_words
from .place_context import matcher as matcher
from .place_context import matches as matches
from .place_context import memories as memories
from .place_context import place_for as place_for
from .place_context import place_keys as place_keys
from .place_context import saved as saved
from .place_context import title_names as title_names
from .place_context import today_events as today_events
from .place_context import today_related as today_related
from .place_context import waiting as waiting

logger = logging.getLogger(__name__)

# A moment handled later than this after it happened is too late to act on
# (the location store passes on only those under 15 minutes old).
FRESH_S = 20 * 60.0
# Why a moment made nothing due (pulse where).
SKIPPED_WORDS = {
    "off": "Where you are was off",
    "late": "it reached Pulse too late",
    "followups_off": "follow-ups or Pulse memory were off",
    "brief": "follow-ups go only in your brief",
    "quiet": "it was a quiet day",
    "night": "it was night",
    "on_its_way": "what waited for it was already on its way",
    hours.EVENT: "your calendar was busy",
    hours.FOCUS: "a Focus held calls",
}


def on(pulse_store: Any) -> bool:
    """Whether Where you are is on: off unless the user turned it on."""
    return pulse_store.get(store.WHERE_SETTING) is True


def view(home: Path | None = None) -> dict[str, Any] | None:
    """What the location store this profile reads holds now (its own, or
    the one another profile shares with it), or None when nothing is
    shared or it can't be read."""
    try:
        from hermes_constants import get_hermes_home

        from ... import location_profiles  # ty: ignore[import-not-found]
        from ...location_store import LocationStore  # ty: ignore[import-not-found]

        location, owner = location_profiles.store_for(
            home if home is not None else get_hermes_home(), LocationStore
        )
        # Never another profile's write lock, as the tool reads it.
        return location.snapshot(upgrade=owner is None) if location.exists() else None
    except Exception:
        logger.debug("conduit_push: Pulse couldn't read the location store", exc_info=True)
        return None


def homes(home: Path) -> list[Path]:
    """Whose Pulse hears the arrivals and departures this home's location
    store takes: its own, and that of each other profile on this host that
    reads it ("Share with this host's other profiles",
    location_profiles.store_for), as their look-ups do."""
    from ... import location_profiles  # ty: ignore[import-not-found]
    from ...location_store import LocationStore  # ty: ignore[import-not-found]

    own = LocationStore(home).path.resolve()
    found = [Path(home)]
    for _, path in location_profiles.profile_homes(Path(home)):
        try:
            location, owner = location_profiles.store_for(path, LocationStore)
            if owner is not None and location.path.resolve() == own:
                found.append(path)
        except Exception:
            logger.debug(
                "conduit_push: Pulse couldn't tell whether a profile reads this location",
                exc_info=True,
            )
    return found


def background(found: dict[str, Any] | None, now: float) -> bool:
    """Whether ``found`` (``view``) has background sharing on and not paused."""
    from ...location_store import sharing_paused  # ty: ignore[import-not-found]

    if not found:
        return False
    sharing = found.get("sharing") or {}
    return bool(sharing.get("background")) and not sharing_paused(sharing, now)


def reads(pulse_store: Any, now: float, home: Path | None = None) -> bool:
    """Whether Pulse's look-ups may read where the user is: Where you are on
    and the phone sharing in the background."""
    return on(pulse_store) and background(view(home), now)


# Words to saved places -------------------------------------------------------------


# What Pulse remembers about what's happening -----------------------------------------


# Moments ---------------------------------------------------------------------------


def arrived(pulse_store: Any, moments: Any, now: float) -> bool:
    """The location store took arrivals or departures (``moments``, its
    ingest's): kept for Pulse's next tick while Pulse and Where you are are
    on. True when any was new, so the caller wakes Pulse."""
    if not pulse_store.get("enabled") or not on(pulse_store):
        return False
    usable = [
        moment
        for moment in moments
        if isinstance(moment, dict) and moment.get("on") in ("arrive", "leave")
    ]
    if not usable:
        return False
    # Kept a day, even while the tick that also prunes them isn't running.
    pulse_store.prune_moments(now - store.MOMENTS_KEEP_S)
    return bool(pulse_store.add_moments(usable, now))


def take_moments(pulse_store: Any, home: Path, zone: tzinfo, now: float) -> list[int]:
    """Handles the moments not handled yet, oldest first: each makes due
    the items waiting for its place, unless it came too late or Pulse may
    not speak up now. The ids of the items it made due; when there are any,
    memory's next run checks them first (``memory_requested``)."""
    pulse_store.prune_moments(now - store.MOMENTS_KEEP_S)
    due: list[int] = []
    found: Memories | None = None
    for moment in pulse_store.new_moments():
        if found is None and pulse_store.get("memory"):
            found = memories(pulse_store, now)  # read once for this tick's moments
        outcome = handle(pulse_store, home, zone, moment, now, found)
        if pulse_store.moment_handled(moment["id"], outcome, now):
            due.extend(outcome.get("due", []))
    if due:
        pulse_store.set("memory_requested", True)
    return due


def handle(
    pulse_store: Any,
    home: Path,
    zone: tzinfo,
    moment: dict,
    now: float,
    found: Memories | None = None,
) -> dict[str, Any]:
    """What a moment does: {"due": [item ids]}, or {"skipped": why, "items":
    [the ids it would have made due]} (SKIPPED_WORDS); with "related", what
    Pulse remembers about the place (``found``, ``Memories.related``),
    which joins the checks of the items it made due. With none made due,
    nothing says it yet: it's kept for `pulse where`, to judge first. And
    a pick the look ahead held for it (``bring_up``): {"pick": its card},
    or {"picks": [cards waiting], "picks_skipped": [why each waits]}."""
    if not on(pulse_store):
        return {"skipped": "off"}
    if now - float(moment["at"]) > FRESH_S:
        return {"skipped": "late"}
    return {
        **_make_due(pulse_store, home, zone, moment, now, found),
        **bring_up(pulse_store, home, zone, moment, now),
    }


def _make_due(
    pulse_store: Any, home: Path, zone: tzinfo, moment: dict, now: float, found: Memories | None
) -> dict[str, Any]:
    """What a moment makes due of what waits for its place (``handle``)."""
    by_name = matcher({"name": moment["place"], "kind": moment["kind"]})
    match = by_name
    if moment["kind"] == SPOT:
        from . import pulse_spots as spots

        # A shop also stands for the words it was searched for ("pharmacy"
        # found a Walgreens), as an item said for them was watched.
        searched = str(moment.get("place_id") or "").partition(":")[2]

        def match(words: Any) -> bool:
            return by_name(words) or (bool(searched) and _phrase(spots.query(words)) == searched)

    # What was said for a place needs the user at it: a shop only nearby isn't.
    near = moment["kind"] == SPOT and _reach(moment.get("reach")) < REACH.index("errand")
    items = (
        []
        if near
        else [item for item in waiting(pulse_store, moment["event"]) if match(item["place_words"])]
    )
    ids = [item["id"] for item in items]
    # What waits for a place, here or elsewhere, has its own moment.
    related = (
        [
            item["id"]
            for item in found.related(
                *place_keys(moment["place"], moment["kind"]),
                exclude={item["id"] for item in waiting(pulse_store)},
            )
        ]
        if found is not None
        else []
    )
    extra = {"related": related} if related else {}
    if not items:
        return {"due": [], **extra}
    level = learning.level(pulse_store, followup.FOLLOWUP)
    if not pulse_store.get("followups") or not pulse_store.get("memory") or level == "off":
        return {"skipped": "followups_off", "items": ids, **extra}
    if level == "brief":
        # The user keeps follow-ups for the brief, which comes after they've left.
        return {"skipped": "brief", "items": ids, **extra}
    why = not_now(pulse_store, home, zone, now)
    if why:
        return {"skipped": why, "items": ids, **extra}
    made = [
        item["id"]
        for item in items
        if followup.place_reached(pulse_store, item, moment, now, related=related)
    ]
    if not made:
        return {"skipped": "on_its_way", "items": ids, **extra}
    return {"due": made, **extra}


def not_now(
    pulse_store: Any, home: Path, zone: tzinfo, now: float, kind: str = followup.FOLLOWUP
) -> str:
    """Why a moment's reminders, or a pick of ``kind`` held for it, may not
    go now ("" when they may): a quiet day, the night, a part of the day
    "Wrong time" closed for the kind, or an event or a Focus that holds
    calls. Driving doesn't count: getting somewhere ends a drive, and
    leaving starts one."""
    if quiet.why(pulse_store, zone, now):
        return "quiet"
    if hours.is_night(pulse_store, zone, now):
        return "night"
    name = hours.part_of(pulse_store, zone, now)
    if name in learning.closed_parts(pulse_store, kind):
        return f"part:{name}"
    found = hours.busy(home, now)
    if found is not None and found[0] != hours.DRIVING:
        return found[0]
    return ""


# Picks held for a moment ------------------------------------------------------------
