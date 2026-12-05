"""Answers to a kept approval, and how their delivery fared."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from typing import Any

from .store_file import StoreFile
from .store_inputs import _session_key
from .store_limits import (
    APPROVAL_CHOICES,
    APPROVAL_DELIVERY_WAIT_S,
    FOLLOWED_TTL_S,
    MAX_DELIVERED,
    MAX_WAITING_ANSWER_CHARS,
)
from .waiting_entries import _waiting_text


class ApprovalStore(StoreFile):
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
