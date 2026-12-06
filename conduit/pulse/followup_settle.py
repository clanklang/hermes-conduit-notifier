"""Settle Pulse sends and advance their follow-up state."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import followup_send as _facade
from . import pulse_followup as _runtime
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_store as store


def _told(
    pulse_store: store.PulseStore,
    item: dict,
    followup: dict,
    now: float,
    loudness: str,
    home: Path | None,
    *,
    timing: dict[str, Any] | None = None,
    looked: Sequence[str] = (),
) -> None:
    """A follow-up reached the user (delivered, or a card at ``loudness``):
    its card, then the promise closes, or, for the week-old "still want
    it?", stays open for one last check. ``timing``: what held it, for its
    Why? (``held_note``); the row's when not given. ``looked``: what the
    turn that told it looked up (pulse_tools labels)."""
    attrs = _facade.item_attrs(item, now)
    why = followup["why"].rstrip()
    note = _facade.held_note(
        _runtime.followup_timing(followup) if timing is None else timing, loudness
    )
    if note:
        why = f"{why}{'' if not why or why[-1] in '.!?…' else '.'} {note}".strip()
    # The week-old ask names what it's about; the follow-up row keeps STALE_NEWS as its mark.
    news = (
        _runtime.stale_news(item.get("text"), item.get("kind") or "")
        if followup["news"] == _runtime.STALE_NEWS
        else followup["news"]
    )
    pick = (
        pulse_picks.loads(followup.get("pick")) if followup["news"] != _runtime.STALE_NEWS else None
    )
    if pick is not None:
        pulse_picks.count(
            pulse_store,
            now,
            [f"shape:{pick.get('shape')}"]
            + ([f"plain:{pick['dropped']}"] if pick.get("dropped") else []),
        )
    learning.add_card(
        pulse_store,
        kind=_runtime.FOLLOWUP,
        item=item,
        level_name=loudness,
        news=news,
        why=why,
        chat_title=_facade.chat_title(home, item) if home is not None else "",
        now=now,
        learned=pulse_store.learned(now).factor(attrs),
        place=attrs["place"],
        band=attrs["band"],
        looked=looked,
        pick=pick,
    )
    if (
        followup["news"] == _runtime.STALE_NEWS
        and item["status"] == "open"
        and item["superseded_at"] is None
    ):
        # The ask is done with: news from the last check gets its own attempts.
        pulse_store.retire_attempts(f"-f{item['id']}")
        pulse_store.decide_followup(
            followup["item_id"],
            decision=_runtime.ASKED,
            news=followup["news"],
            why=followup["why"],
            checks=followup["checks"],
            next_check_at=now + _runtime.BACKOFF_S[-1],
            now=now,
        )
        return
    # Closed by the user (or the chat) while it was on its way: the item says so, not "told".
    # A reminded commitment isn't done, only reminded: memory's "done" needs the chat to show it.
    status, by = (
        (_runtime.REMINDED, "pulse reminder")
        if item["kind"] == _runtime.COMMITMENT
        else ("done", learning.TOLD_BY)
    )
    told = pulse_store.close_item(
        followup["item_id"],
        status=status,
        closed_by=by if loudness == "push" else f"{by} ({loudness})",
    )
    pulse_store.decide_followup(
        followup["item_id"],
        decision=(
            {"push": "told", "screen": "shown", "brief": "held"}.get(loudness, "shown")
            if told
            else "closed"
        ),
        news=followup["news"],
        why=followup["why"],
        checks=followup["checks"],
        next_check_at=None,
        now=now,
    )


def settle(pulse_store: store.PulseStore, now: float, home: Path | None = None) -> None:
    """Closes the promises whose follow-up was delivered, and marks the ones
    that ran out of tries (`pulse followups` shows both)."""
    for followup in pulse_store.followups_to_tell():
        attempts = _facade.attempts_of(pulse_store, followup["item_id"])
        delivered = [row for row in attempts if row["state"] == store.DELIVERED]
        if delivered:
            item = pulse_store.item(followup["item_id"])
            if item is None:
                pulse_store.decide_followup(
                    followup["item_id"],
                    decision="closed",
                    news=followup["news"],
                    why=followup["why"],
                    checks=followup["checks"],
                    next_check_at=None,
                    now=now,
                )
                continue
            _told(
                pulse_store,
                item,
                followup,
                now,
                "push",
                home,
                looked=[
                    label for row in delivered for label in store.looked_labels(row.get("looked"))
                ],
            )
        elif len(attempts) >= _runtime.TRIES and all(
            row["state"] not in store.IN_FLIGHT for row in attempts
        ):
            # Out of memory's open promises, so it isn't counted or reported as open; the journal says why.
            expired = pulse_store.close_item(
                followup["item_id"], status="expired", closed_by="pulse follow-up not delivered"
            )
            pulse_store.decide_followup(
                followup["item_id"],
                decision="undelivered" if expired else "closed",
                news=followup["news"],
                why=f"{followup['why']} (not delivered after {_runtime.TRIES} tries: "
                f"{attempts[-1]['detail']})"[: _runtime.WHY_LIMIT],
                checks=followup["checks"],
                next_check_at=None,
                now=now,
            )
