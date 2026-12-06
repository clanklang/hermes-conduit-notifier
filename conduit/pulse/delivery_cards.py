"""Finalize Pulse turn cards and brief items after delivery."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from . import pulse as _runtime
from . import pulse_brief as brief
from . import pulse_candidates as candidates
from . import pulse_delivery as delivery
from . import pulse_followup as followup
from . import pulse_hermes as hermes
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_report as report
from . import pulse_store as store
from .push_payload import _run_closes


def _turn_cards(pulse_store: store.PulseStore, home: Path, changed: list[dict], now: float) -> None:
    """A report or brief that reached the Pulse chat goes on the Pulse screen
    too: a report as one card per item, a brief as Hermes wrote it, linked
    to its message in the chat. Those
    delivered in the last few minutes are tried again, so a card a busy
    state.db kept out still lands (a card is never added twice)."""
    rows = {row["attempt_id"]: row for row in changed}
    for kind in _runtime.TURN_WHY:
        for row in pulse_store.attempts_since(kind, now - _runtime.TURN_CARD_RETRY_S - 86400):
            if row["updated_at"] >= now - _runtime.TURN_CARD_RETRY_S:
                rows.setdefault(row["attempt_id"], row)
    # An attempt whose card landed isn't looked up again: a compaction since
    # would give its reply new ids, and a second card.
    done = pulse_store.get(_runtime.TURN_CARDS_DONE)
    done = [str(attempt) for attempt in done] if isinstance(done, list) else []
    rows = {
        attempt: row
        for attempt, row in rows.items()
        if row["state"] == store.DELIVERED
        and row["kind"] in _runtime.TURN_WHY
        and attempt not in done
    }
    if not rows:
        return
    chat = _runtime.home_chat(pulse_store, home)[0]
    title = (chat.title if chat else "") or pulse_store.get("home_title") or "Pulse"
    for attempt, row in rows.items():
        # What the turn looked up first, on each of its cards for Why?.
        looked = store.looked_labels(row.get("looked"))
        try:
            turn = hermes.find_turn(
                home,
                chat_id=row["session_key"],
                tag=row["tag"],
                since=row["created_at"] - delivery.SINCE_SLACK_S,
            )
            picked = (
                _runtime._run_picks(pulse_store, row)
                if turn is not None and row["kind"] == _runtime.REPORT
                else None
            )
            if picked is not None:
                # Made from the candidate list: its picks are its cards, whatever the reply says.
                closing = _run_closes(pulse_store, row, now)
                if picked or closing:
                    learning.add_noticed_cards(
                        pulse_store,
                        turn=turn,
                        lines=candidates.lines(picked),
                        chat_id=row["session_key"],
                        chat_title=title,
                        shown=candidates.shown(picked),
                        kinds=report.KINDS,
                        item_chat_title=lambda item: followup.chat_title(home, item),
                        now=now,
                        attempt=str(attempt),
                        marks=(_runtime.TURN_CARDS_DONE, store.SPLIT_REPORTS),
                        keep=_runtime.TURN_CARDS_DONE_KEEP,
                        links=[pick["id"] for pick in picked],
                        found_in=candidates.found_in(picked),
                        whys=candidates.whys(picked),
                        levels=candidates.levels(picked),
                        factors=candidates.factors(picked),
                        attrs=candidates.card_attrs(picked),
                        looked=looked,
                        looks=candidates.looks(picked),
                        subjects=candidates.subjects(picked),
                        closing=closing,
                    )
                else:
                    _mark_turn_card(pulse_store, attempt)
                continue
            if row["kind"] == _runtime.REPORT:
                # A report with no candidate list behind it (one an older
                # build sent): its words aren't read back into cards.
                if turn is not None:
                    _mark_turn_card(pulse_store, attempt)
                continue
            # A brief comes with a push.
            if turn is not None and learning.empty_turn(row["kind"], turn.reply):
                # Nothing brought up: no card, and no looking it up again.
                _mark_turn_card(pulse_store, attempt)
                continue
            card = turn is not None and learning.add_turn_card(
                pulse_store,
                kind=row["kind"],
                chat_id=row["session_key"],
                chat_title=title,
                turn=turn,
                level_name="push" if row["kind"] == _runtime.BRIEF else "screen",
                why=_runtime.TURN_WHY[row["kind"]],
                now=now,
                brief=str(row["item_id"] or "") if row["kind"] == _runtime.BRIEF else "",
                looked=looked,
                look=_brief_look(pulse_store, row, turn, now)
                if row["kind"] == _runtime.BRIEF
                else None,
            )
            if card:
                _mark_turn_card(pulse_store, attempt)
        except (hermes.HermesUnreadable, sqlite3.Error):
            _runtime.logger.debug(
                "conduit_push: Pulse: no card for %s yet", row["tag"], exc_info=True
            )


def _brief_look(pulse_store: store.PulseStore, row: dict, turn: Any, now: float) -> dict | None:
    """A brief's parts for its card, the held cards it brought counted
    (those still pending when it isn't settled yet)."""
    item_id = str(row["item_id"] or "")
    held = pulse_store.brought_by(item_id) if item_id else 0
    pending = pulse_store.get(brief.PENDING)
    if not held and isinstance(pending, dict) and pending.get("item_id") == item_id:
        held = len(pending.get("ids") or [])
    try:
        look = brief.look(turn.reply or "", held)
        pulse_picks.count(
            pulse_store,
            now,
            ["shape:brief"]
            + (
                ["brief:no_lines"]
                if not any(look["facts"]["counts"][key] for key in ("today", "open"))
                else []
            ),
        )
        return look
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse: brief look failed", exc_info=True)
        return None


def _mark_turn_card(pulse_store: store.PulseStore, attempt: Any) -> None:
    """Notes that ``attempt``'s card is settled, appended in one write so a
    second process's marks are never written over."""
    pulse_store.add_cards(
        [],
        attempt=str(attempt),
        marks=(_runtime.TURN_CARDS_DONE,),
        keep=_runtime.TURN_CARDS_DONE_KEEP,
    )
