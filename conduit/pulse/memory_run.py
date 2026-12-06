"""Run Pulse memory workers and account for their usage."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from . import home_chat as _home_chat
from . import pulse as _runtime
from . import pulse_ahead as ahead
from . import pulse_followup as followup
from . import pulse_learning as learning
from . import pulse_memory as memory
from . import pulse_report as report
from . import pulse_store as store
from . import report_run as _report_run
from . import scheduler as _scheduler
from .model_access import lent_route


def _maybe_memory(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Starts a memory run on its own thread when one is due and none is
    running. Memory starts from the first time it runs: older chats wait
    for a backfill."""

    if _runtime._memory_thread is not None and _runtime._memory_thread.is_alive():
        return
    asked = pulse_store.take_request("memory_requested")
    if not pulse_store.get("memory"):
        return  # an ask made while memory was off doesn't fire when it's turned on
    last = pulse_store.get("memory_run_at")
    if not asked and isinstance(last, (int, float)) and now - last < _runtime.MEMORY_EVERY_S:
        return
    since = pulse_store.get("memory_since")
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        pulse_store.swap(
            "memory_since", since, now
        )  # unless `pulse memory backfill start` just set it
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _scheduler._log_problem(problem)
    if chat is None:
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: memory didn't read chats; it needs the home chat first, so its own "
                "reports aren't read as chats"
            )
        return
    pulse_store.set("memory_run_at", now)
    _runtime._memory_thread = _runtime.threading.Thread(
        target=_memory_run,
        args=(home, chat.chat_id, now, _runtime._stop),
        name="conduit-pulse-memory",
        daemon=True,
    )
    _runtime._memory_thread.start()


def memory_sources(
    pulse_store: store.PulseStore,
    home: Path,
    home_chat_id: str,
    profiles: str | None = None,
    left_out: Sequence[str] | None = None,
) -> list[tuple[str, Path, str]]:
    """What memory reads: (profile, home, home chat to leave out), this
    profile first, then the others the report reads (report.read_homes:
    every profile but the ones left out, or none; ``profiles`` and
    ``left_out`` stand in for the settings)."""
    return [("", Path(home), home_chat_id)] + [
        (name, path, report.their_home_chat(path))
        for name, path in report.read_homes(pulse_store, home, profiles, left_out)
    ]


def _memory_run(home: Path, home_chat_id: str, now: float, stopped: threading.Event) -> None:
    try:
        now = max(now, time.time())  # the thread may start a little after the tick
        pulse_store = _runtime.open_store(home)
        zone = _report_run.report_zone(pulse_store, home)
        day = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        used, cap = _spent_today(pulse_store, "memory", day)
        follow_used, follow_cap = _spent_today(pulse_store, "followup", day)
        follows = bool(pulse_store.get("followups")) and follow_used < follow_cap
        # Do it is the user's own ask: its chat is read whatever follow-ups'
        # switch or budget (at most a few reads per tap, MAX_CHECKS a run).
        acts = bool(pulse_store.due_acts(now))
        # Cards held for the morning brief are read again before it, on the
        # follow-up budget, whatever follow-ups' switch: they hold report
        # cards too, and a stale card shouldn't reach the brief either way.
        holds = follow_used < follow_cap and (
            bool(pulse_store.held_cards(1)) or bool(followup.waiting_for_moment(pulse_store))
        )
        # Likewise a card swiped away until now, about something still open
        # or found in a chat, or a whole report's: with the budget spent it comes back unread
        # rather than late.
        rests = any(followup.rest_read(card) for card in pulse_store.rested_cards(now))
        # A report item found in a chat is read again while it's new, last
        # and on what the follow-ups leave, so it never crowds out a reminder.
        founds = follow_used < follow_cap and bool(followup.found_due(pulse_store, now))
        # The look ahead (pulse_ahead): once a day before the morning brief,
        # on the follow-up budget, whatever follow-ups' switch; with the
        # budget spent, the dates due still come up, in code's words.
        looks = ahead.due(pulse_store, zone, now, asked=pulse_store.take_request(ahead.REQUESTED))
        # What waits for a place the user just got to (pulse_places): first,
        # and whatever the budget, as Do it is: they asked for it there.
        moments = followup.moment_due(pulse_store, now) if pulse_store.get("followups") else []
        if (
            used >= cap
            and not follows
            and not acts
            and not holds
            and not rests
            and not founds
            and not looks
            and not moments
        ):
            return  # `pulse status` says so
        # Read once, with the sources: a backfill this run finishes counts
        # for the profiles the run read, whatever the setting says by then.
        profiles, left_out = pulse_store.get("report_profiles"), pulse_store.excluded_profiles()
        sources = memory_sources(pulse_store, home, home_chat_id, profiles, left_out)
        route = lent_route(home, home_chat_id)

        def ask(
            instructions: str, text: str, purpose: str = "pulse memory", schema: dict | None = None
        ) -> tuple[Any, int]:
            return _runtime._memory_llm(
                instructions, text, purpose=purpose, route=route, schema=schema
            )

        done: dict[str, int] = {}
        checked: dict[str, int] = {}
        acted: dict[str, int] = {}
        found: dict[str, int] = {}
        looked: dict[str, int] = {}
        placed: dict[str, int] = {}
        try:
            if moments:
                try:
                    followup.run(
                        pulse_store,
                        home,
                        functools.partial(ask, purpose="pulse follow-up"),
                        zone=zone,
                        now=max(now, time.time()),
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=float("inf"),
                        done=placed,
                        only=moments,
                    )
                except Exception:
                    _runtime.logger.warning(
                        "conduit_push: Pulse checks for a place failed", exc_info=True
                    )
                finally:
                    follow_used += placed.get("tokens", 0)
                    _count_checks(pulse_store, placed)
                _runtime.wake()  # what they decided to tell goes now, not at the next tick
            try:
                if used < cap:
                    memory.run(
                        pulse_store,
                        sources,
                        ask,
                        zone=zone,
                        now=now,
                        reads="all" if profiles == "all" else "this",
                        left_out=left_out,
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=cap - used,
                        done=done,
                    )
            except Exception:
                _runtime.logger.warning("conduit_push: Pulse memory run failed", exc_info=True)
            if used < cap and memory.inbox_on(pulse_store):
                # The Shortcuts inbox's deadlines, after the chats, on what
                # they leave of memory's budget.
                try:
                    memory.read_inbox(
                        pulse_store,
                        home,
                        ask,
                        zone=zone,
                        now=max(now, time.time()),
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=cap - used,
                        done=done,
                    )
                except Exception:
                    _runtime.logger.warning(
                        "conduit_push: Pulse memory couldn't read the inbox", exc_info=True
                    )
            if acts:
                try:
                    followup.check_acts(
                        pulse_store,
                        home,
                        functools.partial(ask, purpose="pulse follow-up"),
                        zone=zone,
                        now=max(now, time.time()),
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=float("inf"),
                        done=acted,
                    )
                finally:
                    _count_checks(
                        pulse_store, acted
                    )  # in the totals, not the follow-up day's budget
            if looks:
                # Before the held checks: its cards count as just read, and
                # the checks after it spend what it leaves of the budget.
                try:
                    ahead.run(
                        pulse_store,
                        home,
                        functools.partial(ask, purpose="pulse look ahead"),
                        zone=zone,
                        now=max(now, time.time()),
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=follow_cap - follow_used,
                        done=looked,
                    )
                except Exception:
                    _runtime.logger.warning("conduit_push: Pulse look ahead failed", exc_info=True)
                finally:
                    follow_used += looked.get("tokens", 0)
                    _count_checks(pulse_store, looked)  # in the totals, as the held checks are
            if holds or rests:
                try:
                    if holds:
                        followup.check_held(
                            pulse_store,
                            home,
                            functools.partial(ask, purpose="pulse follow-up"),
                            zone=zone,
                            now=max(now, time.time()),
                            still_leader=lambda: (
                                not stopped.is_set() and _runtime._leads(pulse_store)
                            ),
                            budget=follow_cap - follow_used,
                            done=checked,
                        )
                    if rests:
                        followup.check_rested(
                            pulse_store,
                            home,
                            functools.partial(ask, purpose="pulse follow-up"),
                            zone=zone,
                            now=max(now, time.time()),
                            still_leader=lambda: (
                                not stopped.is_set() and _runtime._leads(pulse_store)
                            ),
                            budget=follow_cap - follow_used,
                            done=checked,
                        )
                except Exception:
                    _runtime.logger.warning(
                        "conduit_push: Pulse held or rested card checks failed", exc_info=True
                    )
                finally:
                    if not follows:
                        _count_checks(
                            pulse_store, checked
                        )  # else the follow-up run counts them with its own
            if follows:
                # After memory, so a promise it just read is scheduled now.
                now = max(now, time.time())
                # Memory expires week-old items as it reads; on a day it
                # doesn't, they still mustn't be reminded of.
                pulse_store.expire_items(due_before=now - memory.EXPIRE_S, now=now)
                followup.schedule(pulse_store, now)
                followup.check_all_now(pulse_store, now)
                followup.check_watches_now(pulse_store, now)
                try:
                    followup.run(
                        pulse_store,
                        home,
                        functools.partial(ask, purpose="pulse follow-up"),
                        zone=zone,
                        now=now,
                        still_leader=lambda: (
                            not stopped.is_set()
                            and _runtime._leads(pulse_store)
                            and bool(pulse_store.get("followups"))
                        ),
                        budget=follow_cap - follow_used,
                        done=checked,
                    )
                finally:
                    _count_checks(pulse_store, checked)
            if founds:
                try:
                    followup.check_found(
                        pulse_store,
                        home,
                        functools.partial(ask, purpose="pulse follow-up"),
                        zone=zone,
                        now=max(now, time.time()),
                        still_leader=lambda: not stopped.is_set() and _runtime._leads(pulse_store),
                        budget=follow_cap - follow_used - checked.get("tokens", 0),
                        done=found,
                    )
                except Exception:
                    _runtime.logger.warning(
                        "conduit_push: Pulse found card checks failed", exc_info=True
                    )
                finally:
                    _count_checks(
                        pulse_store, found
                    )  # counted apart: MAX_CHECKS is the follow-ups' own
                    checked["tokens"] = checked.get("tokens", 0) + found.get("tokens", 0)
        finally:
            # A run stopped by an unreadable state.db still spent its tokens.
            if done.get("tokens"):
                pulse_store.set("memory_today", {"day": day, "tokens": used + done["tokens"]})
            if checked.get("tokens") or looked.get("tokens") or placed.get("tokens"):
                # follow_used holds the look ahead's and the place checks' by now.
                pulse_store.set(
                    "followup_today", {"day": day, "tokens": follow_used + checked.get("tokens", 0)}
                )
            if done.get("chunks") or done.get("failed") or done.get("tokens"):
                usage = pulse_store.get("memory_usage")
                usage = usage if isinstance(usage, dict) else {}
                pulse_store.set(
                    "memory_usage",
                    {
                        key: int(usage.get(key, 0) or 0) + done.get(key, 0)
                        for key in ("chunks", "tokens", "failed", "skipped")
                    },
                )
    except Exception:
        _runtime.logger.warning("conduit_push: Pulse memory run failed", exc_info=True)


def _count_checks(pulse_store: store.PulseStore, checked: dict[str, int]) -> None:
    if checked.get("checks") or checked.get("failed"):
        usage = pulse_store.get("followup_usage")
        usage = usage if isinstance(usage, dict) else {}
        pulse_store.set(
            "followup_usage",
            {
                key: int(usage.get(key, 0) or 0) + checked.get(key, 0)
                for key in ("checks", "tokens", "failed")
            },
        )


def _spent_today(pulse_store: store.PulseStore, name: str, day: str) -> tuple[int, int]:
    """Tokens ``name`` ("memory" or "followup") used on ``day``, and its daily cap."""
    today = pulse_store.get(f"{name}_today")
    try:
        used = (
            int(today.get("tokens", 0) or 0)
            if isinstance(today, dict) and today.get("day") == day
            else 0
        )
    except (TypeError, ValueError):
        used = 0
    cap = pulse_store.get(f"{name}_daily_tokens")
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 1:
        cap = (
            learning.nudging(pulse_store)["followup_tokens"]
            if name == "followup"
            else store.DEFAULTS[f"{name}_daily_tokens"]
        )
    return used, int(cap)
