"""Schedule, build and deliver a Pulse report."""

from __future__ import annotations

import functools
import json
import secrets
import time
from pathlib import Path
from typing import Any

from . import home_chat as _home_chat
from . import pulse as _runtime
from . import pulse_candidates as candidates
from . import pulse_delivery as delivery
from . import pulse_hermes as hermes
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_quiet as quiet
from . import pulse_report as report
from . import pulse_store as store
from . import scheduler as _scheduler
from .model_access import ZONE_TTL_S, lent_route
from .push_payload import (
    _run_picks,
)


def _maybe_report(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    """Sends the report if asked for or due; True when it went. With model
    access its candidate list comes first, on a thread of its own, and a
    later tick sends what the list picked (``_send_report``)."""
    asked = pulse_store.take_request("report_requested")
    stored = pulse_store.get(_runtime.REPORT_RUN)
    run = (
        stored
        if isinstance(stored, dict) and isinstance(stored.get("id"), str) and stored["id"]
        else {}
    )
    started = run.get("started_at")
    started = (
        float(started)
        if isinstance(started, (int, float)) and not isinstance(started, bool)
        else 0.0
    )
    if run.get("state") == _runtime.RUN_WORKING and now - started < _runtime.RUN_STALE_S:
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: a report is already on its way; not sending another"
            )
        return False
    pending = run.get("state") in (_runtime.RUN_WORKING, _runtime.RUN_READY, _runtime.RUN_FAILED)
    if pending and now - started > _runtime.REPORT_WINDOW_S:
        # Too late to send, like a report long past its time.
        dropped = {**run, "state": _runtime.RUN_DROPPED}
        if pulse_store.swap(_runtime.REPORT_RUN, stored, dropped):
            stored = dropped  # so a run asked for now starts from it
        pending = False
    if pending and not asked and not run.get("asked") and _scheduler._quiet(pulse_store, home, now):
        # Pulse went quiet while a scheduled report was on its way: it doesn't
        # go. One asked for by hand still does.
        dropped = {**run, "state": _runtime.RUN_DROPPED}
        if pulse_store.swap(_runtime.REPORT_RUN, stored, dropped):
            stored = dropped
        pending = False
    if (
        not pending
        and not asked
        and (_scheduler._quiet(pulse_store, home, now) or not _report_due(pulse_store, home, now))
    ):
        return False  # a quiet day: the next scheduled one covers it
    if any(row["kind"] == _runtime.REPORT for row in pulse_store.in_flight()):
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: a report is already in flight; not sending another"
            )
        return False
    chat, problem = _home_chat.home_chat(pulse_store, home)
    _scheduler._log_problem(problem)
    if chat is None:
        if asked:
            _runtime.logger.info(
                "conduit_push: Pulse: the requested report wasn't sent; run `pulse report` again "
                "once the home chat is there"
            )
        return False
    if pending:
        return _send_report(pulse_store, home, run, chat.chat_id, now)
    if getattr(_runtime._ctx, "llm", None) is not None:
        return _start_report_run(pulse_store, home, chat.chat_id, now, stored, asked=asked)
    # A report is made from its candidate list only, which needs model access.
    skipped = {
        "id": secrets.token_hex(8),
        "state": _runtime.RUN_SKIPPED,
        "started_at": now,
        "error": "no model access",
    }
    if pulse_store.swap(_runtime.REPORT_RUN, stored, skipped):
        pulse_picks.count(pulse_store, now, ["report_skipped:no_model"])
        _runtime.logger.warning(
            "conduit_push: Pulse: no report this time; this Hermes gives plugins no model access"
        )
    return False


def _start_report_run(
    pulse_store: store.PulseStore,
    home: Path,
    chat_id: str,
    now: float,
    stored: Any,
    *,
    asked: bool = False,
) -> bool:
    """Starts the report's candidate list on a thread of its own, so a slow
    model call never holds up the loop; True when it started. A run the user
    asked for says so: it goes even if Pulse goes quiet meanwhile."""

    run = {
        "id": secrets.token_hex(8),
        "state": _runtime.RUN_WORKING,
        "started_at": now,
        "owner": _runtime._owner,
    }
    if asked:
        run["asked"] = True
    if not pulse_store.swap(_runtime.REPORT_RUN, stored, run):
        return False  # another process started one
    _runtime._report_thread = _runtime.threading.Thread(
        target=_runtime._report_run,
        args=(home, chat_id, run),
        name="conduit-pulse-report",
        daemon=True,
    )
    _runtime._report_thread.start()
    return True


def _report_run(home: Path, chat_id: str, run: dict) -> None:
    """Makes the report's candidate list and journals it (pulse_candidates);
    the tick then sends the report. A list that fails is asked for once
    more; failing again, this report is skipped (``_send_report``)."""
    pulse_store = None
    try:
        pulse_store = _runtime.open_store(home)
        now = float(run["started_at"])
        zone = report_zone(pulse_store, home, now)
        # Ratings reach the list through learning (pulse_prefs, in decide), not as text.
        gathered = report.gather(
            home,
            pulse_store,
            home_chat_id=chat_id,
            now=now,
            room=candidates.CONTEXT_BUDGET,
            extra=candidates.recent_section(pulse_store, zone, now),
            keyed=True,
            ratings=False,
            next_steps=True,
        )
        route = lent_route(home, chat_id)
        lessons = candidates.lessons_block(
            seen=learning.report_lessons(pulse_store, learning.SEEN),
            sooner=learning.report_lessons(pulse_store, learning.SOONER_LESSON),
        )
        drawn = pulse_picks.drawn_types(home)
        room, found = candidates.REPLY_TOKENS, candidates.MAX_FOUND
        for tries in range(_runtime.REPORT_LIST_TRIES):
            # The report is made from this list only (no free text to read back):
            # a list that fails is asked for once more.
            try:
                rows, tokens = candidates.ask(
                    functools.partial(
                        _runtime._memory_llm,
                        purpose="pulse report",
                        max_tokens=room,
                        route=route,
                        cut_off=candidates.CutOff,
                    ),
                    gathered,
                    nudge=learning.nudge(pulse_store),
                    note=report.note(pulse_store),
                    lessons=lessons,
                    drawn=drawn,
                    found=found,
                )
                break
            except Exception as error:
                if tries + 1 == _runtime.REPORT_LIST_TRIES:
                    raise
                if isinstance(error, candidates.CutOff):
                    # Asked the same, it overruns the same (notifier issue 947): less, with more room.
                    room, found = candidates.RETRY_REPLY_TOKENS, candidates.RETRY_FOUND
                elif not isinstance(error, candidates.BadReply):
                    # The call itself failed (a provider that refused 8,000 took 6,000); a
                    # reply short of its limit keeps its room.
                    room, found = candidates.FALLBACK_REPLY_TOKENS, candidates.RETRY_FOUND
                _runtime.logger.info(
                    "conduit_push: Pulse: the report's candidate list failed; asking once more",
                    exc_info=True,
                )
        candidates.decide(pulse_store, rows, now=now, zone=zone)
        ready = {**run, "state": _runtime.RUN_READY, "since": gathered.since, "tokens": tokens}
        if not pulse_store.finish_run(_runtime.REPORT_RUN, run, rows, ready, now=now):
            _runtime.logger.info(
                "conduit_push: Pulse: the report's candidate list took too long; that report is skipped"
            )
    except BaseException as error:
        _runtime.logger.warning(
            "conduit_push: Pulse couldn't list the report's candidates; the report is skipped this time",
            exc_info=True,
        )
        try:
            if pulse_store is not None:
                pulse_store.swap(
                    _runtime.REPORT_RUN,
                    run,
                    {**run, "state": _runtime.RUN_FAILED, "error": type(error).__name__},
                )
        except Exception:
            _runtime.logger.debug(
                "conduit_push: Pulse couldn't mark the report's candidate list failed",
                exc_info=True,
            )
        if not isinstance(error, Exception):
            raise  # an interpreter exit or the like: marked, and on its way
    finally:
        _runtime._wake.set()  # the next tick sends it now, not a whole TICK_S later


def _send_report(
    pulse_store: store.PulseStore, home: Path, run: dict, chat_id: str, now: float
) -> bool:
    """Sends the report a candidate list was started for, its picks, once
    the list is ready. A list that failed twice, or that a process that
    stopped left working, skips this report (nothing goes, and the run says
    why, for `pulse candidates`): a report is never written without its
    list. Marked sent first, so it goes once."""
    if run["state"] != _runtime.RUN_READY:
        skipped = {
            **run,
            "state": _runtime.RUN_SKIPPED,
            "error": run.get("error") or "left working",
        }
        if pulse_store.swap(_runtime.REPORT_RUN, run, skipped):
            pulse_picks.count(pulse_store, now, ["report_skipped"])
            _runtime.logger.warning(
                "conduit_push: Pulse: no report this time; its candidate list failed (%s)",
                skipped["error"],
            )
        return False
    sent = {**run, "state": _runtime.RUN_SENT}
    if not pulse_store.swap(_runtime.REPORT_RUN, run, sent):
        return False  # another process got to it
    try:
        picked = candidates.picks(pulse_store.run_candidates(run["id"]))
        since = str(run.get("since") or "")
        # The attempt's item id is the run's, so its turn finds its picks (_run_picks).
        attempt = delivery.submit(
            pulse_store,
            _runtime._sender(pulse_store),
            kind=_runtime.REPORT,
            chat_id=chat_id,
            text=lambda tag: candidates.report_text(tag, picked, since),
            item_id=run["id"],
        )
    except BaseException:
        # Nothing recorded (the store refused the attempt): back as it was, so
        # a later tick sends it. Should this write fail too, the run stays sent
        # and the next scheduled report makes a new list.
        pulse_store.swap(_runtime.REPORT_RUN, sent, run)
        raise
    if attempt.get("state") in (store.REFUSED, store.NOT_ADMITTED):
        # Hermes didn't take it: `pulse candidates` says so, and the report is
        # tried again as any report is (_report_due), from a new list.
        pulse_store.swap(
            _runtime.REPORT_RUN,
            sent,
            {**sent, "refused": attempt.get("detail") or attempt["state"]},
        )
    return True


def report_zone(pulse_store: store.PulseStore, home: Path, now: float | None = None) -> Any:
    """The report's time zone: the one set with `pulse report`, else the
    phone's (read at most hourly), else the host's."""

    if pulse_store.get("time_zone"):
        return report.zone_for(pulse_store.get("time_zone"))
    now = time.time() if now is None else now
    if _runtime._zone_cache[1] is None or now - _runtime._zone_cache[0] >= ZONE_TTL_S:
        _runtime._zone_cache = (now, report.zone_for(report.phone_zone(home)))
    return _runtime._zone_cache[1]


def _report_due(pulse_store: store.PulseStore, home: Path, now: float) -> bool:
    if not pulse_store.get("daily_report"):
        return False
    zone = report_zone(pulse_store, home, now)
    at, previous = report.last_slot(now, zone, pulse_store.get("report_time"))
    if now - at > _runtime.REPORT_WINDOW_S:
        return False
    if quiet.why(pulse_store, zone, at):
        return False  # its time fell while Pulse was quiet: skipped, not sent late once it isn't
    # Any report delivered or on its way in the second half of the gap before
    # this time, an early `pulse report` too, stands in for the scheduled one.
    if any(
        row["state"] not in (store.REFUSED, store.NOT_ADMITTED, store.FAILED)
        for row in pulse_store.attempts_since(_runtime.REPORT, at - (at - previous) / 2)
    ):
        return False
    # A report skipped in that time (its list failed, or no model access)
    # stands in for it too: the next one is the next scheduled one.
    run = pulse_store.get(_runtime.REPORT_RUN)
    started = run.get("started_at") if isinstance(run, dict) else None
    if (
        isinstance(run, dict)
        and run.get("state") == _runtime.RUN_SKIPPED
        and isinstance(started, (int, float))
        and not isinstance(started, bool)
        and started >= at - (at - previous) / 2
    ):
        return False
    tries = pulse_store.attempts_since(_runtime.REPORT, at)
    return len(tries) < _runtime.REPORT_TRIES and (
        not tries or now - tries[-1]["updated_at"] >= _runtime.REPORT_RETRY_S
    )


def _collect_ratings(pulse_store: store.PulseStore, home: Path, now: float) -> None:
    """Reads the user's ratings of recent reports back from the home chat."""

    if now - _runtime._last_ratings < _runtime.RATINGS_EVERY_S:
        return
    _runtime._last_ratings = now
    # A report split into cards is rated on them, not by typing.
    split = pulse_store.get(store.SPLIT_REPORTS)
    split = {str(attempt) for attempt in split} if isinstance(split, list) else set()
    for row in pulse_store.attempts_since(_runtime.REPORT, now - _runtime.RATINGS_DAYS * 86400):
        if row["state"] != store.DELIVERED or str(row["attempt_id"]) in split:
            continue
        picked = _run_picks(pulse_store, row)
        shown = None if picked is None else candidates.shown(picked)
        try:
            items, ratings = report.ratings_after(
                home,
                chat_id=row["session_key"],
                tag=row["tag"],
                since=row["created_at"] - delivery.SINCE_SLACK_S,
                shown=shown,
            )
        except hermes.HermesUnreadable:
            continue
        if items:
            pulse_store.set_ratings(
                row["attempt_id"], json.dumps(items), report.ratings_json(ratings)
            )


def rating_counts(pulse_store: store.PulseStore) -> dict[str, tuple[int, int]]:
    """Kind -> (rated useful, rated not), over every rated report."""
    return report.rating_counts(pulse_store)
