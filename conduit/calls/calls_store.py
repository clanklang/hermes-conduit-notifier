"""Hermes calls you (#449): this profile's call settings and job watches.

A watch says "call the user when this job ends". Conduit registers one as
soon as the user asks a Live Voice call for it ("call me when it's done"),
keyed to the job's own Hermes session ids (runtime and stored), never to the
voice conversation. The agent's turn-end hooks fire it: the first turn end of
any of its sessions consumes it, under the file lock, so a replayed hook finds
nothing and the user is called at most once per watch.

While the call is still going the watch is held: Conduit renews a short hold
during the call and releases it at hang-up. A job that ends while held is
told in the call itself (Conduit then removes the watch), or, when the call
ends without that, at release (Conduit tells the user itself) or once the
hold runs out because the phone went away (the hooks' delivery calls then).
So the call never depends on the phone reaching the host after hanging up.

Hermes can also ask for a call itself (the ``conduit_call_user`` tool): a
watch on the asking session that calls when its turn ends, with the reason
Hermes gave. With "approval, question and failure calls" on, a request for
the user's approval or answer that goes unanswered for a minute calls too
(an alert: a watch that is already due), and so does a failed turn.

While the user is in a Live Voice call (Conduit renews a presence hold, and
so does the host while it relays an Apple Watch call), nothing rings: a call
that would go out then sends the usual push instead, and the call tool says
so at once.

A call the user declines, or that goes unanswered, comes back from Conduit
as an outcome on the call's sessions; the next turn of one of them takes it,
so Hermes hears it once (``calls.outcome_note``).

While an alert can call, what Hermes waits on is kept too: a question
batch's choices, or an approval's command and description. A call answered
on the Apple Watch, with no chat open, reads them from here and leaves the
user's spoken answer, which the agent's process passes on to the waiting
clarify loop or approval (``answer_waiting``, ``take_answers``,
``take_approval``).

State lives in the profile's ``conduit-calls.json`` beside the pairing state,
so watches survive gateway and dashboard restarts. The hooks (agent process)
and the dashboard routes (dashboard process) both use this module, so it
imports nothing outside the calls store's own modules.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from .alert_store import AlertStore
from .answer_match import ASKS_FIRST_LEAD as ASKS_FIRST_LEAD
from .answer_match import RECOMMENDED_LABEL as RECOMMENDED_LABEL
from .answer_match import SKIPPED_ANSWER as SKIPPED_ANSWER
from .answer_match import is_skip as is_skip
from .answer_match import map_answer as map_answer
from .answer_match import names_one_choice as names_one_choice
from .answer_store import AnswerStore
from .approval_store import ApprovalStore
from .ring_store import RingStore
from .skip_words import SKIP_MAX_WORDS as SKIP_MAX_WORDS
from .store_file import StoreFile
from .store_inputs import _clip as _clip
from .store_inputs import _place_ids as _place_ids
from .store_inputs import _reason as _reason
from .store_inputs import _rules as _rules
from .store_inputs import _seconds as _seconds
from .store_inputs import _session_ids as _session_ids
from .store_inputs import _session_key as _session_key
from .store_inputs import _title as _title
from .store_limits import _WATCH_ID as _WATCH_ID
from .store_limits import ALERT_DELAY_S as ALERT_DELAY_S
from .store_limits import ALERT_KINDS as ALERT_KINDS
from .store_limits import APPROVAL_CHOICES as APPROVAL_CHOICES
from .store_limits import APPROVAL_DELIVERY_WAIT_S as APPROVAL_DELIVERY_WAIT_S
from .store_limits import BOOL_SETTINGS as BOOL_SETTINGS
from .store_limits import CALL_KINDS as CALL_KINDS
from .store_limits import CALL_OUTCOMES as CALL_OUTCOMES
from .store_limits import CARD_MAX_CHOICES as CARD_MAX_CHOICES
from .store_limits import COMPUTER_KNOWN_S as COMPUTER_KNOWN_S
from .store_limits import COMPUTER_LISTENS_S as COMPUTER_LISTENS_S
from .store_limits import COMPUTER_NOTE_EVERY_S as COMPUTER_NOTE_EVERY_S
from .store_limits import DAY_S as DAY_S
from .store_limits import DEFAULT_SETTINGS as DEFAULT_SETTINGS
from .store_limits import DELIVERY_STATES as DELIVERY_STATES
from .store_limits import DELIVERY_TTL_S as DELIVERY_TTL_S
from .store_limits import FILE_NAME as FILE_NAME
from .store_limits import FOLLOWED_TTL_S as FOLLOWED_TTL_S
from .store_limits import HOUR_S as HOUR_S
from .store_limits import INT_BOUNDS as INT_BOUNDS
from .store_limits import MAX_AVOID_PLACES as MAX_AVOID_PLACES
from .store_limits import MAX_DELIVERED as MAX_DELIVERED
from .store_limits import MAX_HISTORY as MAX_HISTORY
from .store_limits import MAX_HOLD_S as MAX_HOLD_S
from .store_limits import MAX_OUTCOMES as MAX_OUTCOMES
from .store_limits import MAX_REASON_CHARS as MAX_REASON_CHARS
from .store_limits import MAX_RECENT_ENDS as MAX_RECENT_ENDS
from .store_limits import MAX_RINGS as MAX_RINGS
from .store_limits import MAX_RULES_CHARS as MAX_RULES_CHARS
from .store_limits import MAX_SEEDED as MAX_SEEDED
from .store_limits import MAX_TITLE_CHARS as MAX_TITLE_CHARS
from .store_limits import MAX_TOLD as MAX_TOLD
from .store_limits import MAX_WAITING as MAX_WAITING
from .store_limits import MAX_WAITING_ANSWER_CHARS as MAX_WAITING_ANSWER_CHARS
from .store_limits import MAX_WAITING_CHOICE_CHARS as MAX_WAITING_CHOICE_CHARS
from .store_limits import MAX_WAITING_CHOICES as MAX_WAITING_CHOICES
from .store_limits import MAX_WAITING_COMMAND_CHARS as MAX_WAITING_COMMAND_CHARS
from .store_limits import MAX_WAITING_KEPT_ANSWER_CHARS as MAX_WAITING_KEPT_ANSWER_CHARS
from .store_limits import MAX_WAITING_QUESTIONS as MAX_WAITING_QUESTIONS
from .store_limits import MAX_WAITING_SUMMARY_CHARS as MAX_WAITING_SUMMARY_CHARS
from .store_limits import MAX_WAITING_TEXT_CHARS as MAX_WAITING_TEXT_CHARS
from .store_limits import MAX_WAITING_TITLE_CHARS as MAX_WAITING_TITLE_CHARS
from .store_limits import MAX_WATCH_SESSIONS as MAX_WATCH_SESSIONS
from .store_limits import MAX_WATCHES as MAX_WATCHES
from .store_limits import NOT_READY_KEPT as NOT_READY_KEPT
from .store_limits import ORIGINS as ORIGINS
from .store_limits import OUTCOME_TTL_S as OUTCOME_TTL_S
from .store_limits import OUTCOMES as OUTCOMES
from .store_limits import RECENT_END_TTL_S as RECENT_END_TTL_S
from .store_limits import RING_ANSWER_WINDOW_S as RING_ANSWER_WINDOW_S
from .store_limits import RING_KINDS as RING_KINDS
from .store_limits import RING_STATES as RING_STATES
from .store_limits import RING_TTL_S as RING_TTL_S
from .store_limits import SESSION_KEY_MAX_BYTES as SESSION_KEY_MAX_BYTES
from .store_limits import VERSION as VERSION
from .store_limits import WAITING_TTL_S as WAITING_TTL_S
from .store_limits import WATCH_TTL_S as WATCH_TTL_S
from .store_state import _decide as _decide
from .store_state import _encoded as _encoded
from .store_state import _exclusive as _exclusive
from .store_state import _in_call as _in_call
from .store_state import _new_watch as _new_watch
from .store_state import _normalized as _normalized
from .store_state import _ring_sessions as _ring_sessions
from .waiting_entries import _answered_outside as _answered_outside
from .waiting_entries import _calls_wait as _calls_wait
from .waiting_entries import _capped_waiting as _capped_waiting
from .waiting_entries import _card_choices as _card_choices
from .waiting_entries import _card_labels as _card_labels
from .waiting_entries import _complete as _complete
from .waiting_entries import _listed_waiting as _listed_waiting
from .waiting_entries import _public_question as _public_question
from .waiting_entries import _public_waiting as _public_waiting
from .waiting_entries import _waiting_decision as _waiting_decision
from .waiting_entries import _waiting_entry as _waiting_entry
from .waiting_entries import _waiting_text as _waiting_text
from .waiting_store import WaitingStore

# answers_ready's "not yet" per (file, batch), kept while the file is unchanged.
_not_ready: dict[tuple[str, str], tuple[int, int, int, int]] = {}
_not_ready_lock = threading.Lock()
# A file written this recently could be written again within the same
# timestamp tick, unseen by a stat (git's "racy" files): never trusted.
SETTLED_NS = 2_000_000_000


def _settled_signature(path: Path) -> tuple[int, int, int, int] | None:
    """The file as a stat sees it, once it is old enough that any later write
    shows up as a change; None while it is missing or just written. Every
    writer replaces the file whole (_save), so a write always changes this."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if time.time_ns() - stat.st_mtime_ns < SETTLED_NS:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


class CallStore(WaitingStore, AnswerStore, ApprovalStore, AlertStore, RingStore, StoreFile):
    def update_settings(self, changes: Any) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise ValueError("settings must be an object")
        kept = dict(changes)
        for key, value in changes.items():
            if key in BOOL_SETTINGS:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be true or false")
            elif key in INT_BOUNDS:
                low, high = INT_BOUNDS[key]
                if (
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or not low <= value <= high
                ):
                    raise ValueError(f"{key} must be a whole number from {low} to {high}")
            elif key == "rules":
                rules = _rules(value)
                if rules is None:
                    raise ValueError(f"rules must be text of up to {MAX_RULES_CHARS} characters")
                kept[key] = rules
            elif key == "avoid_places":
                places = _place_ids(value)
                if places is None:
                    raise ValueError(
                        f"avoid_places must be a list of up to {MAX_AVOID_PLACES} place ids"
                    )
                kept[key] = places
            else:
                raise ValueError(f"unknown setting {key}")
        with self._locked() as state:
            state["settings"].update(kept)
            return dict(state["settings"])

    def add_watch(
        self, session_ids: Any, title: Any, hold_s: Any = 0, ended_within_s: Any = None
    ) -> dict[str, Any]:
        """Watches a job, held for ``hold_s`` seconds while the user's call
        goes on. ``{"status": "watching", "id"}``, or ``{"status": "ended",
        "outcome"}`` when one of the job's sessions ended within the last
        ``ended_within_s`` seconds (how long ago the job's request went out,
        on the phone's clock, so an earlier turn of the same chat never
        counts): no watch is kept and the caller tells the user itself. An
        interrupted turn doesn't count: during a call that is the call putting
        a correction into the job, which goes on in a new turn. Raises ValueError("calls_off") unless calls and "call when I ask" are
        on."""
        ids = _session_ids(session_ids)
        clean_title = _title(title)
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        within = (
            None
            if ended_within_s is None
            else _seconds(ended_within_s, "ended_within_s", RECENT_END_TTL_S)
        )
        with self._locked() as state:
            settings = state["settings"]
            if not settings["enabled"] or not settings["when_asked"]:
                raise ValueError("calls_off")
            now = self.clock()
            if within is not None:
                for end in state["ends"]:
                    if (
                        end["session_id"] in ids
                        and end["outcome"] != "stopped"
                        and now - end["at"] <= within
                    ):
                        return {"status": "ended", "outcome": end["outcome"]}
            # A retried request (the first answer lost) gets the same watch,
            # never a second one that would call again.
            for watch in state["watches"]:
                if watch["origin"] != "alert" and set(watch["session_ids"]).issubset(ids):
                    watch["session_ids"] = ids
                    # A watch Hermes set on its own becomes the user's: their
                    # request calls even with "Hermes decides" off.
                    watch["origin"] = "conduit"
                    watch["asked"] = True
                    if not watch["title"]:
                        watch["title"] = clean_title
                    if hold:
                        watch["hold_until"] = max(watch["hold_until"], now + hold)
                    return {"status": "watching", "id": watch["id"]}
            if len(state["watches"]) >= MAX_WATCHES:
                raise ValueError("too_many")
            watch = _new_watch(ids, now, title=clean_title, hold_until=now + hold if hold else 0.0)
            state["watches"].append(watch)
            return {"status": "watching", "id": watch["id"]}

    def add_tool_watch(self, session_id: Any, reason: Any, asked: bool) -> dict[str, Any]:
        """Hermes asked to call the user when this turn of ``session_id``
        ends (``asked``: because the user asked it to). ``{"status":
        "watching", "id"}``; a session already watched keeps its watch,
        taking the reason if it had none. Raises ValueError("calls_off") when
        calls, or this kind of call, are off, or ("too_many")."""
        ids = _session_ids([session_id])
        clean_reason = _reason(reason)
        with self._locked() as state:
            settings = state["settings"]
            if not settings["enabled"] or not settings["when_asked" if asked else "decides"]:
                raise ValueError("calls_off")
            now = self.clock()
            for watch in state["watches"]:
                if watch["origin"] != "alert" and ids[0] in watch["session_ids"]:
                    if not watch["reason"]:
                        watch["reason"] = clean_reason
                    watch["asked"] = watch["asked"] or asked
                    return {"status": "watching", "id": watch["id"]}
            if len(state["watches"]) >= MAX_WATCHES:
                raise ValueError("too_many")
            watch = _new_watch(ids, now, origin="tool", reason=clean_reason, asked=asked)
            state["watches"].append(watch)
            return {"status": "watching", "id": watch["id"]}

    def set_presence(self, hold_s: Any) -> dict[str, Any]:
        """The user is in a Live Voice call for ``hold_s`` more seconds
        (Conduit renews it during the call), or not (0, at hang-up): nothing
        rings meanwhile."""
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        if not hold and not self.path.exists():
            return {"status": "away"}
        with self._locked() as state:
            state["presence_until"] = self.clock() + hold if hold else 0.0
            if hold:
                # A call starting on any device answers the rings of the last
                # RING_ANSWER_WINDOW_S (below): a computer still ringing stops,
                # and a decline or miss another device reported (or reports
                # later) for one of them isn't heard, since the user took it.
                now = self.clock()
                recent = [
                    ring for ring in state["rings"] if now - ring["at"] < RING_ANSWER_WINDOW_S
                ]
                # The rings still ringing, and the newest one even if a device
                # declined it (the iPhone answered what the computer declined);
                # an older declined one stays declined: the user turned that
                # call down and took a later one.
                # Newest of them all, answered ones included: a renewal once
                # the newer ring was answered leaves the older decline alone.
                answered = {ring["id"] for ring in recent if ring["state"] == "ringing"}
                newest = max(recent, key=lambda ring: ring["at"]) if recent else None
                if newest is not None and newest["state"] != "answered":
                    answered.add(newest["id"])
                for ring in state["rings"]:
                    if ring["id"] in answered:
                        ring["state"], ring["changed"] = "answered", now
                if answered:
                    state["outcomes"] = [
                        entry for entry in state["outcomes"] if entry["id"] not in answered
                    ]
            return {"status": "present" if hold else "away"}

    def in_call(self) -> bool:
        """Whether the user is talking to Hermes right now (a call's presence,
        or a watch Conduit holds through the call it was asked for in), so a
        call would not ring (``_decide``'s "busy")."""
        state = self._load()
        now = self.clock()
        return state["presence_until"] > now or _in_call(state, now)

    def hold(self, watch_id: Any, hold_s: Any) -> dict[str, Any]:
        """Renews a watch's hold for ``hold_s`` seconds while the call goes
        on, or releases it with 0 at hang-up. Releasing a watch whose job
        ended during the hold answers ``{"status": "ended", "outcome"}`` and
        consumes it: the caller tells the user itself. Otherwise
        ``{"status": "watching"}``, or ``{"status": "gone"}`` for a watch that
        no longer exists (fired, removed or expired)."""
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        if not isinstance(watch_id, str) or not watch_id or not self.path.exists():
            return {"status": "gone"}
        with self._locked() as state:
            now = self.clock()
            index = next(
                (i for i, watch in enumerate(state["watches"]) if watch["id"] == watch_id), None
            )
            if index is None:
                return {"status": "gone"}
            watch = state["watches"][index]
            if hold:
                watch["hold_until"] = now + hold
                return {"status": "watching"}
            if watch["pending"] is not None:
                state["watches"].pop(index)
                return {"status": "ended", "outcome": watch["pending"]["outcome"]}
            watch["hold_until"] = 0.0
            return {"status": "watching"}

    def remove_watch(self, watch_id: Any) -> bool:
        if not isinstance(watch_id, str) or not watch_id:
            return False
        if not self.path.exists():
            return False
        with self._locked() as state:
            kept = [watch for watch in state["watches"] if watch["id"] != watch_id]
            removed = len(kept) != len(state["watches"])
            state["watches"] = kept
            return removed

    def watch_count(self) -> int:
        now = self.clock()
        return sum(1 for watch in self._load()["watches"] if watch["expires_at"] > now)

    def fire(self, session_id: Any, outcome: str) -> dict[str, Any] | None:
        """A turn of ``session_id`` ended with ``outcome``.

        None when no watch covers the session (its waiting alerts are
        dropped: the turn no longer waits on the user). A held watch keeps the first
        outcome and answers ``held`` (with ``until``): the call waits for the
        hold to end. An interrupted turn isn't kept while held: the call
        interrupts a job to put a correction into it, and the job goes on in
        a new turn (a job the user stops in the call has its watch removed).
        Otherwise the watch is consumed and the result says what
        to do: ``call`` (counted against the limits), ``limited`` (with
        ``reason`` gap, hour or day), ``busy`` (the user is in a Live Voice
        call) or ``off`` (calls, or this kind of call, were turned off after
        the watch was registered).
        """
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome}")
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            settings = state["settings"]
            if settings["enabled"]:
                ends = [end for end in state["ends"] if end["session_id"] != session_id]
                ends.append({"session_id": session_id, "outcome": outcome, "at": now})
                state["ends"] = ends[-MAX_RECENT_ENDS:]
            # The turn moved on: nothing it waited on calls any more.
            state["watches"] = [
                watch
                for watch in state["watches"]
                if not (watch["origin"] == "alert" and session_id in watch["session_ids"])
            ]
            index = next(
                (
                    i
                    for i, watch in enumerate(state["watches"])
                    if session_id in watch["session_ids"]
                ),
                None,
            )
            if index is None:
                return None
            watch = state["watches"][index]
            if watch["hold_until"] > now:
                if watch["pending"] is None and outcome != "stopped":
                    watch["pending"] = {"outcome": outcome, "session_id": session_id}
                pending = watch["pending"]
                return {
                    "watch": dict(watch),
                    "outcome": pending["outcome"] if pending else None,
                    "status": "held",
                    "until": watch["hold_until"],
                }
            state["watches"].pop(index)
            return _decide(state, watch, outcome, now, self.place_blocked)

    def fire_due(self) -> list[dict[str, Any]]:
        """Watches whose job ended while held and whose hold has run out
        (the call's phone went away without releasing them), and alerts left
        unanswered: consumed, each with the result ``fire`` would give, plus
        the ``session_id`` that ended."""
        if not self.path.exists():
            return []
        with self._locked() as state:
            now = self.clock()
            due = [
                watch
                for watch in state["watches"]
                if watch["pending"] is not None and watch["hold_until"] <= now
            ]
            if not due:
                return []
            due_ids = {watch["id"] for watch in due}
            state["watches"] = [watch for watch in state["watches"] if watch["id"] not in due_ids]
            return [
                {
                    **_decide(state, watch, watch["pending"]["outcome"], now, self.place_blocked),
                    "session_id": watch["pending"]["session_id"],
                }
                for watch in due
            ]

    def next_due(self) -> float | None:
        """When the earliest hold over an ended job runs out, if any."""
        holds = [
            watch["hold_until"] for watch in self._load()["watches"] if watch["pending"] is not None
        ]
        return min(holds) if holds else None
