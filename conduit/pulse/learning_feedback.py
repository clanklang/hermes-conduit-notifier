"""Apply card actions, ratings and resets to Pulse learning."""

from __future__ import annotations

import re
from typing import Any

from . import pulse_hours as hours
from . import pulse_learning as _runtime
from . import pulse_prefs as prefs
from . import pulse_store as store
from .learning_cards import NOTICED

SET, TOO_OFTEN = "set", "too often"

# Who closed an item the user marked done on the Pulse screen; Undo only puts
# back an item this still holds closed.
DONE_BY = "user: done on the Pulse screen"


# Pulse marked it, having read the chat get it done after Do it (pulse_followup).
ACT_DONE_BY = "pulse: done in the chat after Do it"


# Pulse marked it, having read it get done while the card waited for the brief.
HELD_DONE_BY = "pulse: done before the morning brief"


RESTED_DONE_BY = "pulse: done before it came back from Not now"


# A follow-up's check found it done ("<CHECKED_BY>: <why>", pulse_followup).
CHECKED_BY = "pulse follow-up check"


# Pulse closed a promise or a watch by telling the user ("<TOLD_BY>", or with
# its level: "<TOLD_BY> (screen)"): the news was the follow-up itself.
TOLD_BY = "pulse follow-up"


def told(closed_by: Any) -> bool:
    """Whether an item was closed by Pulse telling the user (``TOLD_BY``)."""
    return isinstance(closed_by, str) and (
        closed_by == TOLD_BY or closed_by.startswith(f"{TOLD_BY} (")
    )


def action_card(pulse_store: store.PulseStore, card_id: Any) -> dict:
    """The card ``card_id`` names, if Done and Do it take it (a follow-up or
    a report item, whether or not something remembered is behind it), or
    Invalid("card")."""
    card = (
        pulse_store.card(card_id)
        if isinstance(card_id, int) and not isinstance(card_id, bool)
        else None
    )
    if card is None or card["kind"] not in ("followup", NOTICED):
        raise Invalid("card")
    return card


def done(pulse_store: store.PulseStore, card_id: Any, is_done: Any, *, now: float) -> bool:
    """Marks a card done, or takes the mark off (Undo); whether it changed.
    Done closes the promise behind it as done and stops its checks, without
    a rating: Pulse was right to bring it up, the user just hadn't said. A
    report item Pulse found on its own has nothing behind it: Done marks the
    card, which the next report reads (pulse_candidates.recent_section).
    Undo puts the promise and its checks back as they were; taking off a
    mark Pulse made, it keeps Pulse from marking the card again from its
    chat (pulse_followup.read_first)."""
    card = action_card(pulse_store, card_id)
    if not isinstance(is_done, bool):
        raise Invalid("done")
    if is_done:
        return pulse_store.mark_done(card["id"], card["item_id"], closed_by=DONE_BY, now=now)
    return pulse_store.unmark_done(
        card["id"],
        card["item_id"],
        closed_by=(DONE_BY, ACT_DONE_BY, HELD_DONE_BY, RESTED_DONE_BY),
        now=now,
    )


def dismiss(
    pulse_store: store.PulseStore,
    card_id: Any,
    dismissed: Any,
    *,
    now: float,
    rest_until: float | None = None,
) -> bool:
    """Swipes a card away ("Not now"), or puts it back; whether it changed.
    Nothing is learned: the kind keeps its loudness and no rating counts.
    With ``rest_until`` (pulse_followup.rest_time: later today, tomorrow or
    next week) the card comes back as new at that time, its chat read first
    (pulse_followup.return_rested, check_rested), and the remembered thing
    behind it rests until then; without one it stays away, and the thing
    rests a week (pulse_report.DISMISS_REST_S). A held card swiped away
    stays out of the morning brief while it's away."""
    card = (
        pulse_store.card(card_id)
        if isinstance(card_id, int) and not isinstance(card_id, bool)
        else None
    )
    if card is None:
        raise Invalid("card")
    if not isinstance(dismissed, bool):
        raise Invalid("dismissed")
    return pulse_store.dismiss_card(card["id"], dismissed, now, rest_until if dismissed else None)


class Invalid(ValueError):
    """A rating Pulse doesn't take: ``field`` names what's wrong."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field


def _lesson(
    pulse_store: store.PulseStore,
    kind: str,
    what: str,
    *,
    value: str = "",
    card: dict | None = None,
    cause: str,
    now: float,
    unless: tuple = (),
    limit: int = 0,
    chat: tuple[str, str] | None = None,
) -> dict | None:
    """The lesson added, or None when ``limit`` like it are in force already
    (or, for a level, when the kind is at that level already). ``chat``: a
    rule's (profile, chat id), when it isn't the card's own."""
    profile, chat_id = (
        chat if chat is not None else ((card["profile"], card["chat_id"]) if card else ("", ""))
    )
    row = {
        "kind": kind,
        "what": what,
        "value": value,
        "profile": profile if card or chat else "",
        "chat_id": chat_id if what == _runtime.RULE else "",
        "card_id": card["id"] if card else None,
        "cause": cause,
        "created_at": now,
    }
    changes_from = _runtime.DEFAULT_LEVELS.get(kind, "push") if what == _runtime.LEVEL else None
    lesson_id = pulse_store.add_lesson(row, unless=unless, limit=limit, changes_from=changes_from)
    if lesson_id is None:
        return None
    row["id"] = lesson_id
    return row


def set_level(
    pulse_store: store.PulseStore,
    kind: str,
    level_name: str,
    now: float,
    *,
    cause: str = SET,
    card: dict | None = None,
) -> dict | None:
    """Sets the kind's level, a ceiling (the user's, or "too often" with
    ``card``); the lesson, or None when it's there already. Only the
    levels of follow-ups, deadlines and next steps are set by the user
    (DEFAULT_LEVELS); "too often" sets a report kind's."""
    if not isinstance(kind, str) or (
        kind not in _runtime.DEFAULT_LEVELS and (cause == _runtime.SET or not kind)
    ):
        raise Invalid("kind")
    if not isinstance(level_name, str) or level_name not in _runtime.LEVELS:
        raise Invalid("level")
    if _runtime.level(pulse_store, kind) == level_name:
        return None
    return _lesson(
        pulse_store, kind, _runtime.LEVEL, value=level_name, card=card, cause=cause, now=now
    )


def lesson_kind(card: dict) -> str:
    """The kind a card's reasons teach about: a follow-up's, or a report
    item's own kind (its topic)."""
    return (card["topic"] or "other") if card["kind"] == NOTICED else card["kind"]


def source_chat(pulse_store: store.PulseStore, card: dict) -> tuple[str, str] | None:
    """The chat a card's thing came from, as (profile, chat id): a
    follow-up's, a report item's candidate's (none when it came from the
    calendar, reminders or notes), or once the journal no longer has it, the
    chat of the remembered thing behind it or the one it was found in (the
    card points there, with no message of Pulse's turn). None when there's
    no chat."""
    if card["kind"] != NOTICED:
        return (card["profile"], card["chat_id"]) if card["chat_id"] else None
    found = pulse_store.card_candidate(card["id"])
    if found is not None:
        return (found["profile"], found["chat_id"]) if found["chat_id"] else None
    in_chat = card["item_id"] is not None or card["message_id"] is None
    return (card["profile"], card["chat_id"]) if in_chat and card["chat_id"] else None


def rate(
    pulse_store: store.PulseStore,
    card_id: Any,
    rating: Any,
    reason: Any = "",
    *,
    now: float,
    zone: Any = None,
    rest_until: float | None = None,
) -> list[dict | None]:
    """Records a rating (a signal pulse_prefs learns from, slowly) and acts
    on its reason at once; the lessons it made. Rating a card again replaces
    its signal; lessons an earlier rating made stay until undone. "Wrong
    time" swipes the card away until ``rest_until``
    (pulse_followup.wrong_time_rest), and closes the part of the day it
    pushed in, in ``zone``, for its kind."""
    card = (
        pulse_store.card(card_id)
        if isinstance(card_id, int) and not isinstance(card_id, bool)
        else None
    )
    if card is None:
        raise Invalid("card")
    if rating not in _runtime.RATINGS:
        raise Invalid("rating")
    reason = reason or ""
    if reason not in ("", *_runtime.REASONS) or (reason and rating != "down"):
        raise Invalid("reason")
    if (
        card["kind"] not in _runtime.DEFAULT_LEVELS and card["kind"] != NOTICED
    ):  # checked before the rating is kept
        raise Invalid("card")
    while not pulse_store.rate_card(card, rating=rating, reason=reason, now=now):
        card = pulse_store.card(card["id"])  # rated meanwhile: count from what it says now
        if card is None:
            raise Invalid("card")
    if reason == _runtime.WRONG_TIME and rest_until is not None:
        pulse_store.dismiss_card(card["id"], True, now, rest_until)
    if card["rating"] == rating and card["reason"] == reason:
        return []
    kind = lesson_kind(card)
    made: list[dict | None] = []
    if reason == "not_relevant":
        chat = source_chat(pulse_store, card)
        if (
            chat is not None
        ):  # a rule needs a chat: one from the calendar or notes counts as the thumb only
            made.append(
                _lesson(
                    pulse_store,
                    card["kind"],
                    _runtime.RULE,
                    value=_runtime._clip(card["title"] or card["news"], _runtime.TOPIC_LIMIT),
                    card=card,
                    cause="not relevant",
                    now=now,
                    unless=("profile", "chat_id", "value"),
                    limit=1,
                    chat=chat,
                )
            )
    elif reason == "already_knew":
        made.append(
            _lesson(
                pulse_store, kind, _runtime.SEEN, card=card, cause="already knew", now=now, limit=1
            )
        )
    elif reason == "too_late":
        sooner = _lesson(
            pulse_store,
            kind,
            _runtime.SOONER_LESSON,
            card=card,
            cause="too late",
            now=now,
            limit=_runtime.MAX_SOONER,
        )
        made.append(sooner)
        if sooner and kind == "followup":  # checks already booked come sooner too
            pulse_store.sooner_followups(_runtime.SOONER, now)
    elif reason == "too_often" and _runtime.LEVELS.index(
        _runtime.level(pulse_store, kind)
    ) < _runtime.LEVELS.index("brief"):
        made.append(set_level(pulse_store, kind, "brief", now, cause=_runtime.TOO_OFTEN, card=card))
    elif reason == _runtime.WRONG_TIME and card["level"] == "push" and zone is not None:
        # Only a push came at a time: a card on the screen or in the brief waited for the user.
        made.append(
            _lesson(
                pulse_store,
                kind,
                _runtime.PART,
                value=hours.part_of(pulse_store, zone, float(card["created_at"])),
                card=card,
                cause="wrong time",
                now=now,
                unless=("value",),
                limit=1,
            )
        )
    return made


def undo(pulse_store: store.PulseStore, lesson_id: Any, now: float) -> bool:
    if not isinstance(lesson_id, int) or isinstance(lesson_id, bool):
        raise Invalid("lesson")
    return pulse_store.undo_lesson(lesson_id, now)


RESET_VALUE_LIMIT = 300


# The places a reset can name, as pulse_prefs.place writes them.
_RESET_PLACE = re.compile(r"chat:[^:]*:.+|area:.+|source:.+", re.S)


def _plain(text: str) -> bool:
    """No control characters (the C0 set, DEL and the C1 set, which the CLI
    and the app would otherwise echo back), and nothing UTF-8 can't carry
    (an unpaired surrogate from JSON)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def reset(pulse_store: store.PulseStore, scope: Any, value: Any, now: float) -> dict:
    """Forgets what learning holds about one thing (pulse_prefs.forget): a
    kind, a place or a timing (``scope`` "kind", "place" or "timely", with
    the attribute's value as pulse_prefs.preferences gives it), a kind's
    loudness ("loud", with the kind), or everything ("everything", no
    value). The lesson; undoing it counts the signals again."""
    if not isinstance(scope, str) or scope not in prefs.RESET_SCOPES:
        raise Invalid("scope")
    value = value if isinstance(value, str) else None
    if (
        value is None
        or (scope == prefs.EVERYTHING) != (value == "")
        or len(value) > RESET_VALUE_LIMIT
        or not _plain(value)
        or (scope == "timely" and value not in ("yes", "no"))
        or (scope == "place" and not _RESET_PLACE.fullmatch(value))
    ):
        raise Invalid("value")
    row = _lesson(pulse_store, scope, _runtime.RESET, value=value, cause="reset", now=now)
    assert row is not None  # no limit: always added
    return row
