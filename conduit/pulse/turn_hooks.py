"""Recognize Pulse turns and apply the right tool and push policy."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ... import stamps  # ty: ignore[import-not-found]
from . import pulse as _runtime
from . import pulse_brief as brief
from . import pulse_delivery as delivery
from . import pulse_followup as followup
from . import pulse_hermes as hermes
from . import pulse_ledger as ledger
from . import pulse_places as places
from . import pulse_proposals as proposals
from . import pulse_report as report
from . import pulse_store as store
from . import pulse_tools as tools


def pre_llm_call(session_id: str, turn_id: Any, user_message: Any) -> str | None:
    """The hidden note for a Pulse turn, or None for any other turn. The
    tag must be one this profile's store sent, so a user typing something
    that looks like one gets nothing."""
    _note_started(session_id, turn_id)
    if not isinstance(user_message, str) or "Pulse" not in user_message:
        return None
    home = _runtime.get_hermes_home()
    if not (Path(home) / store.DB_NAME).exists():
        return None
    pulse_store = _runtime.open_store(home)
    for row in pulse_store.in_flight():
        # The whole injected text, not just its tag: a user quoting a tag
        # doesn't make their turn Pulse's (that would only take their tools).
        if row["text"] in user_message:
            _runtime._mark_turn(session_id, turn_id, row["tag"])
            if row["state"] != store.RUNNING:
                pulse_store.update_attempt(
                    row["attempt_id"],
                    state=store.RUNNING,
                    turn_id=turn_id if isinstance(turn_id, str) else "",
                )
            return turn_note(pulse_store, row)
    return None


def turn_note(pulse_store: store.PulseStore, row: dict) -> str:
    """The hidden note for a Pulse attempt's turn: with look_first on, a
    report, follow-up, brief or held pick may look things up first
    (pulse_tools)."""
    kind = row["kind"]
    if kind not in (_runtime.REPORT, _runtime.FOLLOWUP, _runtime.BRIEF, _runtime.MOMENT):
        return _runtime.PROBE_NOTE
    if not _runtime.looks_first(pulse_store):
        return {
            _runtime.REPORT: report.REPORT_NOTE,
            _runtime.FOLLOWUP: followup.NOTE,
            _runtime.BRIEF: brief.NOTE,
            _runtime.MOMENT: places.PICK_NOTE,
        }[kind]
    note = {
        _runtime.REPORT: report.REPORT_LOOK_NOTE,
        _runtime.FOLLOWUP: followup.LOOK_NOTE,
        _runtime.BRIEF: brief.LOOK_NOTE,
        _runtime.MOMENT: places.PICK_LOOK_NOTE,
    }[kind]
    return f"{note} {tools.look_note(_tool_turn(pulse_store, row))}"


def looks_first(pulse_store: store.PulseStore) -> bool:
    """Whether Pulse's turns may look things up first (`pulse look on|off`,
    PUT /pulse's "look_first"): on unless set to False."""
    return pulse_store.get(store.LOOK_SETTING) is not False


def _tool_turn(
    pulse_store: store.PulseStore, row: dict, calls: int = 0, today: dict[str, int] | None = None
) -> tools.Turn:
    """What pulse_tools needs to know about an attempt's turn: its kind, for
    a follow-up the kind of its item, and whether it may read where the
    user is (pulse_places.reads)."""
    item_kind = ""
    if row["kind"] == _runtime.FOLLOWUP:
        _, _, number = str(row["item_id"] or "").rpartition("-f")
        item = pulse_store.item(int(number)) if number.isdigit() else None
        item_kind = item["kind"] if item else ""
    return tools.Turn(
        row["kind"],
        item_kind,
        calls,
        today or {},
        places.reads(pulse_store, time.time(), _runtime.get_hermes_home()),
    )


def is_pulse_turn(session_id: str, turn_id: Any) -> bool:
    if not isinstance(turn_id, str) or not turn_id:
        return False
    with _runtime._turns_lock:
        return (session_id, turn_id) in _runtime._turns


def _turn_attempt(session_id: str, turn_id: Any) -> dict | None:
    """The attempt a Pulse turn is (None when it isn't one, or its store
    can't be read)."""
    if not is_pulse_turn(session_id, turn_id):
        return None
    with _runtime._turns_lock:
        tag = _runtime._turns.get((session_id, turn_id))
    try:
        return _runtime.open_store().attempt_by_tag(tag) if tag else None
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse couldn't read the turn's attempt", exc_info=True)
        return None


def pre_tool_call(
    session_id: str, turn_id: Any, tool_name: Any = None, args: Any = None
) -> dict[str, str] | None:
    """Default deny on Pulse turns (proactivity.md 7.6): a Pulse turn may make
    the look-ups pulse_tools allows, with look_first on, and nothing else. A
    turn in the home chat while a Pulse attempt is in flight there is held to
    Pulse's rules even when it wasn't recognised (the note hook failed, Hermes
    gave no turn id), with no tools at all. Never returns Hermes's "approve",
    so YOLO or an "always" rule can't widen it. Raises when it can't decide
    for a Pulse turn: Hermes then blocks the call."""
    if not is_pulse_turn(session_id, turn_id):
        return (
            {"action": "block", "message": _runtime.HELD_MESSAGE}
            if _held_home_turn(session_id, turn_id)
            else None
        )
    attempt = _turn_attempt(session_id, turn_id)
    if attempt is None:
        return {"action": "block", "message": _runtime.BLOCK_MESSAGE}
    pulse_store = _runtime.open_store()
    if not _runtime.looks_first(pulse_store):
        return {"action": "block", "message": _runtime.BLOCK_MESSAGE}
    key = (session_id, turn_id)
    with _runtime._looks_lock:  # parallel calls in one turn count one at a time
        now = time.time()  # one day for what's read and what's written back
        today = looks_today(pulse_store, now)
        verdict = tools.check(
            tool_name, args, _tool_turn(pulse_store, attempt, _runtime._looks.get(key, 0), today)
        )
        if verdict.allowed and verdict.labels:
            _runtime._looks[key] = _runtime._looks.get(key, 0) + len(verdict.labels)
            while len(_runtime._looks) > _runtime.MAX_TURNS:
                _runtime._looks.pop(next(iter(_runtime._looks)))
            for label in verdict.labels:
                today[label] = today.get(label, 0) + 1
            pulse_store.set(_runtime.LOOK_COUNTS, {"day": _utc_day(now), "counts": today})
            pulse_store.note_looked(attempt["attempt_id"], verdict.labels)
    if verdict.propose:
        # A calendar add never runs: it's kept as a suggestion with an Add
        # button. Not a look-up, so outside the lock: its caps are counted
        # where it's kept.
        return {
            "action": "block",
            "message": proposals.propose(
                pulse_store,
                attempt,
                args,
                profile=proposals.profile_name(Path(_runtime.get_hermes_home())),
                now=now,
            ),
        }
    if not verdict.allowed:
        return {"action": "block", "message": verdict.message}
    return None


def _utc_day(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))


def looks_today(pulse_store: store.PulseStore, now: float | None = None) -> dict[str, int]:
    """Today's look-ups by label (UTC days), for pulse_tools.DAILY and
    `pulse look`."""
    stored = pulse_store.get(_runtime.LOOK_COUNTS)
    if (
        not isinstance(stored, dict)
        or stored.get("day") != _utc_day(now)
        or not isinstance(stored.get("counts"), dict)
    ):
        return {}
    return {
        label: count
        for label, count in stored["counts"].items()
        if label in tools.LABELS and isinstance(count, int) and not isinstance(count, bool)
    }


def _in_flight_here(session_id: str) -> list[float] | None:
    """When each Pulse attempt in flight in this chat (or what compression
    made of it; every chat for an empty ``session_id``) was made: [] for
    none, or no Pulse store; None when Pulse's store or Hermes's state.db
    can't be read. An attempt whose turn Pulse saw end counts as done, and
    so does one older than the loop lets an attempt run (delivery.STUCK_S),
    which it counts failed: no process may be running the loop to say so.
    Read without opening the store for writing, as this runs for every call
    in every chat while Pulse has a store."""

    home = _runtime.get_hermes_home()
    path = Path(home) / store.DB_NAME
    if not path.exists():
        return []
    # Nothing in flight when the store was last read, and it hasn't changed
    # since: still nothing (notifier issue 960). Starting an attempt writes it.
    stamp = stamps.sqlite_store(path)
    if stamp is not None and _runtime._nothing_in_flight.get(str(path)) == stamp:
        return []
    now = time.time()
    try:
        made: dict[str, float] = {}
        attempts = store.in_flight_attempts(path)
        if not attempts and stamp is not None:
            with _runtime._nothing_in_flight_lock:
                _runtime._nothing_in_flight[str(path)] = stamp
                while len(_runtime._nothing_in_flight) > 64:
                    _runtime._nothing_in_flight.pop(next(iter(_runtime._nothing_in_flight)))
        for key, created_at, detail in attempts:
            if key and detail != delivery.ENDED and now - created_at < delivery.STUCK_S:
                made[key] = min(created_at, made.get(key, created_at))
        chains = {key: hermes.chain_ids(Path(home), key) for key in made}
    except Exception:
        _runtime.logger.debug(
            "conduit_push: Pulse couldn't tell whether a turn is in its chat", exc_info=True
        )
        return None
    if chains:
        _runtime._known_home = set().union(*chains.values())
    return [made[key] for key, chain in chains.items() if not session_id or session_id in chain]


def _held_home_turn(session_id: str, turn_id: Any) -> bool:
    """Whether a turn Pulse didn't recognise is held to Pulse's rules (7.6,
    item 1): it's in a chat where a Pulse attempt is in flight
    (``_in_flight_here``), and it didn't start before the attempt was made,
    so it may be Pulse's own (the note hook failed, Hermes gave no turn id,
    or the injected text didn't match). When Pulse's store or Hermes's
    state.db can't be read, the chats last known to be home chats are held,
    and every other chat is left alone."""
    times = _runtime._in_flight_here(session_id)
    if times is None:
        return not session_id or session_id in _runtime._known_home
    if not times:
        return False
    with _runtime._turns_lock:
        started = _runtime._started.get((session_id, turn_id)) if isinstance(turn_id, str) else None
    return started is None or started >= min(times)


def home_chat_busy(session_id: str) -> bool:
    """Whether a Pulse attempt is in flight in this chat (``_in_flight_here``):
    the phone tools refuse changes asked for from it then, so nothing Pulse's
    turn calls changes the phone, even past this hook (pulse_proposals). As
    for a held turn, unreadable stores hold the chats known to be Pulse's."""
    times = _runtime._in_flight_here(session_id)
    if times is None:
        return not session_id or session_id in _runtime._known_home
    return bool(times)


def note_started(session_id: str, turn_id: Any) -> None:
    """When a turn of ``session_id`` started, for one whose note pre_llm_call
    doesn't ask for (a fork of the chat, forks.py)."""
    _note_started(session_id, turn_id)


def _note_started(session_id: str, turn_id: Any) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    with _runtime._turns_lock:
        _runtime._started.setdefault((session_id, turn_id), time.time())
        while len(_runtime._started) > _runtime.MAX_STARTED:
            _runtime._started.pop(next(iter(_runtime._started)))


def turn_ended(session_id: str, turn_id: Any) -> None:
    """A turn ended (every turn's end comes here): when it started is
    forgotten, so a turn id Hermes uses again starts afresh. A Pulse turn's
    end is noted on its attempt (a reply row should follow at once), and the
    loop reconciles now instead of at its next tick."""
    if isinstance(turn_id, str):
        with _runtime._turns_lock:
            _runtime._started.pop((session_id, turn_id), None)
    if not is_pulse_turn(session_id, turn_id):
        return
    with _runtime._turns_lock:
        tag = _runtime._turns.get((session_id, turn_id))
    if tag:
        pulse_store = _runtime.open_store()
        row = pulse_store.attempt_by_tag(tag)
        if row is not None and row["state"] in store.IN_FLIGHT:
            pulse_store.update_attempt(row["attempt_id"], detail=delivery.ENDED)
    _runtime._wake.set()


def post_tool_call(**kwargs: Any) -> None:
    """The outcome ledger's row for one tool call, in any session, while
    Pulse is on (pulse_ledger)."""
    ledger.record(
        _runtime.get_hermes_home(),
        **{
            key: kwargs.get(key)
            for key in (
                "tool_name",
                "args",
                "result",
                "session_id",
                "turn_id",
                "task_id",
                "tool_call_id",
                "status",
                "error_type",
                "error_message",
            )
        },
        duration_ms=kwargs.get("duration_ms") or 0,
    )
