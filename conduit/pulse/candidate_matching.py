"""Match candidates to previous chat, cards and recurring reminders."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, tzinfo
from typing import Any, cast

from . import pulse_candidates as _runtime
from . import pulse_dates as dates
from . import pulse_store as store
from .candidate_reply import (
    AWAY_KEPT,
    DUE_AGAIN_S,
    EVENT,
    REMINDER,
    REMINDER_AGAIN_S,
    REMINDERS_AWAY,
    _due,
    _phone_due,
    event_ref,
    reminder_ref,
)
from .candidate_text import _COMMON as _COMMON
from .candidate_text import _DATE_WORDS as _DATE_WORDS
from .candidate_text import _ISO_DAY as _ISO_DAY
from .candidate_text import _MONTHS as _MONTHS
from .candidate_text import _NOT_A_DAY as _NOT_A_DAY
from .candidate_text import _SHORT_DAYS as _SHORT_DAYS
from .candidate_text import _STARTERS as _STARTERS
from .candidate_text import _VERBS as _VERBS
from .candidate_text import _marks as _marks
from .candidate_text import _month_set as _month_set
from .candidate_text import same_subject as same_subject


def _due_today(pulse_store: store.PulseStore, row: dict, card_id: int, now: float) -> float | None:
    """When its open card ``card_id`` last said something, if ``row``, held
    for that card, is due soon enough to come once more (due_again); else
    None."""
    card = pulse_store.card(card_id)
    if card is None:
        return None
    last = max(float(card["created_at"]), float(card.get("updated_at") or 0))
    return last if due_again(row, last, now, due=_due_point(pulse_store, row)) else None


def still_open(
    pulse_store: store.PulseStore, rows: Sequence[dict], now: float, closing: Collection[int] = ()
) -> list[dict]:
    """The rows about something whose card is still open (a remembered item
    by its id, a phone reminder or calendar entry by its ref): on the Pulse
    screen, held for the brief or a place, or resting with Not now, not
    done, put away or rated not useful. That card says it still, so nothing
    makes another (Eric, 2026-10-29: "if it's still open, why are we
    repeating it?"). Only on the day it's due may one come again, once
    (due_again), so a deadline can't slip by behind an earlier card. A card
    with no item or ref (the model found it in a chat) counts by its words:
    an open card of the same kind from the last 30 days that names the same
    person or thing on the same day (same_subject). ``closing``: cards a
    pick in the same report closes (pulse_picks.closed_in), which say
    nothing still."""

    def about(row):
        return (
            row["item_id"]
            if row["origin"] == _runtime.MEMORY and row.get("item_id") is not None
            else None,
            str(row.get("ref") or "")
            if str(row.get("ref") or "").startswith((REMINDER, EVENT))
            else "",
        )

    keys = [about(row) for row in rows]

    def keyed(card):
        return card["item_id"] is not None or str(card.get("ref") or "").startswith(
            (REMINDER, EVENT)
        )

    cards = pulse_store.open_cards_about(
        [item for item, _ in keys if item is not None],
        [ref for _, ref in keys if ref],
        (store.NOTICED, "followup"),
    )
    cards = [card for card in cards if int(card["id"]) not in closing]
    # A card with no item or ref (the model found it, or it came before refs)
    # is matched by what it says (Eric, 2026-10-31: Kwan's birthday again,
    # Tuesday's card still open, both from the model with nothing to key on).
    topics = [str(row.get("kind") or "") for row in rows]
    # A deadline line a report didn't show the item for was carded "other".
    topics += ["other"] if dates.DEADLINE in topics else []
    worded = [
        card
        for card in pulse_store.open_cards_on(topics, now - SAID_WINDOW_S)
        if int(card["id"]) not in closing
    ]
    # A card the user marked done or put away, word for word again: they
    # dealt with it (Eric, 2026-11-08: the audit cron card, Done on Friday,
    # back on Saturday). Not on its due day either.
    closed = pulse_store.closed_cards_on(topics, now - SAID_WINDOW_S)
    by_item: dict[int, list[dict]] = {}
    by_ref: dict[str, list[dict]] = {}
    for card in cards:
        if card["item_id"] is not None:
            by_item.setdefault(card["item_id"], []).append(card)
        if card["ref"]:
            by_ref.setdefault(card["ref"], []).append(card)
    out = []
    for row, (item, ref) in zip(rows, keys, strict=False):
        found = (by_item.get(item, []) if item is not None else []) + (
            by_ref.get(ref, []) if ref else []
        )
        # The look ahead's own dates and deadlines (their own refs) keep their lead times.
        own = str(row.get("ref") or "")
        if not found and row.get("text") and (not own or own.startswith((REMINDER, EVENT))):
            # A remembered item or reminder of its own isn't another's: it
            # only counts a card that has nothing to key on.
            text = str(row["text"])

            def mine(card, row=row, item=item, ref=ref):
                return card["topic"] == row.get("kind") and not (
                    keyed(card) and (item is not None or ref)
                )

            found = [
                card
                for card in worded
                if mine(card) and (said_alike(card, text) or same_subject(card["news"], text))
            ]

            # The same words carded "other" (a deadline a report didn't show).
            def was(card, row=row, item=item, ref=ref, mine=mine):
                return mine(card) or (
                    row.get("kind") == dates.DEADLINE
                    and card["topic"] == "other"
                    and not (keyed(card) and (item is not None or ref))
                )

            found = found or [card for card in worded if was(card) and said_alike(card, text)]
            if not found and any(was(card) and said_alike(card, text) for card in closed):
                out.append(row)
                continue
        if not found:
            continue
        if due_again(
            row, max(card["created_at"] for card in found), now, due=_due_point(pulse_store, row)
        ):
            continue  # its day: once more
        out.append(row)
    return out


def said_alike(card: dict, text: str) -> bool:
    """Whether ``text`` is what ``card`` says, word for word (spacing and
    case aside): its news, or the longer title it was clipped from."""
    said = store.same_text(text)
    return bool(said) and said in (
        store.same_text(str(card.get("news") or "")),
        store.same_text(str(card.get("title") or "")),
    )


def said_before(
    pulse_store: store.PulseStore, topic: str | list[str], text: str, now: float
) -> bool:
    """Whether a "noticed" card on ``topic`` (or any of a list of topics) from
    the last SAID_WINDOW_S says ``text`` word for word and is still open or
    was closed by the user (one with nothing to key on): a report written
    without a candidate list (its list failed) gets no card for it again."""
    topics = [topic] if isinstance(topic, str) else list(topic)
    since = now - SAID_WINDOW_S
    # A closed card with a remembered item, reminder or calendar entry behind
    # it keeps that thing's own rules (a reminder's week, an event's day), as
    # in still_open.
    closed = [
        card
        for card in pulse_store.closed_cards_on(topics, since)
        if card["item_id"] is None and not str(card.get("ref") or "").startswith((REMINDER, EVENT))
    ]
    return any(
        said_alike(card, text) for card in [*pulse_store.open_cards_on(topics, since), *closed]
    )


# How far back an open card is matched by its words (still_open).
SAID_WINDOW_S = 30 * 86400.0


def on_cards(
    pulse_store: store.PulseStore,
    now: float,
    zone: tzinfo | None,
    *,
    items: Sequence[dict] = (),
    reminders: Sequence[dict] = (),
    events: Sequence[dict] = (),
) -> set:
    """What the morning brief leaves out, since a card says it (Eric,
    2026-10-30: the RAPIDS appointment left open the day before came back in
    the brief): of the remembered ``items`` and the phone's ``reminders`` and
    calendar ``events``, those whose card is still open (still_open: on the
    day it's due one more may come, once, as in a report) and the reminders
    and entries put away for good. Item ids, and REMINDER and EVENT refs,
    else the card's words (same_subject)."""
    rows = (
        [
            {
                "origin": _runtime.MEMORY,
                "item_id": item["id"],
                "due_at": item.get("due_at"),
                "kind": item.get("kind"),
                "text": _said_as(item.get("text"), item.get("due_at"), zone),
            }
            for item in items
        ]
        + [
            {
                "origin": _runtime.MODEL,
                "item_id": None,
                "ref": reminder_ref(reminder),
                "kind": "reminder",
                "due_at": _phone_due(reminder.get("due"), zone),
            }
            for reminder in reminders
            if reminder.get("id")
        ]
        + [
            {
                "origin": _runtime.MODEL,
                "item_id": None,
                "ref": event_ref(event),
                "kind": "date",
                "due_at": _due(dates.event_day(event, zone), zone),
            }
            for event in events
            if event.get("id")
        ]
    )
    for row, entry in zip(
        rows[len(items) :],
        [*[r for r in reminders if r.get("id")], *[e for e in events if e.get("id")]],
        strict=False,
    ):
        row["text"] = _said_as(entry.get("title"), cast(float | None, row["due_at"]), zone)
    said = {
        row["item_id"] if row["origin"] == _runtime.MEMORY else row["ref"]
        for row in still_open(pulse_store, rows, now)
    }
    return said | reminders_raised(pulse_store, [str(row.get("ref") or "") for row in rows], now)[1]


def _said_as(text: Any, due_at: float | None, zone: tzinfo | None) -> str:
    """``text`` with the day it's due, as a card would say it ("Friday 6
    November"), so an open card with nothing to key on can be matched by
    its words (same_subject)."""
    text = str(text or "").strip()
    if not text or due_at is None:
        return text
    day = datetime.fromtimestamp(due_at, zone or UTC)
    return f"{text} {day:%A} {day.day} {day:%B}"


def _due_point(pulse_store: store.PulseStore, row: dict) -> float | None:
    """When ``row`` is due, for due_again: a remembered item due on a day
    alone is kept at that day's start (pulse_memory), so its point is the
    day's end, as a found one's day is (_due)."""
    due = row.get("due_at")
    if due is None or row["origin"] != _runtime.MEMORY or row.get("item_id") is None:
        return due
    item = pulse_store.item(row["item_id"])
    return due if item is None or "T" in str(item.get("due") or "") else due + 86400 - 60


def due_again(row: dict, last: float, now: float, *, due: float | None = None) -> bool:
    """Whether ``row`` may come up again though something about it came up
    lately (its last card at ``last``): in the DUE_AGAIN_S before it's due
    (a date's is that day, due at its end), once, so not if a card already
    came in them."""
    due = row.get("due_at") if due is None else due
    return due is not None and due - DUE_AGAIN_S <= now <= due and last < due - DUE_AGAIN_S


def once_each(rows: Sequence[dict]) -> None:
    """One candidate per phone reminder or calendar entry in a run, and one
    per wording of a kind: two the model found about the same one (a
    birthday, a gift for it), or the same line twice for the same time,
    leave the one it
    picked, then the one it valued most, the rest skipped as raised."""
    best: dict[Any, dict] = {}
    for row in rows:
        ref = str(row.get("ref") or "")
        key: Any = ref if ref.startswith((REMINDER, EVENT)) else None
        if key is None and row.get("text") and store.same_text(str(row["text"])):
            key = (
                "said",
                str(row.get("kind") or ""),
                store.same_text(str(row["text"])),
                row.get("due_at"),
            )
        if row.get("skip") or key is None:
            continue
        ref = key
        kept = best.get(ref)

        def rank(candidate):
            return (candidate.get("bring_up") is True, candidate.get("value") or 0)

        if kept is None or rank(row) > rank(kept):
            if kept is not None:
                kept["skip"] = "raised"
            best[ref] = row
        else:
            row["skip"] = "raised"


def reminders_raised(
    pulse_store: store.PulseStore, refs: Sequence[str], now: float
) -> tuple[dict[str, float], set[str]]:
    """Which of the phone reminders and calendar entries ``refs`` (REMINDER,
    EVENT) already had a card: within REMINDER_AGAIN_S (when the last one
    came, by ref), and those that stay away, ever once a card was put away
    for good or rated not useful ("wrong time" only puts it off). Those are kept in
    REMINDERS_AWAY on every decide, so they stay away once the journal or
    the cards drop them; one whose card is still there but no longer put
    away (rated again) is let go."""
    away = pulse_store.away_refs(REMINDER) | pulse_store.away_refs(EVENT)
    kept: list[str] = []
    for _ in range(5):  # another process may write it meanwhile
        stored = pulse_store.get(REMINDERS_AWAY)
        kept = [ref for ref in stored if isinstance(ref, str)] if isinstance(stored, list) else []
        rated_again = {card["ref"] for card in pulse_store.ref_cards(kept)} - away
        merged = ([ref for ref in kept if ref not in rated_again] + sorted(away - set(kept)))[
            -AWAY_KEPT:
        ]
        if merged == kept or pulse_store.swap(REMINDERS_AWAY, stored, merged):
            kept = merged
            break
    phone_refs = {ref for ref in refs if ref.startswith((REMINDER, EVENT))}
    if not phone_refs:
        return {}, set()
    recent: dict[str, float] = {}
    for card in pulse_store.ref_cards(sorted(phone_refs)):
        if card["created_at"] >= now - REMINDER_AGAIN_S:
            recent[card["ref"]] = max(recent.get(card["ref"], 0.0), card["created_at"])
    return recent, phone_refs & (set(kept) | away)
