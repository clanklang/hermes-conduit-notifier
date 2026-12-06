"""Run due Pulse follow-ups and wake their checks."""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import tzinfo
from pathlib import Path

from . import pulse_followup as _runtime
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_report as report
from . import pulse_store as store
from .followup_acts import (
    check_acts,
)
from .followup_context import (
    COMMITMENT,
    WATCH,
    check,
    material,
)
from .followup_discovery import (
    _tell,
)
from .followup_send import (
    mute,
)
from .pulse_followup import Llm


def check_all_now(pulse_store: store.PulseStore, now: float) -> None:
    """Brings every scheduled check forward to ``now`` and frees the day's
    reminders, when `pulse followups now` asked (after ``schedule``). Not
    news held for its time: it's told, and checked again when it may go."""
    asked = pulse_store.get(_runtime.NOW_REQUESTED)
    if not isinstance(asked, (int, float)) or isinstance(asked, bool):
        return
    pulse_store.set(_runtime.NOW_REQUESTED, None)
    if now - asked > _runtime.NOW_WINDOW_S:
        return
    pulse_store.set(_runtime.REMINDERS_TOLD, [])
    for row in pulse_store.followups(-1):  # -1: every row
        # Not the "still want it?" ones: their next check closes them on no
        # news. Nor one waiting for its place: its time is when the user gets there.
        if (
            row["next_check_at"] is not None
            and row["next_check_at"] > now
            and row["decision"] not in (_runtime.ASKED, _runtime.TIMED, _runtime.PLACE)
        ):
            pulse_store.decide_followup(
                row["item_id"],
                decision=row["decision"],
                news=row["news"],
                why=row["why"],
                checks=int(row["checks"]),
                next_check_at=now,
                now=now,
                failures=int(row["failures"]),
                timing=_runtime.followup_timing(row),
            )


def inbox_arrived(pulse_store: store.PulseStore, now: float) -> bool:
    """Marks that the inbox took new events, for ``check_watches_now``, when
    an open watch is there to check. True when it also asked for a run now
    (``memory_requested``): at most every ARRIVAL_EVERY_S, so a busy phone
    doesn't start a run per notification; later arrivals ride the next one."""
    if (
        not pulse_store.get("enabled")
        or not pulse_store.get("followups")
        or not pulse_store.get("memory")
        or not pulse_store.open_items(WATCH, 1)
    ):
        return False
    pulse_store.set(_runtime.INBOX_ARRIVED, now)
    last = pulse_store.get(_runtime.ARRIVAL_ASKED)
    if (
        isinstance(last, (int, float))
        and not isinstance(last, bool)
        and 0 <= now - last < _runtime.ARRIVAL_EVERY_S
    ):
        return False
    pulse_store.set(_runtime.ARRIVAL_ASKED, now)
    pulse_store.set("memory_requested", True)
    return True


def check_watches_now(pulse_store: store.PulseStore, now: float) -> None:
    """Brings the checks of open watches forward to ``now`` once the inbox
    took new events (after ``schedule``). A watch asked if it's still
    wanted keeps its last check, and one whose news waits for its time
    keeps that."""
    arrived = pulse_store.get(_runtime.INBOX_ARRIVED)
    if not isinstance(arrived, (int, float)) or isinstance(arrived, bool):
        return
    pulse_store.set(_runtime.INBOX_ARRIVED, None)
    watches = {item["id"] for item in pulse_store.open_items(WATCH)}
    for row in pulse_store.followups(-1):
        if (
            row["item_id"] in watches
            and row["next_check_at"] is not None
            and row["next_check_at"] > now
            and row["decision"] not in (_runtime.ASKED, _runtime.TIMED)
        ):
            pulse_store.decide_followup(
                row["item_id"],
                decision=row["decision"],
                news=row["news"],
                why=row["why"],
                checks=int(row["checks"]),
                next_check_at=now,
                now=now,
                failures=int(row["failures"]),
                timing=_runtime.followup_timing(row),
            )


def schedule(pulse_store: store.PulseStore, now: float) -> None:
    """Gives every open promise a check schedule, and drops the schedule of
    one that was closed or replaced (memory supersedes and closes items)."""
    open_ids = set()
    off = learning.level(pulse_store, _runtime.FOLLOWUP) == "off"
    pace = learning.pace(pulse_store, _runtime.FOLLOWUP)
    for kind in _runtime.KINDS:
        for item in pulse_store.open_items(kind):
            open_ids.add(item["id"])
            if off:  # turned off by ratings: no new schedules until it's back on
                continue
            if _runtime.waits_for_place(item):
                # Said with its place, or since: it waits for that, not a schedule.
                pulse_store.place_followup(
                    item["id"],
                    next_check_at=_runtime.place_wait_end(item),
                    now=now,
                    decision=_runtime.PLACE,
                )
            else:
                pulse_store.add_followup(
                    item["id"], next_check_at=_runtime.first_check(item, pace), now=now
                )
    pulse_store.end_followups(keep=open_ids, now=now)


def run(
    pulse_store: store.PulseStore,
    home: Path,
    llm: Llm,
    *,
    zone: tzinfo,
    now: float,
    still_leader: Callable[[], bool],
    budget: float,
    done: dict[str, int] | None = None,
    only: Collection[int] | None = None,
) -> None:
    """Checks the promises and commitments that are due, soonest first, while the budget
    and the lease last, after the chats a Do it opened. ``only``: just these
    items' checks (``moment_due``'s), and no Do it reads."""
    done = {} if done is None else done
    if only is None:
        check_acts(
            pulse_store,
            home,
            llm,
            zone=zone,
            now=now,
            still_leader=still_leader,
            budget=budget,
            done=done,
        )
    if learning.level(pulse_store, _runtime.FOLLOWUP) == "off":
        return
    pace = learning.pace(pulse_store, _runtime.FOLLOWUP)
    skip_seen = learning.skips_seen(pulse_store, _runtime.FOLLOWUP)
    for row in pulse_store.due_followups(now):
        if only is not None and row["item_id"] not in only:
            continue
        if (
            not still_leader()
            or done.get("tokens", 0) >= budget
            or done.get("checks", 0) + done.get("failed", 0) >= _runtime.MAX_CHECKS
        ):
            return
        item = pulse_store.item(row["item_id"])
        if item is None or item["status"] != "open" or item["superseded_at"] is not None:
            pulse_store.end_followups(keep=set(), now=now, only=row["item_id"])
            continue
        if mute(pulse_store, item, row, now):
            continue
        # Waiting for its place: checked when the user gets there (or
        # leaves), with that moment; due without one, its wait is over.
        place = _runtime.waits_for_place(item) and row["decision"] == _runtime.PLACE
        moment = _runtime.followup_timing(row).get("moment") if place else None
        if place and not moment:
            expired = pulse_store.close_item(
                item["id"],
                status="expired",
                closed_by=f"pulse follow-up: never at {item['place_words']}"[:300],
            )
            pulse_store.decide_followup(
                item["id"],
                decision="expired" if expired else "closed",
                news="",
                why=_runtime._clip(f"the wait for {item['place_words']} ended", _runtime.WHY_LIMIT),
                checks=int(row["checks"]),
                next_check_at=None,
                now=now,
            )
            continue
        # A reminder held for a free slot, or news held for its time, is
        # checked again before it goes: the user may have done it meanwhile.
        held = row["decision"] in (_runtime.REMINDER_HELD, _runtime.TIMED)
        checks = int(row["checks"]) + 1
        # Only after a real check read the chat (a promise found by a backfill is read first).
        give_up = _runtime.WATCH_GIVE_UP_S if item["kind"] == WATCH else _runtime.GIVE_UP_S
        stale = not place and (
            (row["decision"] == "wait" and now - _runtime.give_up_from(item) >= give_up)
            or (held and row["news"] == _runtime.STALE_NEWS)
        )
        if stale and not held:
            last = pulse_store.get("followup_stale_at")
            if (
                isinstance(last, (int, float))
                and not isinstance(last, bool)
                and now - last < _runtime.STALE_EVERY_S
            ):
                pulse_store.decide_followup(
                    item["id"],
                    decision="wait",
                    news="",
                    why=row["why"],
                    checks=int(row["checks"]),
                    next_check_at=last + _runtime.STALE_EVERY_S,
                    now=now,
                )
                continue
        # One the user asked Pulse to bring up (pulse_asks), checked at its
        # time or after: told then. A check moved sooner (a "pulse followups
        # now") is an ordinary one, so it can't bring it up early.
        its_time = (
            bool(item.get("asked"))
            and item["kind"] == COMMITMENT
            and now >= _runtime.first_check(item) - 60.0
        )
        text = ""
        try:
            text = material(pulse_store, home, item, zone=zone, now=now, moment=moment)
            outcome, tokens = check(
                llm,
                text,
                skip_seen=skip_seen,
                kind=item["kind"],
                note=report.note(pulse_store),
                place=moment is not None,
                drawn=pulse_picks.drawn_types(home),
                asked=its_time,
            )
        except Exception as error:
            _runtime.logger.warning("conduit_push: Pulse follow-up check failed", exc_info=True)
            # A call that failed may still have been billed: count its input
            # roughly, so a failing loop still meets the daily cap.
            done["tokens"] = done.get("tokens", 0) + len(text) // 4
            failures = int(row["failures"]) + 1
            if place and failures < _runtime.MAX_FAILURES:
                # Its moment is gone: it waits for the next one.
                pulse_store.decide_followup(
                    item["id"],
                    decision=_runtime.PLACE,
                    news="",
                    why=f"the check as you got there failed ({type(error).__name__})",
                    checks=checks,
                    next_check_at=_runtime.place_wait_end(item),
                    now=now,
                    failures=failures,
                )
                done["failed"] = done.get("failed", 0) + 1
                continue
            if row["decision"] == _runtime.ASKED or failures >= _runtime.MAX_FAILURES:
                # The user was asked already, or checks keep failing: end it rather than loop.
                why = (
                    "asked if it was still wanted; the last check failed"
                    if row["decision"] == _runtime.ASKED
                    else f"{failures} checks in a row failed"
                )
                expired = pulse_store.close_item(
                    item["id"], status="expired", closed_by=f"pulse follow-up: {why}"
                )
                pulse_store.decide_followup(
                    item["id"],
                    decision="expired" if expired else "closed",
                    news="",
                    why=f"{why} ({type(error).__name__})",
                    checks=checks,
                    next_check_at=None,
                    now=now,
                    failures=failures,
                )
                done["failed"] = done.get("failed", 0) + 1
                continue
            pulse_store.decide_followup(
                item["id"],
                decision=_runtime.CHECK_FAILED,
                news="",
                why=f"the check failed ({type(error).__name__})",
                checks=checks,
                next_check_at=now + _runtime.next_wait(checks, None, pace),
                now=now,
                failures=failures,
            )
            done["failed"] = done.get("failed", 0) + 1
            continue
        done["tokens"] = done.get("tokens", 0) + tokens
        done["checks"] = done.get("checks", 0) + 1
        decision = outcome["decision"]
        # The news's pick, kept with the follow-up for its card (_told); none for no news.
        pulse_store.set_followup_pick(item["id"], pulse_picks.dumps(outcome.get("pick")))
        # News held for its time keeps the time it was held for (a check
        # saying another would hold it again), and what held it, for its Why?.
        kept = _runtime.followup_timing(row) if held else {}
        timing = {
            **kept,
            "when": kept.get("when") or outcome["when"],
            "urgent": kept.get("urgent") is True or outcome["urgent"],
            **({"moment": moment} if moment else {}),
        }
        if decision == "wait" and its_time:
            # The user asked for it at this time: it's told, in their words
            # when the check gave none.
            decision = "tell"
            outcome = {
                **outcome,
                "news": outcome["news"] or _runtime._clip(item["text"], _runtime.NEWS_LIMIT),
                "why": outcome["why"] or "you asked Pulse to bring it up now",
            }
        if item.get("asked") and "T" in str(item.get("due") or ""):
            # At the time the user gave, whatever the hours say.
            timing["urgent"] = True
        if stale and decision == "wait":
            # A week with nothing showing it happened, even in other chats
            # or the background: ask if it's still wanted.
            pulse_store.set("followup_stale_at", now)
            due = isinstance(item.get("due_at"), (int, float)) and not isinstance(
                item.get("due_at"), bool
            )
            why = (
                "still open a month after it was asked with nothing showing it happened"
                if item["kind"] == WATCH
                else f"still open a week after it was {'due' if due else 'said'} with nothing showing it happened"
            )
            _tell(
                pulse_store,
                item,
                row,
                news=_runtime.STALE_NEWS,
                why=why,
                checks=checks,
                now=now,
                timing=timing,
            )
            continue
        if decision == "tell" and item["kind"] == COMMITMENT:
            current = pulse_store.item(item["id"])
            if (
                current is None
                or current["status"] != "open"
                or current["superseded_at"] is not None
            ):
                pulse_store.end_followups(keep=set(), now=now, only=item["id"])
                continue  # closed by the user (or the chat) during the call
            _tell(
                pulse_store,
                item,
                row,
                news=outcome["news"],
                why=outcome["why"],
                checks=checks,
                now=now,
                timing=timing,
            )
            continue
        if decision == "wait" and place:
            # Not now after all (the chat says so): the next time they're there.
            pulse_store.decide_followup(
                item["id"],
                decision=_runtime.PLACE,
                news="",
                why=outcome["why"],
                checks=checks,
                next_check_at=_runtime.place_wait_end(item),
                now=now,
            )
            continue
        if decision == "wait" and row["decision"] == _runtime.ASKED:
            expired = pulse_store.close_item(
                item["id"],
                status="expired",
                closed_by="pulse follow-up: asked if still wanted, nothing since",
            )
            pulse_store.decide_followup(
                item["id"],
                decision="expired" if expired else "closed",
                news="",
                why="asked if it was still wanted; nothing happened since",
                checks=checks,
                next_check_at=None,
                now=now,
            )
            continue
        if decision in ("done", "drop") and not pulse_store.close_item(
            item["id"],
            status="done" if decision == "done" else "cancelled",
            closed_by=f"{learning.CHECKED_BY}: {outcome['why']}"[:300],
        ):
            decision = (
                "closed"  # closed by the user (or the chat) during the call: the item says so
            )
        pulse_store.decide_followup(
            item["id"],
            decision=decision,
            news=outcome["news"],
            why=outcome["why"],
            checks=checks,
            next_check_at=now + _runtime.next_wait(checks, outcome["hint"], pace)
            if decision == "wait"
            else None,
            now=now,
            timing=timing if decision == "tell" else None,
        )
