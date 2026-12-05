"""Alerts: a call for an approval or question left unanswered."""

from __future__ import annotations

import hashlib
from typing import Any

from .store_file import StoreFile
from .store_inputs import _reason, _seconds, _session_ids, _session_key
from .store_limits import ALERT_DELAY_S, ALERT_KINDS, MAX_HOLD_S, MAX_SEEDED, MAX_WATCHES
from .store_state import _decide, _new_watch


class AlertStore(StoreFile):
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
