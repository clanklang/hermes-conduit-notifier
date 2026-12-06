"""Apply Pulse routing, pacing and presentation to report candidates."""

from __future__ import annotations

import functools
import json
from collections.abc import Callable, Sequence
from datetime import tzinfo
from typing import Any

from . import pulse_candidates as _runtime
from . import pulse_hours as hours
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_prefs as prefs
from . import pulse_report as report
from . import pulse_store as store
from .candidate_reply import AFTER_EVENT, AFTER_ITEM, EVENT, REMINDER

MAX_ITEMS = 5


def time_cap(pulse_store: store.PulseStore, zone: tzinfo, now: float) -> Callable[[dict], str]:
    """The loudest each pick may come up now (pulse_hours.push_cap): no
    push at night (held for the morning brief) or in a part of the day
    "wrong time" closed for its kind (the Pulse screen), unless it's due
    before it could push."""
    from . import pulse_brief as brief

    brief_at = report.next_time(now, zone, pulse_store.get("brief_time") or brief.DEFAULT_TIME)
    closed = functools.lru_cache(maxsize=None)(
        lambda kind: frozenset(learning.closed_parts(pulse_store, kind))
    )

    def cap(row: dict) -> str:
        due = row.get("due_at")
        if due is not None and row["origin"] == _runtime.MEMORY and row["item_id"] is not None:
            item = pulse_store.item(row["item_id"])
            # A found one's day alone is due at its end already (_due).
            due = hours.due_end(
                pulse_store, zone, due, timed=item is None or "T" in str(item.get("due") or "")
            )
        return hours.push_cap(
            pulse_store, zone, now, brief_at=brief_at, closed=closed(row["kind"]), due_end=due
        )

    return cap


def floor(row: dict, now: float) -> bool:
    """Whether a candidate comes up whatever learning says: a yearly date
    at a lead time (``DATE``), a promise Hermes made that's overdue, or a
    commitment, or something the user asked to be reminded of, due within
    FLOOR_S of now. Not one the model gave a reason to leave out (a phone
    reminder that already had its card, ``decide``), nor a next step:
    Pulse's own idea, at most MAX_NEXT a report."""
    due = row.get("due_at")
    if due is None or row.get("skip") or row["kind"] == report.NEXT:
        return False
    if row["origin"] == _runtime.DATE:
        return True
    if row["kind"] == "promise":
        return due < now
    return (row["kind"] == "commitment" or row.get("asked") is True) and abs(
        due - now
    ) <= _runtime.FLOOR_S


# The least the model must value what it didn't pick for learning to bring
# it up anyway: anything over 1, its "not at all".
LEARNED_VALUE = 2


def wanted(row: dict) -> bool:
    """Whether learning may bring up a candidate the model didn't pick: the
    model valued it LEARNED_VALUE or more and wrote the user a line for it
    (its pick). Never a remembered item's own text, which is written about
    the user, not to them."""
    return (row.get("value") or 0) >= LEARNED_VALUE and pulse_picks.loads(
        row.get("pick")
    ) is not None


def route(
    rows: list[dict],
    *,
    limit: int = MAX_ITEMS,
    now: float | None = None,
    learned: prefs.Learned = prefs.EMPTY,
    nudge: str = learning.DEFAULT_NUDGE,
    ceiling: Callable[[str], str] | None = None,
    muted: Callable[[dict], bool] | None = None,
    pace: Callable[[str], float] | None = None,
    cap: Callable[[dict], str] | None = None,
) -> list[dict]:
    """Decides each candidate not decided yet, and a floor the model said
    nothing about (UNANSWERED), in place, and notes its band, place, score,
    factor, floor and level. One the model gave a reason to leave out is
    SKIPPED, one whose chat has a "not relevant" rule MUTED, one whose kind
    is off OFF. The rest score (pulse_prefs.score: learning, value, pick): a
    floor or one scoring pulse_prefs.SURFACE_AT comes up at its level
    (one the model didn't pick only when ``wanted``)
    (pulse_prefs.level, at most its kind's ``ceiling`` and the time's
    ``cap``), the loudest first, at most ``limit`` besides the floors and
    of a kind KIND_LIMITS bounds at most its limit (the rest OVER_LIMIT);
    one that doesn't is QUIETED if the model picked it, else NOT_PICKED.
    Returns ``rows``."""
    now = 0.0 if now is None else now
    up = []
    for n, row in enumerate(rows):
        row.setdefault("rank", None)
        row["band"] = prefs.band(row.get("due_at"), now, pace(row["kind"]) if pace else 1.0)
        row["place"] = prefs.place(
            row.get("profile") or "",
            row.get("chat_id") or "",
            row.get("area") or "",
            row.get("source") or "",
        )
        row.setdefault("score", None)
        row.setdefault("factor", "")
        row.setdefault("level", "")
        row["floor"] = floor(row, now)
        if row.get("decision") and not (row["decision"] == _runtime.UNANSWERED and row["floor"]):
            continue
        attrs = prefs.attributes(row["kind"], row["place"], row["band"])
        score = prefs.score(learned, attrs, value=row["value"], picked=row["bring_up"])
        row["score"] = round(score, 3)
        factor = learned.factor(attrs)
        row["factor"] = json.dumps(factor, sort_keys=True) if factor else ""
        top = ceiling(row["kind"]) if ceiling else "push"
        loud = learned.loudness(row["kind"])
        level = prefs.level(score, row["band"], loud=loud, nudge=nudge, floor=row["floor"])
        if row["skip"]:
            row["decision"] = _runtime.SKIPPED
        elif muted is not None and muted(row):
            row["decision"] = _runtime.MUTED
        elif top == "off":
            row["decision"] = _runtime.OFF
        elif not (row["bring_up"] or row["floor"] or wanted(row)):
            # Learning brings up what the model undervalued, never what it
            # called useless or wrote the user no line for (Eric, 2026-11-10:
            # fewer, better cards; on his host a run of thumbs up pushed five
            # remembered facts the model valued 1, in memory's own words,
            # 2026-11-11).
            row["decision"] = _runtime.NOT_PICKED
        elif level != "off":
            row["level"] = prefs.quieter(level, top)
            if cap is not None and row["level"] == "push":
                row["level"] = cap(row)
            up.append((n, row, score + prefs.URGENCY[row["band"]] + loud))
        else:
            row["decision"] = _runtime.QUIETED if row["bring_up"] else _runtime.NOT_PICKED
    up.sort(
        key=lambda pick: (
            -pick[2],
            pick[1]["due_at"] is None,
            pick[1]["due_at"] or 0.0,
            pick[1]["origin"] != _runtime.MEMORY,
            pick[0],
        )
    )
    rank = 0
    room = limit
    taken: dict[str, int] = {}
    for _, row, _ in up:
        kind_room = _runtime.KIND_LIMITS.get(row["kind"])
        if row["floor"] or (
            room > 0 and (kind_room is None or taken.get(row["kind"], 0) < kind_room)
        ):
            rank += 1
            row["decision"], row["rank"] = _runtime.SURFACED, rank
            room -= 0 if row["floor"] else 1
            taken[row["kind"]] = taken.get(row["kind"], 0) + 1
        else:
            row["decision"], row["level"] = _runtime.OVER_LIMIT, ""
    return rows


def picks(rows: Sequence[dict]) -> list[dict]:
    """The candidates in the report, in its order."""
    return sorted(
        (row for row in rows if row["decision"] == _runtime.SURFACED), key=lambda row: row["rank"]
    )


def report_text(tag: str, picked: Sequence[dict], since: str) -> str:
    """The report turn's message: the picks, as the report's lines."""
    if not picked:
        return _runtime.NOTHING_TEXT.format(tag=tag, since=since)
    items = "\n".join(
        f"{n}. [{pick['kind']}] {pick['text']}"
        + (f" #{pick['item_id']}" if pick["item_id"] is not None else "")
        for n, pick in enumerate(picked, 1)
    )
    return _runtime.TURN_TEXT.format(tag=tag, since=since, items=items)


def lines(picked: Sequence[dict]) -> list[tuple[str, str, int | None]]:
    """The picks as pulse_learning.add_noticed_cards takes a report's lines."""
    return [(pick["kind"], pick["text"], pick["item_id"]) for pick in picked]


def looks(picked: Sequence[dict]) -> list[str]:
    """Each pick's pick (pulse_picks, JSON; "" for none):
    pulse_learning.add_noticed_cards's ``looks``."""
    return [pick.get("pick") or "" for pick in picked]


def subjects(picked: Sequence[dict]) -> list[str]:
    """Each pick's subject: pulse_learning.add_noticed_cards's ``subjects``."""
    return [pick.get("subject") or "" for pick in picked]


def shown(picked: Sequence[dict]) -> dict[int, str]:
    """The remembered items among the picks, each with its kind, as
    pulse_learning.add_noticed_cards and pulse_report.ratings_after take
    what a report showed."""
    return {pick["item_id"]: pick["kind"] for pick in picked if pick["item_id"] is not None}


def whys(picked: Sequence[dict]) -> list[str]:
    """Each pick's reason (why now, where it came from), the card's Why?:
    pulse_learning.add_noticed_cards's ``whys``. "" for a pick without one
    (a run journaled before candidates had a reason)."""
    return [pick.get("why") or "" for pick in picked]


def levels(picked: Sequence[dict]) -> list[str]:
    """How loudly each pick came up (``route``): push, screen or brief;
    "" for one journaled before levels were: pulse_learning.add_noticed_cards's
    ``levels``."""
    return [pick.get("level") or "" for pick in picked]


def factors(picked: Sequence[dict]) -> list[str]:
    """The biggest part learning played in each pick (``route``'s factor,
    JSON; "" for none), the card's Why?: pulse_learning.add_noticed_cards's
    ``factors``."""
    return [pick.get("factor") or "" for pick in picked]


def card_attrs(picked: Sequence[dict]) -> list[tuple[str, str]]:
    """Each pick's place and band as it came up (``route``), which its
    card's signals carry once the journal lets the candidate go:
    pulse_learning.add_noticed_cards's ``attrs``."""
    return [(pick.get("place") or "", pick.get("band") or "") for pick in picked]


def found_in(picked: Sequence[dict]) -> list[tuple[str, str]]:
    """The chat each pick came from, as (profile, chat id), ("", "") when it
    came from none (the calendar, reminders, notes, jobs, tools or the
    inbox): pulse_learning.add_noticed_cards's ``found_in``."""
    return [(pick["profile"], pick["chat_id"]) for pick in picked]


def describe(row: dict) -> str:
    """One journaled candidate, for `pulse candidates`."""
    value = f" v{row['value']}" if row["value"] else ""
    ref = f" #{row['item_id']}" if row["item_id"] is not None else ""
    after = str(row.get("ref") or "")
    ref += (
        f" (after #{after[len(AFTER_ITEM) :]})"
        if after.startswith(AFTER_ITEM)
        else " (after an event that ended)"
        if after.startswith(AFTER_EVENT)
        else " (a phone reminder)"
        if after.startswith(REMINDER)
        else " (a calendar entry)"
        if after.startswith(EVENT)
        else ""
    )
    where = f" ({row['source']})" if row["origin"] == _runtime.MODEL and row["source"] else ""
    skip = f" ({row['skip']})" if row["skip"] else ""
    because = f" (why: {_runtime._clip(row['why'], 120)})" if row.get("why") else ""
    level = f" [{row['level']}]" if row.get("level") else ""
    floor_ = " [floor]" if row.get("floor") else ""
    score = f" score {row['score']:.2f}" if isinstance(row.get("score"), (int, float)) else ""
    learned = factor_text(row.get("factor") or "")
    learned = f" (learned: {learned})" if learned else ""
    card = f" → card #{row['card_id']}" if row["card_id"] else ""
    return (
        f"{_runtime.DECISION_NAMES.get(row['decision'], row['decision']):<10} [{row['kind']}]{value}{ref}{where}{level}"
        f"{floor_} {_runtime._clip(row['text'], 160)}{skip}{because}{score}{learned}{card}"
    )


def factor_text(factor: Any) -> str:
    """A journaled factor (``route``) in words: what the user did with
    things like this one; "" for none."""
    try:
        factor = json.loads(factor) if isinstance(factor, str) and factor else factor
    except ValueError:
        return ""
    if not isinstance(factor, dict):
        return ""
    return prefs.factor_words(factor)
