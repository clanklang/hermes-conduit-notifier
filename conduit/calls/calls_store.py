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

import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .answer_match import ASKS_FIRST_LEAD as ASKS_FIRST_LEAD
from .answer_match import RECOMMENDED_LABEL as RECOMMENDED_LABEL
from .answer_match import SKIPPED_ANSWER as SKIPPED_ANSWER
from .answer_match import is_skip as is_skip
from .answer_match import map_answer as map_answer
from .answer_match import names_one_choice as names_one_choice
from .skip_words import SKIP_MAX_WORDS as SKIP_MAX_WORDS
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

_thread_lock = threading.Lock()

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


class CallStore:
    def __init__(
        self,
        home: Path,
        clock: Callable[[], float] = time.time,
        place_blocked: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock
        # Whether the user is at a place they don't want calls at, given the
        # settings (calls.py asks the location store; the dashboard never
        # decides calls, so it passes nothing).
        self.place_blocked = place_blocked

    # --- Settings ---------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        return dict(self._load()["settings"])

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

    # --- Watches ------------------------------------------------------------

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

    def add_alert(
        self, session_id: str | list[str], kind: str, reason: Any, delay_s: int = ALERT_DELAY_S
    ) -> str | None:
        """Hermes is waiting on the user's approval or answer in
        ``session_id`` (or a list of the ids one session goes by, the first
        the one the call opens): unless it's answered within ``delay_s``
        seconds (``cancel_alerts``), the waiter calls. The alert's id, or None
        when alerts are off (nothing is written then) or one is already
        waiting. An id that isn't a session key is left out, so the others
        still call."""
        if kind not in ALERT_KINDS:
            raise ValueError(f"unknown alert {kind}")
        named = session_id if isinstance(session_id, list) else [session_id]
        ids = _session_ids(
            [value for value in named if isinstance(value, str) and _session_key(value.strip())]
        )
        delay = _seconds(delay_s, "delay_s", MAX_HOLD_S)
        settings = self.settings()
        if not settings["enabled"] or not settings["alerts"]:
            return None
        with self._locked() as state:
            if not state["settings"]["enabled"] or not state["settings"]["alerts"]:
                return None
            # The same wait, whichever of its ids a replayed hook names.
            if any(
                watch["origin"] == "alert"
                and set(watch["session_ids"]) & set(ids)
                and watch["pending"]["outcome"] == kind
                for watch in state["watches"]
            ):
                return None
            if len(state["watches"]) >= MAX_WATCHES:
                return None
            now = self.clock()
            watch = _new_watch(
                ids, now, origin="alert", reason=_reason(reason), hold_until=now + delay
            )
            watch["pending"] = {"outcome": kind, "session_id": ids[0]}
            state["watches"].append(watch)
            return watch["id"]

    def cancel_alerts(self, session_id: Any, kind: str | None = None) -> int:
        """The user answered (or the turn moved on): ``session_id``'s waiting
        alerts, of ``kind`` or all, call no more. How many were removed."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return 0
        session_id = session_id.strip()

        def cancelled(watch: dict[str, Any]) -> bool:
            return (
                watch["origin"] == "alert"
                and session_id in watch["session_ids"]
                and (kind is None or watch["pending"]["outcome"] == kind)
            )

        if not any(cancelled(watch) for watch in self._load()["watches"]):
            return 0
        with self._locked() as state:
            kept = [watch for watch in state["watches"] if not cancelled(watch)]
            removed = len(state["watches"]) - len(kept)
            state["watches"] = kept
            return removed

    def alert_now(
        self, session_id: Any, kind: str, reason: Any, *, seed: str = "", at_screen: bool = False
    ) -> dict[str, Any] | None:
        """A failed turn with alerts on: the result ``fire`` would give for a
        watch on it (``call``, ``limited``, ``busy``), counted against the
        limits. None when alerts are off: nothing is written then. ``seed``
        (the turn) fixes the call's id, so a replayed hook is the same call
        to the relay, which rings it once, and gets the first hook's
        decision without counting again. ``at_screen``: the user follows the
        turn on a screen (calls.py), so it doesn't call (``limited``, reason
        ``screen``, not counted), and a replay that can't tell agrees."""
        ids = _session_ids([session_id])
        settings = self.settings()
        if not settings["enabled"] or not settings["alerts"]:
            return None
        with self._locked() as state:
            now = self.clock()
            watch = _new_watch(ids, now, origin="alert", reason=_reason(reason))

            def decide() -> dict[str, Any]:
                if at_screen:
                    return {
                        "watch": watch,
                        "outcome": kind,
                        "status": "limited",
                        "reason": "screen",
                    }
                return _decide(state, watch, kind, now, self.place_blocked)

            if not seed:
                return decide()
            watch["id"] = hashlib.sha256("\0".join([kind, *ids, seed]).encode()).hexdigest()[:24]
            earlier = next((entry for entry in state["seeded"] if entry["id"] == watch["id"]), None)
            if earlier is not None:
                # Not held back by the gap the first call opened: that would
                # send the failure notification beside its ring.
                return {"watch": watch, "outcome": kind, "status": earlier["status"]}
            result = decide()
            state["seeded"] = [
                *state["seeded"],
                {"id": watch["id"], "status": result["status"], "at": now},
            ][-MAX_SEEDED:]
            return result

    # --- What Hermes waits on -----------------------------------------------

    def note_waiting(
        self,
        session_id: str | list[str],
        kind: str,
        *,
        request_id: str = "",
        questions: Any = None,
        description: Any = "",
        command: Any = "",
        title: Any = "",
        room: Any = "",
        decision: Any = None,
        pushed: bool = False,
    ) -> bool:
        """Hermes waits on the user in ``session_id`` (or the ids its session
        goes by, the chat titled ``title``): a question batch (``request_id``,
        the clarify loop's own decision id, and ``questions``) or an approval
        (``description`` and ``command``), in the group room ``room`` this
        Hermes hosts when it's a room member's turn (hermes-conduit#2064:
        Needs you opens the room). ``decision`` is a question's card as its
        push carried it, which the list hands Conduit so an open app can draw
        it (hermes-conduit#2556). Kept for Conduit's "Needs you"
        list always, and so a call about it can read and answer it with no
        chat open while alert calls are on: True only then (the wait is
        ``followed``). An approval whose notification may answer it
        (``pushed``: its sealed push carried the command, hermes-conduit
        issue 3548) keeps its command too, whatever the alert calls, and is
        True as well: its answer may come from outside the chat
        (``answer_pushed_approval``). A newer wait of the same kind in the
        session replaces the older one."""
        if kind not in ALERT_KINDS:
            raise ValueError(f"unknown wait {kind}")
        named = session_id if isinstance(session_id, list) else [session_id]
        try:
            ids = _session_ids(
                [value for value in named if isinstance(value, str) and _session_key(value.strip())]
            )
        except ValueError:
            return False
        settings = self.settings()
        followed = bool(settings["enabled"] and settings["alerts"])
        entry = _waiting_entry(
            {
                "id": secrets.token_hex(12),
                "session_ids": ids,
                "kind": kind,
                "at": self.clock(),
                "followed": followed,
                "title": title,
                "room": room,
                "request_id": request_id,
                "questions": questions,
                "decision": decision,
                "description": description,
                "command": command if isinstance(command, str) else "",
                "command_sha": hashlib.sha256(command.encode("utf-8")).hexdigest()
                if isinstance(command, str) and command
                else "",
                "cut": isinstance(command, str) and len(command) > MAX_WAITING_COMMAND_CHARS,
                "pushed": bool(pushed) and kind == "approval",
            },
            self.clock(),
        )
        if entry is None:
            return False
        with self._locked() as state:
            entry["followed"] = bool(state["settings"]["enabled"] and state["settings"]["alerts"])
            if not entry["followed"] and not entry.get("pushed"):
                # Only listed: nothing outside the chat ever answers it, so no
                # command is kept.
                entry.update(command="", command_sha="", cut=False)
            kept = [
                item
                for item in state["waiting"]
                if not (item["kind"] == kind and set(item["session_ids"]) & set(ids))
            ]
            state["waiting"] = _capped_waiting([*kept, entry])
            return entry["followed"] or bool(entry.get("pushed"))

    def forget_waiting(self, session_id: Any, kind: str | None = None) -> int:
        """The wait ended (answered anywhere, or the turn moved on): how many
        were dropped."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return 0
        session_id = session_id.strip()

        def ended(item: dict[str, Any]) -> bool:
            return session_id in item["session_ids"] and (kind is None or item["kind"] == kind)

        if not any(ended(item) for item in self._load()["waiting"]):
            return 0
        with self._locked() as state:
            kept = [item for item in state["waiting"] if not ended(item)]
            removed = len(state["waiting"]) - len(kept)
            state["waiting"] = kept
            return removed

    def keep_waiting_card(self, request_id: Any, decision: Any) -> bool:
        """The relay holds the question ``request_id`` and takes answers for
        it: its wait now carries the card (``decision``, as the push carried
        it) for the Needs you list to hand Conduit. True when it was kept."""
        if not isinstance(request_id, str) or not request_id or not self.path.exists():
            return False
        card = _waiting_decision(decision, request_id)
        if card is None:
            return False
        with self._locked() as state:
            kept = False
            for item in state["waiting"]:
                if item["kind"] == "question" and item["request_id"] == request_id:
                    item["decision"] = card
                    kept = True
            return kept

    def forget_waiting_card(self, request_id: Any) -> bool:
        """The question ``request_id`` can no longer be answered on its card
        (the relay released it, or never showed it), though Hermes may still
        wait on its own prompt: the wait stays listed, without the card, so
        Conduit draws none that would refuse the answer. True when one was
        dropped."""
        if not isinstance(request_id, str) or not request_id or not self.path.exists():
            return False

        def carried(item: dict[str, Any]) -> bool:
            return (
                item["kind"] == "question"
                and item["request_id"] == request_id
                and "decision" in item
            )

        if not any(carried(item) for item in self._load()["waiting"]):
            return False
        with self._locked() as state:
            dropped = False
            for item in state["waiting"]:
                if carried(item):
                    del item["decision"]
                    dropped = True
            return dropped

    def waiting_for(self, session_id: Any) -> dict[str, Any] | None:
        """What Hermes waits on in ``session_id``, as a call reads it: the
        newest wait, with its questions numbered and the ones answered from a
        call marked. None when nothing waits."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()
        now = self.clock()
        found = [
            item
            for item in self._load()["waiting"]
            if _calls_wait(item, now) and session_id in item["session_ids"]
        ]
        return _public_waiting(max(found, key=lambda item: item["at"])) if found else None

    def waiting_list(
        self, *, max_age: dict[str, float] | None = None, leave_out: Any = ()
    ) -> list[dict[str, Any]]:
        """Every chat Hermes waits on the user in, newest first, for
        Conduit's "Needs you" list: each wait's kind, the ids its chat goes
        by, the chat's title, a line saying what it waits on and when it
        began. A wait older than ``max_age`` for its kind (Hermes gives up
        on it then) and an approval in a chat in ``leave_out`` (a bot's
        workstreams, whose Work panel answers it) are left out; a
        workstream's question is listed, since only its chat's card answers
        it (Eric, 2026-11-15, hermes-conduit#2556). Never answers anything."""
        if not self.path.exists():
            return []
        now = self.clock()
        ages = max_age or {}
        hidden = {value for value in leave_out if isinstance(value, str)}
        out = []
        for item in self._load()["waiting"]:
            limit = ages.get(item["kind"])
            if limit is not None and now - item["at"] >= limit:
                continue
            if item["kind"] == "approval" and hidden & set(item["session_ids"]):
                continue
            out.append(_listed_waiting(item))
        return sorted(out, key=lambda entry: entry["at"], reverse=True)

    def answer_waiting(
        self,
        session_id: Any,
        *,
        answer: Any = None,
        choice: Any = None,
        question: Any = None,
        reason: Any = None,
    ) -> dict[str, Any]:
        """The user's spoken answer, from a call, to what Hermes waits on in
        ``session_id``. A question takes ``answer`` (a choice's number or
        label, "the recommended one", or their own words) for ``question``
        (its number in the batch; the first unanswered one by default); one
        is left blank by "skip", as its card's Skip leaves it. An
        approval takes ``choice`` (once or deny) and, for a deny, ``reason``.
        The agent's process passes it on (``take_answers``,
        ``take_approval``): ``{"status": "answered", ...}`` says it's on
        its way, with the batch's next question to ask, if any. An
        approval's answer also carries ``answer_id``: whether Hermes took it
        is ``approval_delivery``'s to say."""
        if not isinstance(session_id, str) or not _session_key(session_id.strip()):
            raise ValueError("session_id must be a session id")
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            found = [
                item
                for item in state["waiting"]
                if _calls_wait(item, now) and session_id in item["session_ids"]
            ]
            if not found:
                return {
                    "status": "not_waiting",
                    "message": "Hermes isn't waiting on the user in that chat any more.",
                }
            item = max(found, key=lambda entry: entry["at"])
            if item["kind"] == "approval":
                picked = choice.strip().lower() if isinstance(choice, str) else ""
                if picked not in APPROVAL_CHOICES:
                    raise ValueError("choice must be once or deny")
                if picked == "once" and item["cut"]:
                    return {
                        "status": "refused",
                        "message": "The command is too long to read out whole, so it can only be denied here. "
                        "The user can approve it in Conduit.",
                    }
                if picked == "once" and not item["command"]:
                    # Never approve what wasn't shown (as the Watch's job cards).
                    return {
                        "status": "refused",
                        "message": "Hermes didn't say which command it wants to run, so it can only be denied "
                        "here. The user can approve it in Conduit.",
                    }
                return self._answer_approval(state, item, picked, reason)
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("answer must be the user's answer")
            open_numbers = [
                index for index, entry in enumerate(item["questions"]) if entry["answer"] is None
            ]
            if not open_numbers:
                return {"status": "answered", "message": "Every question is answered already."}
            if question is None:
                index = open_numbers[0]
            elif (
                isinstance(question, int)
                and not isinstance(question, bool)
                and 1 <= question <= len(item["questions"])
            ):
                index = question - 1
            else:
                raise ValueError(f"question must be a number from 1 to {len(item['questions'])}")
            entry = item["questions"][index]
            if entry["answer"] is not None:
                return {
                    "status": "answered",
                    "message": f"Question {index + 1} is answered already.",
                }
            result: dict[str, Any] = {"status": "answered", "question": index + 1}
            # A choice named whole ("Pass") is picked; other words that
            # leave it blank do, even with a choice's name in them ("leave
            # it blank" beside a choice called Blank).
            if is_skip(answer) and not names_one_choice(answer, entry["choices"]):
                # Blank, as the card's Skip sends it: Hermes reads it as skipped.
                entry["answer"] = ""
                result.update(answer=SKIPPED_ANSWER, skipped=True)
            else:
                value, labels = map_answer(
                    answer[:MAX_WAITING_ANSWER_CHARS], entry["choices"], entry["multi_select"]
                )
                entry["answer"] = value
                result["answer"] = ", ".join(labels) if labels else value
            following = next((number for number in open_numbers if number != index), None)
            if following is not None:
                result["next"] = _public_question(item["questions"][following], following)
            return result

    def _answer_approval(
        self, state: dict[str, Any], item: dict[str, Any], picked: str, reason: Any
    ) -> dict[str, Any]:
        """Records ``picked`` on the approval ``item`` for the agent's process
        to pass on (``take_approval``); one answered already keeps its first
        answer. Call with the store locked."""
        if item["choice"] is not None:
            return {"status": "answered", "choice": item["choice"], "answer_id": item["answer_id"]}
        item["choice"] = picked
        item["reason"] = _waiting_text(reason, MAX_WAITING_ANSWER_CHARS) if picked == "deny" else ""
        item["answer_id"] = secrets.token_hex(12)
        state["delivered"] = [
            *state["delivered"],
            {"id": item["answer_id"], "state": "sent", "at": self.clock()},
        ][-MAX_DELIVERED:]
        return {"status": "answered", "choice": picked, "answer_id": item["answer_id"]}

    def answer_pushed_approval(
        self, session_id: Any, *, choice: Any, command_sha: Any
    ) -> dict[str, Any]:
        """Approve or Deny on an approval's notification (hermes-conduit
        issue 3548): ``choice`` (once or deny) for the approval waiting in
        ``session_id`` whose command is the one the notification showed,
        named by ``command_sha``. Approving needs that sha and the wait's own
        command (never approve what wasn't shown); denying needs neither,
        but a sha that names another command refuses either way, since the
        notification was about that one. The agent's process passes it on,
        as a call's (``approval_delivery`` says whether Hermes took it)."""
        if not isinstance(session_id, str) or not _session_key(session_id.strip()):
            raise ValueError("session_id must be a session id")
        picked = choice.strip().lower() if isinstance(choice, str) else ""
        if picked not in APPROVAL_CHOICES:
            raise ValueError("choice must be once or deny")
        sha = command_sha.strip().lower() if isinstance(command_sha, str) else ""
        if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("command_sha must be a sha256")
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            found = [
                item
                for item in state["waiting"]
                if item["kind"] == "approval"
                and item.get("pushed")
                and session_id in item["session_ids"]
                and now - item["at"] < FOLLOWED_TTL_S
            ]
            if not found:
                return {
                    "status": "not_waiting",
                    "message": "Hermes isn't waiting on an approval in that chat any more.",
                }
            item = max(found, key=lambda entry: entry["at"])
            if sha and sha != item["command_sha"]:
                return {
                    "status": "changed",
                    "message": "Hermes is waiting on another command in that chat now.",
                }
            if picked == "once" and (not sha or not item["command"] or item["cut"]):
                return {
                    "status": "refused",
                    "message": "Only a command the notification showed can be approved from it.",
                }
            return self._answer_approval(state, item, picked, None)

    def answer_in_writing(
        self, session_id: Any, words: Any, *, asked_before: float | None = None
    ) -> bool:
        """The user's written answer, from outside the chat (the Bot Chat
        passing it on, a workstream's card in Conduit), to the question batch
        Hermes waits on in ``session_id``: every question still open takes
        the words as written, as a reply typed on the card would, whether
        or not a call follows the wait. True when the batch is answered now,
        for the clarify loop to take (``take_answers``); False when no
        question waits there (an approval, or nothing), or only one asked
        after ``asked_before`` (when the user wrote the words)."""
        if (
            not isinstance(session_id, str)
            or not session_id.strip()
            or not isinstance(words, str)
            or not words.strip()
            or not self.path.exists()
        ):
            return False
        session_id = session_id.strip()
        text = words.strip()[:MAX_WAITING_ANSWER_CHARS]
        with self._locked() as state:
            found = [item for item in state["waiting"] if session_id in item["session_ids"]]
            if not found:
                return False
            # The newest wait is what the chat waits on: a question left from
            # before a restart doesn't take words meant for a newer approval.
            item = max(found, key=lambda entry: entry["at"])
            if (
                item["kind"] != "question"
                or not item["questions"]
                or (asked_before is not None and item["at"] >= asked_before)
            ):
                return False
            filled = False
            for entry in item["questions"]:
                if entry["answer"] is None:
                    entry["answer"] = text
                    filled = True
            # Already answered, and not taken yet: these words aren't its answer.
            return filled

    def answer_card(
        self, request_id: Any, question_id: Any, answer: Any, *, max_age: float | None = None
    ) -> dict[str, Any]:
        """The user's answer, tapped on the card Conduit drew from a question's
        Needs you row (its ``decision``), to question ``question_id`` of the
        clarify loop's batch ``request_id``: on a computer, which no
        notification's relay card reaches (hermes-conduit issue 3626). A
        choice is taken as tapped (several, for a question that takes several),
        words as written, and None or blank leaves it blank, as the card's
        Skip. Whether or not a call follows the wait; the loop takes the batch
        once every question has its answer (``take_answers``).
        ``{"status": "answered", "remaining": [...]}`` lists the questions
        still open; ``not_waiting`` once the wait is gone (answered elsewhere,
        or it ran out) or older than ``max_age`` (Hermes gave up on it, as
        waiting_list leaves it out), so a card drawn before then refuses the
        answer nobody would take."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be the question's id")
        if not isinstance(question_id, str) or not question_id.strip():
            raise ValueError("question_id must be one of its questions")
        if (
            answer is not None
            and not isinstance(answer, str)
            and not (isinstance(answer, list) and all(isinstance(item, str) for item in answer))
        ):
            raise ValueError("answer must be words, the choices picked, or null to leave it blank")
        if not self.path.exists():
            return {"status": "not_waiting"}
        with self._locked() as state:
            item = next(
                (
                    entry
                    for entry in state["waiting"]
                    if entry["kind"] == "question" and entry["request_id"] == request_id
                ),
                None,
            )
            if item is None or (max_age is not None and self.clock() - item["at"] >= max_age):
                return {"status": "not_waiting"}
            entry = next(
                (question for question in item["questions"] if question["qid"] == question_id), None
            )
            if entry is None:
                raise ValueError("question_id must be one of its questions")

            def remaining() -> list[str]:
                return [
                    question["qid"] for question in item["questions"] if question["answer"] is None
                ]

            if entry["answer"] is not None:
                return {"status": "already_answered", "remaining": remaining()}
            picked = [answer] if isinstance(answer, str) else list(answer or [])
            picked = [" ".join(text.split()) for text in picked if text.strip()]

            shown = _card_choices(item, entry)
            # The card's choices stand in the store's places: the push keeps the first 8 in order and drops
            # none of them (a duplicate label or a blank one would shift the rest, so a shorter card maps
            # nothing by place), and every label of it that names a stored choice names the one in its place.
            aligned = len(shown) == min(CARD_MAX_CHOICES, len(entry["choices"])) and all(
                index
                == next(
                    (
                        at
                        for at, choice in enumerate(entry["choices"])
                        if label in _card_labels(choice)
                    ),
                    index,
                )
                for index, label in enumerate(shown)
            )

            choices: list[str] = entry["choices"]

            def stored(text: str) -> str | None:
                # The choice as Hermes offered it, from the label the card showed: whitespace collapsed
                # and cut to 80, by this plugin or by the relay (events.card_choice_labels).
                hit = next(
                    (choice for choice in entry["choices"] if text in _card_labels(choice)), None
                )
                if hit is not None or not aligned:
                    return hit
                # A label the card drew otherwise (a MEDIA tag read as its file, a tab kept as a space
                # where the store dropped it): the kept card's choice in the same place.
                return next(
                    (
                        choices[index]
                        for index, label in enumerate(shown)
                        if text in _card_labels(label)
                    ),
                    None,
                )

            labels = [stored(text) for text in picked]
            if not picked:
                value = ""
            elif all(label is not None for label in labels):
                kept = list(dict.fromkeys(label for label in labels if label is not None))
                value = (
                    json.dumps(kept, ensure_ascii=False)
                    if entry["multi_select"]
                    else ", ".join(kept)
                )
            else:
                # The user's own words.
                value = ", ".join(picked)[:MAX_WAITING_ANSWER_CHARS]
            entry["answer"] = value
            return {"status": "answered", "remaining": remaining()}

    def answers_ready(self, request_id: Any) -> bool:
        """Whether a call has answered every question of the clarify loop's
        batch ``request_id``. Reads only.

        A parked question asks every second for up to an hour (#563), so a
        "not yet" is remembered against the file as it was: until the file
        changes, the answer can't have come (only expiry happens without a
        write, and that can't complete a batch)."""
        if not isinstance(request_id, str) or not request_id:
            return False
        signature = _settled_signature(self.path)
        key = (str(self.path), request_id)
        if signature is None and not self.path.exists():
            return False
        if signature is not None:
            with _not_ready_lock:
                if _not_ready.get(key) == signature:
                    return False
        try:
            # Read as a write does: a read that failed (too many open files,
            # a brief I/O error) says nothing about the file, so it isn't
            # remembered, and the next ask reads again.
            state = self._load(for_write=True)
            read = True
        except OSError:
            state, read = self._load(), False
        ready = any(_complete(item, request_id) for item in state["waiting"])
        if not ready and read and signature is not None:
            # Each parked question asks from its own thread.
            with _not_ready_lock:
                if len(_not_ready) >= NOT_READY_KEPT:
                    _not_ready.pop(next(iter(_not_ready)), None)
                _not_ready[key] = signature
        return ready

    def take_answers(self, request_id: Any) -> dict[str, str] | None:
        """The clarify loop's question batch ``request_id``, once every
        question has an answer from a call: ``{qid: answer}``, taken."""
        if not self.answers_ready(request_id):
            return None

        def complete(item: dict[str, Any]) -> bool:
            return _complete(item, request_id)

        with self._locked() as state:
            item = next((entry for entry in state["waiting"] if complete(entry)), None)
            if item is None:
                return None
            state["waiting"] = [entry for entry in state["waiting"] if entry is not item]
            return {entry["qid"]: entry["answer"] for entry in item["questions"]}

    def take_approval(self, session_id: Any, *, keep: bool = False) -> dict[str, Any] | None:
        """An approval in ``session_id`` answered from a call: its
        ``choice``, ``reason``, ``command_sha`` and ``answer_id``, taken
        (with ``keep``, kept and claimed: the agent's process is passing it
        on, and settles it with ``settle_approval``). None while unanswered
        or gone."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()

        def answered(item: dict[str, Any]) -> bool:
            return (
                item["kind"] == "approval"
                and session_id in item["session_ids"]
                and item["choice"] is not None
            )

        if not any(answered(item) for item in self._load()["waiting"]):
            return None
        with self._locked() as state:
            item = next((entry for entry in state["waiting"] if answered(entry)), None)
            if item is None:
                return None
            if not keep:
                state["waiting"] = [entry for entry in state["waiting"] if entry is not item]
            else:
                for delivery in state["delivered"]:
                    if delivery["id"] == item["answer_id"] and delivery["state"] == "sent":
                        delivery["state"] = "claimed"
            return {
                "choice": item["choice"],
                "reason": item["reason"],
                "command_sha": item["command_sha"],
                "answer_id": item["answer_id"],
            }

    def settle_approval(self, answer_id: Any, resolved: bool) -> None:
        """The agent's process passed a call's approval answer to Hermes
        (``resolved``) or found no pending request it was for: the call
        hears which (``approval_delivery``), and the answer is taken."""
        if not isinstance(answer_id, str) or not answer_id:
            return
        with self._locked() as state:
            state["waiting"] = [
                entry
                for entry in state["waiting"]
                if not (entry["kind"] == "approval" and entry["answer_id"] == answer_id)
            ]
            for delivery in state["delivered"]:
                if delivery["id"] == answer_id:
                    delivery["state"] = "resolved" if resolved else "missed"

    def approval_delivery(
        self,
        answer_id: Any,
        *,
        wait_s: float = APPROVAL_DELIVERY_WAIT_S,
        poll_s: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> str:
        """How a call's approval answer (``answer_waiting``'s ``answer_id``)
        fared, waiting up to ``wait_s`` to hear: resolved, missed, or
        withdrawn. One nothing picked up in time is taken back, so it can't
        land after the call said it didn't; one being passed on that still
        isn't settled stays claimed. Only resolved means Hermes took it."""
        if not isinstance(answer_id, str) or not answer_id:
            return "missed"
        deadline = time.monotonic() + wait_s
        while True:
            fared = self.approval_fared(answer_id)
            if fared is not None:
                return fared
            if time.monotonic() >= deadline:
                return self._withdraw(answer_id, "withdrawn")
            sleep(poll_s)

    def approval_fared(self, answer_id: Any) -> str | None:
        """``approval_delivery`` without the wait: how the answer fared, or
        None while it's still on its way."""
        if not isinstance(answer_id, str) or not answer_id:
            return "missed"
        fared, kept = self._delivery(answer_id)
        if fared in ("resolved", "missed", "withdrawn"):
            return fared
        if fared == "sent" and not kept:
            # Answered on its card (or timed out) before anything took it.
            return self._withdraw(answer_id, "missed")
        if fared is None and not kept:
            # Its record is gone (a burst of answers outlived it): how it
            # fared can't be told.
            return "claimed"
        return None

    def _delivery(self, answer_id: str) -> tuple[str | None, bool]:
        """An answer's delivery state, and whether its wait still holds it:
        one read."""
        if not self.path.exists():
            return None, False
        state = self._load()
        return (
            next(
                (entry["state"] for entry in state["delivered"] if entry["id"] == answer_id), None
            ),
            any(
                entry["kind"] == "approval" and entry["answer_id"] == answer_id
                for entry in state["waiting"]
            ),
        )

    def _withdraw(self, answer_id: str, fared: str) -> str:
        """Takes back an answer nothing has claimed: ``fared`` it is. One
        claimed or settled meanwhile keeps its own state."""
        with self._locked() as state:
            delivery = next(
                (entry for entry in state["delivered"] if entry["id"] == answer_id), None
            )
            if delivery is not None and delivery["state"] != "sent":
                return delivery["state"]
            if delivery is not None:
                delivery["state"] = fared
            for entry in state["waiting"]:
                if entry["kind"] == "approval" and entry["answer_id"] == answer_id:
                    # Still waiting: the user can answer it again.
                    entry.update(choice=None, reason="", answer_id="")
            return fared

    def has_waiting(self, session_id: Any, kind: str) -> bool:
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return False
        # Waits answered from outside the chat only: an approval's follower,
        # started with alert calls on, ends once they're off even as
        # unfollowed ones arrive, unless their notification may answer them.
        now = self.clock()
        return any(
            _answered_outside(item, now)
            and item["kind"] == kind
            and session_id.strip() in item["session_ids"]
            for item in self._load()["waiting"]
        )

    # --- Presence -----------------------------------------------------------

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

    # --- Outcomes -----------------------------------------------------------

    def record_outcome(
        self,
        call_id: Any,
        session_ids: Any,
        outcome: Any,
        *,
        kind: Any = None,
        title: Any = "",
        reason: Any = "",
        age_s: Any = 0,
    ) -> dict[str, Any]:
        """The user declined call ``call_id`` or didn't answer it, ``age_s``
        seconds ago (on the phone's clock, so the host's never matters):
        kept until the next turn of one of ``session_ids`` takes it. A
        retried report keeps the first. ``{"status": "recorded"}``; raises
        ValueError for anything malformed."""
        if not isinstance(call_id, str) or not _WATCH_ID.fullmatch(call_id):
            raise ValueError("call_id must be the call's id")
        ids = _session_ids(session_ids)
        if outcome not in CALL_OUTCOMES:
            raise ValueError("outcome must be declined or missed")
        # Below the TTL: one exactly a day old would be dropped unheard.
        age = _seconds(age_s, "age_s", OUTCOME_TTL_S - 1)
        with self._locked() as state:
            # Answered on another device (a computer, or the iPhone after the
            # computer declined): the user took the call, so Hermes hears no
            # decline or miss for it.
            if any(
                ring["id"] == call_id and ring["state"] == "answered" for ring in state["rings"]
            ):
                return {"status": "recorded"}
            self._settle_rings(state, outcome, call_id)
            known = {entry["id"] for entry in state["outcomes"]} | {
                entry["id"] for entry in state["told"]
            }
            if call_id not in known:
                state["outcomes"] = [
                    *state["outcomes"],
                    {
                        "id": call_id,
                        "session_ids": ids,
                        "outcome": outcome,
                        # A kind a newer Conduit knows reads as none.
                        "kind": kind if kind in CALL_KINDS else None,
                        "title": _title(title),
                        "reason": _reason(reason),
                        "at": self.clock() - age,
                    },
                ][-MAX_OUTCOMES:]
            return {"status": "recorded"}

    def take_outcomes(self, session_id: Any) -> list[dict[str, Any]]:
        """The outcomes waiting for a turn of ``session_id``, oldest first:
        taken, so the next turn doesn't hear them again, nor a late retry of
        their report."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return []
        session_id = session_id.strip()
        # Every turn asks: only one with something to take writes.
        if not any(session_id in entry["session_ids"] for entry in self._load()["outcomes"]):
            return []
        with self._locked() as state:
            taken = sorted(
                (entry for entry in state["outcomes"] if session_id in entry["session_ids"]),
                key=lambda entry: entry["at"],
            )
            state["outcomes"] = [
                entry for entry in state["outcomes"] if session_id not in entry["session_ids"]
            ]
            now = self.clock()
            state["told"] = [*state["told"], *({"id": entry["id"], "at": now} for entry in taken)][
                -MAX_TOLD:
            ]
            return taken

    def watch_count(self) -> int:
        now = self.clock()
        return sum(1 for watch in self._load()["watches"] if watch["expires_at"] > now)

    # --- Firing -------------------------------------------------------------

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

    def add_ring(self, call: Any, *, name: Any = "", title: Any = "", body: Any = "") -> None:
        """Keeps a call that just went out, so Conduit on a computer rings for
        it too. A resend of the same call keeps the first entry."""
        if not isinstance(call, dict) or not _WATCH_ID.match(str(call.get("id") or "")):
            return
        entry = {
            "id": str(call["id"]),
            "kind": call.get("kind") if call.get("kind") in RING_KINDS else None,
            "title": _title(call.get("title")),
            "reason": _reason(call.get("reason")),
            "session_ids": _ring_sessions(call.get("session_ids")),
            "name": _clip(name, 64),
            "heading": _clip(title, 120),
            "body": _clip(body, 500),
        }
        with self._locked() as state:
            # A replay of the same call (a failure hook seeded to its id) keeps
            # the first: a computer asking since then doesn't ring again.
            if any(ring["id"] == entry["id"] for ring in state["rings"]):
                return
            entry["at"] = entry["changed"] = self.clock()
            entry["state"] = "ringing"
            state["rings"] = [*state["rings"], entry]
            state["rings"] = state["rings"][-MAX_RINGS:]

    def note_computer(self) -> None:
        """Conduit on a computer asked for rings: with no iPhone paired, calls
        ring it while it keeps asking."""
        at = self._load()["computer_at"]
        if at and self.clock() - at < COMPUTER_NOTE_EVERY_S:
            return
        with self._locked() as state:
            state["computer_at"] = self.clock()

    def computer_listens(self) -> bool:
        """Whether a computer asked for rings in the last COMPUTER_LISTENS_S."""
        at = self._load()["computer_at"]
        # 0 is never: a clock near the epoch mustn't read it as lately.
        return bool(at) and self.clock() - at < COMPUTER_LISTENS_S

    def computer_known(self) -> bool:
        """Whether a computer asked for rings in the last COMPUTER_KNOWN_S."""
        at = self._load()["computer_at"]
        return bool(at) and self.clock() - at < COMPUTER_KNOWN_S

    def rings(self, after: Any = None) -> dict[str, Any]:
        """The calls of the last RING_TTL_S seconds that went out or settled
        after ``after`` (the ``now`` an earlier answer gave), oldest first:
        each with its ``state`` (RING_STATES), so a computer still ringing
        for one answered on the iPhone stops."""
        since = (
            float(after)
            if isinstance(after, (int, float)) and not isinstance(after, bool)
            else None
        )
        # Read before the clock: a ring kept in between is in this answer,
        # or newer than its ``now`` and in the next one.
        kept = self._load()["rings"]
        now = self.clock()
        rings = [dict(ring) for ring in kept if since is None or ring["changed"] > since]
        return {"rings": rings, "now": now}

    def _settle_rings(
        self, state: dict[str, Any], outcome: str, call_id: str | None = None
    ) -> None:
        """Settles the rings still ringing (only ``call_id``'s, when named)."""
        now = self.clock()
        for ring in state["rings"]:
            if ring["state"] == "ringing" and (call_id is None or ring["id"] == call_id):
                ring["state"] = outcome
                ring["changed"] = now

    def next_due(self) -> float | None:
        """When the earliest hold over an ended job runs out, if any."""
        holds = [
            watch["hold_until"] for watch in self._load()["watches"] if watch["pending"] is not None
        ]
        return min(holds) if holds else None

    # --- Storage ------------------------------------------------------------

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the watches it couldn't read, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw, self.clock())

    @contextmanager
    def _locked(self) -> Generator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            # Most turn ends change nothing: no write then.
            after = _encoded(state)
            if after != before or not self.path.exists():
                self._save(after)

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        # Private from the first byte: it holds job titles and session ids.
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)
