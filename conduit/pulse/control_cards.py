"""Build the Pulse card feed and handle per-card actions."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import (
    pulse,
    pulse_followup,
    pulse_hours,
    pulse_learning,
    pulse_picks,
    pulse_proposals,
    pulse_quiet,
)
from . import pulse_control as _runtime

ITEMS = 200


def followups(pulse_store: Any, limit: int = ITEMS) -> list[dict[str, Any]]:
    """Promises Pulse checks on, most recently decided first: the journal."""
    out = []
    for row in pulse_store.followups(limit):
        item = pulse_store.item(row["item_id"])
        out.append(
            {
                "id": row["item_id"],
                "text": item["text"] if item else "",
                "evidence": item["evidence"] if item else "",
                "profile": item["profile"] if item else "",
                "chat_id": item["chat_id"] if item else "",
                "message_id": item["message_id"] if item else None,
                "decision": row["decision"] or "waiting",
                "why": row["why"],
                "news": row["news"],
                "checks": row["checks"],
                "next_check_at": row["next_check_at"],
                "updated_at": row["updated_at"],
            }
        )
    return out


def _card_events(home: Path, cards: list[dict]) -> dict[str, dict]:
    """The phone's calendar entries the cards are about, by id, for their
    Join links; {} when the phone shares no calendar."""
    ids = [
        event_id
        for event_id in (pulse_picks.calendar_event_id(card.get("subject")) for card in cards)
        if event_id
    ]
    if not ids:
        return {}
    try:
        from ...phone_store import store_for as phone_store_for  # ty: ignore[import-not-found]

        phone = phone_store_for(home)[0]
        if not phone.exists():
            return {}
        with phone.reader("events") as opened:
            if opened is None:
                return {}
            db, device = opened
            return phone.events_by_id(db, device["id"], ids)
    except Exception:
        return {}


def _do_it_elsewhere(
    home: Path | None, cards: list[dict], chat: Any, workers: dict, now: float
) -> dict[tuple[str, str], str]:
    """The cards' chats Do it goes past by default (pulse_followup.do_it_elsewhere),
    never Pulse's own chat (in the main profile) or a Kanban task's worker."""
    if home is None:
        return {}
    skip = list(workers) + ([("", chat.chat_id)] if chat else [])
    return pulse_followup.do_it_elsewhere(Path(home), cards, now=now, skip=skip)


def feed(
    pulse_store: Any,
    home: Path | None = None,
    limit: int = pulse_learning.CARDS,
    proposals: bool = False,
    looks: bool = False,
) -> dict[str, Any]:
    """The Pulse screen: what Pulse brought the user, newest first, how many
    are unseen, each kind's loudness, and the Pulse chat's id ("" when
    there's none), which Conduit keeps behind the screen. ``proposals``:
    the app shows suggestion cards (pulse_proposals), each with its
    "proposal"; an app that doesn't ask gets none, nor counts them. A card
    from a Kanban task's worker has "kanban_task", the task's id ("" when
    unknown): the app shows the task, and Do it starts a new chat. A card
    whose chat Do it goes past by default has "do_it_elsewhere" ("gateway"
    for a messaging platform's chat, "idle" for one quiet for three days):
    the app opens a new chat, or Settings > Pulse's Bot Chat, in its place,
    and a long press can still pick the card's own chat (issue 3827).
    ``looks``: the app draws each card from its pick (pulse_picks): every
    card gets "look" (shape, facts, actions, line and detail; "plain" for
    one from before picks), "card_ref" (its permanent "pc_<id>") and
    "subject"; an app that doesn't ask gets the cards as before."""
    # Pulse off: no chat stands behind the screen, whatever is titled Pulse.
    on = home is not None and pulse_store.get("enabled")
    chat = pulse.home_chat(pulse_store, Path(home))[0] if on else None
    without = () if proposals else (pulse_proposals.PROPOSAL,)
    cards = pulse_store.cards(limit, without=without)
    marks = pulse_store.done_marks([card["id"] for card in cards])
    acts = pulse_store.acted_at([card["id"] for card in cards])
    now = time.time()
    zone = pulse.report_zone(pulse_store, Path(home) if home is not None else Path("."), now)
    # A card from a Kanban task's worker names the task (pulse_followup.worker_tasks).
    workers = pulse_followup.worker_tasks(Path(home), cards) if home is not None else {}
    events = _card_events(Path(home), cards) if looks and home is not None else {}
    # A card whose chat is a messaging platform's or has gone quiet: Do it
    # opens a new chat by default (issue 3827), the chat itself one pick away.
    elsewhere = _do_it_elsewhere(home, cards, chat, workers, now)
    entries = []
    for card in cards:
        entry = pulse_learning.card_entry(card, marks.get(card["id"]), acts.get(card["id"]))
        entry["news"] = pulse_learning.shown_news(
            pulse_store, card
        )  # a week-old ask names what it's about
        task = workers.get((card.get("profile") or "", card.get("chat_id") or ""))
        if task is not None:
            entry["kanban_task"] = task
        reason = elsewhere.get((card.get("profile") or "", card.get("chat_id") or ""))
        if reason:
            entry["do_it_elsewhere"] = reason
        proposal = (
            pulse_store.proposal(card.get("proposal"))
            if card["kind"] == pulse_proposals.PROPOSAL
            else None
        )
        if proposal is not None:
            entry["proposal"] = pulse_proposals.entry(
                proposal, Path(home) if home is not None else Path("."), now
            )
        if looks:
            shown = pulse_picks.look(card)
            event_id = pulse_picks.calendar_event_id(card.get("subject"))
            if event_id:
                shown = pulse_picks.calendar_look(shown, events.get(event_id))
            entry.update(
                look=shown,
                card_ref=pulse_picks.card_id_text(card["id"]),
                subject=card.get("subject") or "",
                updated_at=card.get("updated_at"),
            )
        entries.append(entry)
    return {
        "cards": entries,
        "unseen": pulse_store.unseen_cards(without=without),
        "levels": pulse_learning.levels(pulse_store),
        "home_chat_id": chat.chat_id if chat else "",
        # The profile Pulse runs in, whose chats it reads: Conduit makes,
        # hides and opens Pulse's chat there (issue 1681).
        "profile": pulse_proposals.profile_name(Path(home)) if home is not None else "default",
        # The screen says when Pulse is quiet (pulse_quiet) and until when.
        "quiet_now": pulse_quiet.why(pulse_store, zone, now),
        "quiet_ends_at": pulse_quiet.ends_at(pulse_store, zone, now),
        # Its turns failing in a row (pulse.turn_trouble), for a banner
        # on the Pulse screen: the line, or "" while they get through.
        "trouble": ((pulse.turn_trouble(pulse_store, zone) or {}).get("line", "") if on else ""),
        # The night (pulse_hours): Not now's "later today" ends when it starts,
        # and at night it's just before the morning brief.
        "night": pulse_hours.night_text(pulse_store),
        "night_now": pulse_hours.is_night(pulse_store, zone, now),
        "brief_time": pulse.report.clock_text(
            pulse_store.get("brief_time") or pulse.brief.DEFAULT_TIME
        ),
    }


def see(pulse_store: Any, ids: Any, now: float | None = None, proposals: Any = False) -> int:
    """Marks cards seen: a list of ids, or for None every card the app's feed
    shows, so suggestion cards only with ``proposals``, as `feed`."""
    if ids is not None and not (
        isinstance(ids, list)
        and len(ids) <= 500
        and all(isinstance(value, int) and not isinstance(value, bool) for value in ids)
    ):
        raise _runtime.Refused("invalid", field="ids")
    if not isinstance(proposals, bool):
        raise _runtime.Refused("invalid", field="proposals")
    return pulse_store.see_cards(
        ids,
        time.time() if now is None else now,
        without=() if proposals else (pulse_proposals.PROPOSAL,),
    )


def _learning(action: Any) -> Any:
    try:
        return action()
    except pulse_learning.Invalid as error:
        raise _runtime.Refused("invalid", field=error.field) from None


def add_proposal(
    pulse_store: Any, proposal_id: Any, home: Any, now: float | None = None
) -> dict[str, Any]:
    """Add on a suggestion's card (pulse_proposals.add): the suggestion as
    the feed shows it, with the phone change's "change_id". Refused with
    "already_added" for a second tap, "dismissed", "expired" or
    "not_found", or the phone store's code and its "note"."""
    return _proposal(
        lambda: pulse_proposals.add(
            pulse_store, proposal_id, Path(home), time.time() if now is None else now
        )
    )


def dismiss_proposal(
    pulse_store: Any, proposal_id: Any, home: Any, now: float | None = None
) -> dict[str, Any]:
    """Not now on a suggestion's card: it won't be added, and the card goes.
    Refused with "already_added" once Add was tapped, "dismissed" for a
    second tap, "expired" or "not_found"."""
    return _proposal(
        lambda: pulse_proposals.dismiss(
            pulse_store, proposal_id, Path(home), time.time() if now is None else now
        )
    )


def undo_proposal(
    pulse_store: Any, proposal_id: Any, home: Any, now: float | None = None
) -> dict[str, Any]:
    """Undo on an added suggestion's card: asks the phone to delete it, once.
    Refused with "not_added" when there's nothing on the phone to delete,
    "already_undone" while a delete is on its way or done, or the phone
    store's code and its "note"."""
    return _proposal(
        lambda: pulse_proposals.undo(
            pulse_store, proposal_id, Path(home), time.time() if now is None else now
        )
    )


def _proposal(action: Any) -> dict[str, Any]:
    try:
        return action()
    except pulse_proposals.ProposalError as error:
        raise _runtime.Refused(error.code, **({"note": error.note} if error.note else {})) from None


def rate(
    pulse_store: Any,
    card_id: Any,
    rating: Any,
    reason: Any = "",
    now: float | None = None,
    home: Any = None,
) -> list[dict]:
    """Rates a card; the lessons it made, as `learned` lists them. Refused
    while Pulse is off, as setting a level is: a rating can move one.
    "Wrong time" swipes the card away until a better time
    (pulse_followup.wrong_time_rest) in the user's time zone (``home``
    gives it: pulse.report_zone)."""
    if not pulse_store.get("enabled"):
        raise _runtime.Refused("pulse_off")
    now = time.time() if now is None else now
    zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
    rest_until = (
        pulse_followup.wrong_time_rest(pulse_store, zone, now)
        if reason == pulse_learning.WRONG_TIME
        else None
    )
    made = _learning(
        lambda: pulse_learning.rate(
            pulse_store, card_id, rating, reason, now=now, zone=zone, rest_until=rest_until
        )
    )
    return [pulse_learning.lesson_entry(lesson) for lesson in made if lesson]


def done(pulse_store: Any, card_id: Any, is_done: Any = True, now: float | None = None) -> bool:
    """Marks a follow-up or report item card done (a promise behind it
    closes, no rating), or Undo with False; whether it changed."""
    return _learning(
        lambda: pulse_learning.done(
            pulse_store, card_id, is_done, now=time.time() if now is None else now
        )
    )


def dismiss(
    pulse_store: Any,
    card_id: Any,
    dismissed: Any = True,
    now: float | None = None,
    until: Any = None,
    home: Any = None,
) -> bool:
    """Swipes a card away ("Not now", nothing learned) until later today,
    tomorrow or next week (``until``, pulse_followup.RESTS: it comes back
    as new then) or for good, or puts it back with False; whether it
    changed. ``home`` gives the user's time zone (pulse.report_zone)."""
    now = time.time() if now is None else now
    rest_until = None
    if until is not None and dismissed is True:
        if not isinstance(until, str) or until not in pulse_followup.RESTS:
            raise _runtime.Refused("invalid", field="until")
        if (
            not isinstance(card_id, int)
            or isinstance(card_id, bool)
            or pulse_store.card(card_id) is None
        ):
            raise _runtime.Refused(
                "invalid", field="card"
            )  # before the zone is read for a card that isn't there
        zone = pulse.report_zone(pulse_store, Path(home) if home else Path("."), now)
        rest_until = pulse_followup.rest_time(until, now, zone, pulse_store)
    return _learning(
        lambda: pulse_learning.dismiss(
            pulse_store, card_id, dismissed, now=now, rest_until=rest_until
        )
    )


def acted(
    pulse_store: Any,
    card_id: Any,
    now: float | None = None,
    chat: Any = None,
    new_chat: Any = False,
) -> bool:
    """Do it on a follow-up or report item card: Pulse reads the chat Do it
    opened once it has answered and marks the card done if it got done;
    whether a check was booked. ``chat``: {"profile", "id"} of the chat Do
    it used when it isn't the card's own (a bot's Bot Chat), when the app
    names one. ``new_chat``: true when Do it opened a new chat in place of
    the card's own chat (issue 3827), which the check finds by its subject."""
    return _learning(
        lambda: pulse_followup.act(
            pulse_store,
            card_id,
            now=time.time() if now is None else now,
            chat=pulse_followup.act_chat(chat),
            new_chat=new_chat is True,
        )
    )
