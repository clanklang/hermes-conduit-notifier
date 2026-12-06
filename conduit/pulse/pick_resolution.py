"""Resolve updates and close matching open Pulse cards."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from . import pulse_picks as _runtime
from .pick_facts import from_calendar, off_calendar

# A "new" incident about a subject with a card open from this recently is
# that card's, not another (it's updated instead).
HOLD_S = 86400.0


HOLD = "hold"


DROP = "drop"


# Why a "new" pick updates the open card about its subject (resolve).
OPEN_SUBJECT = "open_subject"


CARD_KINDS = ("followup", "noticed")


# A remembered item's subject (pulse_candidates.subject_of).
ITEM_SUBJECT = "item:"


# A pick decide let past the hold because it is due today (pulse_candidates).
DUE_AGAIN = "due_again"


# A yearly date's or a deadline's subject (pulse_dates keys): it comes up at
# each of its lead times on purpose, each once by its ref, so a card open
# from the last lead time doesn't hold the next one back.
DATE_SUBJECTS = ("person:", "fact:", "deadline:")


def same_subject(card_subject: str, subject: str) -> bool:
    """Whether a pick about ``subject`` may change a card about
    ``card_subject`` it names by id: either has none, they're the same, or
    one is a look ahead's date (person:, fact:, deadline:) and the other a
    remembered item (item:), which a report keys the same day by: the id
    named wins there. Otherwise two subjects are two things."""
    if not card_subject or not subject or card_subject == subject:
        return True
    pair = {card_subject.startswith(DATE_SUBJECTS), subject.startswith(DATE_SUBJECTS)}
    return pair == {True, False} and ITEM_SUBJECT in (
        card_subject[: len(ITEM_SUBJECT)],
        subject[: len(ITEM_SUBJECT)],
    )


def resolve(
    pulse_store: Any,
    pick: Mapping[str, Any],
    subject: str,
    now: float,
    closing: Collection[int] = (),
) -> tuple[str, int | None, str]:
    """What a pick does, checked against the store: (NEW, None, why),
    (UPDATE, card, ""), (CLOSE, card, "") or (DROP, card or None, why). An
    update to a card that's gone, closed or about something else is read as
    a new incident (below: held, folded into its subject's open card, or a
    new card); a close of one is nothing; a new incident about a ``subject`` that
    has a card open from the last HOLD_S is held for that card (DROP, HOLD):
    only an update by the card's id changes it. One about a subject whose
    open card is older updates that card (UPDATE, card, OPEN_SUBJECT), so a
    subject has one open card whatever its kind. ``closing``: cards a pick
    in the same batch closes (``closed_in``), which hold nothing back (a job
    that recovered and failed again since the last report) and take no
    update."""
    kind, target = _runtime.incident(pick.get("incident"))
    if target is not None:
        card = pulse_store.card(target)
        live = card is not None and card["kind"] in CARD_KINDS and pulse_store.card_open(target)
        mine = live and same_subject(str(card.get("subject") or ""), subject)
        if kind == _runtime.CLOSE:
            return (
                (_runtime.CLOSE, target, "")
                if mine
                else (DROP, None, "close_subject" if live else "close_unknown")
            )
        if mine and target not in closing:
            return _runtime.UPDATE, target, ""
        kind = _runtime.NEW
        why = (
            "update_unknown"
            if card is None or card["kind"] not in CARD_KINDS
            else "update_closed"
            if target in closing or not pulse_store.card_open(target)
            else "update_subject"
        )
    else:
        why = ""
    # One due today (pulse_candidates.due_again, marked by decide with the
    # last word of the card it was held for) comes once more past the cards
    # from before then, so a deadline can't slip by behind them; one carded
    # since (its repeat already said) still holds it.
    said_by = pick.get(DUE_AGAIN)
    said_by = (
        float(said_by)
        if isinstance(said_by, (int, float)) and not isinstance(said_by, bool)
        else None
    )
    if subject and not subject.startswith(DATE_SUBJECTS):

        def last(card):
            return max(float(card["created_at"]), float(card.get("updated_at") or 0))

        open_cards = [
            card
            for card in pulse_store.open_cards_with([subject], 0.0)
            if int(card["id"]) not in closing
        ]
        open_now = [
            card
            for card in open_cards
            if last(card) >= now - HOLD_S and (said_by is None or last(card) > said_by)
        ]
        if open_now:
            # Its card says it still: no second card (Pulse's open-card rule).
            return DROP, int(open_now[0]["id"]), HOLD
        if open_cards:
            # An open card about it from before then, whatever kind the pick
            # gives it now (Eric, 2026-11-22: one phone reminder as a
            # Reminder card on Thursday and a Commitment card on Saturday):
            # that card is updated, its words brought up to date, never a
            # second card beside it. Not a deliberate update: the open-card
            # rules still keep out one with nothing new (decide).
            return _runtime.UPDATE, int(open_cards[0]["id"]), OPEN_SUBJECT
    return _runtime.NEW, None, why


def closed_in(
    pulse_store: Any, entries: Iterable[tuple[Mapping[str, Any] | None, str]], now: float
) -> list[int]:
    """The open cards a batch's picks close (each entry a pick, or None, and
    its subject), found before any pick is resolved, so a new incident about
    the same subject isn't held by a card the batch closes, wherever in it
    the close comes."""
    out: list[int] = []
    for pick, subject in entries:
        if pick is None or _runtime.incident(pick.get("incident"))[0] != _runtime.CLOSE:
            continue
        action, target, _ = resolve(pulse_store, pick, subject, now)
        if action == _runtime.CLOSE and target is not None and target not in out:
            out.append(target)
    return out


def updated_card(
    card: Mapping[str, Any], pick: Mapping[str, Any], subject: str = ""
) -> dict[str, Any]:
    """The columns an update rewrites on ``card``: its words and its look,
    the facts built up on the card's when the shape stays, and ``subject``
    when the card had none (one from before picks), so a later pick about it
    is held for it."""
    old = _runtime.loads(card.get("look")) or {}
    merged = dict(pick)
    if old.get("shape") == pick.get("shape") and isinstance(old.get("facts"), dict):
        merged["facts"] = _runtime.merged_facts(
            str(pick.get("shape")), old["facts"], pick.get("facts") or {}
        )
    if not merged.get("actions") and isinstance(old.get("actions"), list):
        merged["actions"] = old["actions"]
    if from_calendar(subject or card.get("subject"), pick.get("subject")):
        merged["actions"] = off_calendar(merged.get("actions"))
    merged["incident"] = {"card": _runtime.card_id_text(int(card["id"]))}
    columns = {"news": _runtime.news(merged), "look": _runtime.dumps(merged)}
    if subject and not card.get("subject"):
        columns["subject"] = subject
    return columns
