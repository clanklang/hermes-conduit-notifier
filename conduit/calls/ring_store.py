"""Rings for Conduit on a computer, and outcomes of calls that were declined or missed."""

from __future__ import annotations

from typing import Any

from .store_file import StoreFile
from .store_inputs import _clip, _reason, _seconds, _session_ids, _title
from .store_limits import (
    _WATCH_ID,
    CALL_KINDS,
    CALL_OUTCOMES,
    COMPUTER_KNOWN_S,
    COMPUTER_LISTENS_S,
    COMPUTER_NOTE_EVERY_S,
    MAX_OUTCOMES,
    MAX_RINGS,
    MAX_TOLD,
    OUTCOME_TTL_S,
    RING_KINDS,
)
from .store_state import _ring_sessions


class RingStore(StoreFile):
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
