"""What Hermes waits on while an alert can call: kept questions and approvals."""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from .store_file import StoreFile
from .store_inputs import _session_ids, _session_key
from .store_limits import ALERT_KINDS, MAX_WAITING_COMMAND_CHARS
from .waiting_entries import (
    _answered_outside,
    _calls_wait,
    _capped_waiting,
    _listed_waiting,
    _public_waiting,
    _waiting_decision,
    _waiting_entry,
)


class WaitingStore(StoreFile):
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
