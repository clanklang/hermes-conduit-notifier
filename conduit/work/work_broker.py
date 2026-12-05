"""Start, steer and stop work sessions without taking over their client's stream.

A process whose gateway serves its own listener (the Webapp, and the
dashboard mounted on it, gateway_chats.py) runs the chats clients see on the
gateway's session authority. Its TUI gateway module may be loaded too (a
socket's handler imports it), but a session there is private to it: it holds
the chat, and the phone's resume through the authority is refused
(``runtime_coordination_required``). So there the broker runs workstreams
on the authority, through gateway_chats' session API: every request names
the bot's profile, since a gateway serving several profiles finds a sibling
profile's chat only by it, and each transport has a connection of its own,
so a session someone has open keeps their stream whatever the broker sends.
"""

import logging
import os
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .broker_transport import (
    CALL_TIMEOUT_S as CALL_TIMEOUT_S,
)
from .broker_transport import (
    NOT_OWNED as NOT_OWNED,
)
from .broker_transport import (
    OWNER_BUSY as OWNER_BUSY,
)
from .broker_transport import (
    OWNER_UNCONFIRMED as OWNER_UNCONFIRMED,
)
from .broker_transport import (
    BrokerError as BrokerError,
)
from .broker_transport import (
    _answer,
    _transport,
    dispatch,
)
from .broker_transport import (
    _on_own_thread as _on_own_thread,
)
from .broker_transport import (
    on_authority as on_authority,
)
from .broker_transport import (
    server as server,
)

logger = logging.getLogger(__name__)

RPC_TIMEOUT_S = 30.0
# prompt.submit statuses that mean the wake went out (work_tool._send_wake counts the rest refused).
# "started" is the session authority's word for a turn that runs now.
WAKE_SENT = frozenset({"", "queued", "streaming", "accepted", "started"})
# prompt.submit statuses for a turn that runs now (the TUI gateway's, the authority's).
RUNNING_NOW = frozenset({"streaming", "started"})

UNAVAILABLE_HOST = (
    "Bot workstreams need the Hermes dashboard to run this bot's plugins in its own process. This "
    "Hermes runs plugins in a separate plugin host (plugins.isolation: host), where there is no "
    "session API to start work from, so they're off here."
)
UNAVAILABLE_NO_API = (
    "Bot workstreams run next to the chats Conduit opens. This Hermes process has no session "
    "API, so they're off here."
)


@dataclass(frozen=True)
class Started:
    runtime_id: str
    session_id: str  # the stored id the registry keeps
    profile: str


def unavailable_reason() -> str:
    """Why the broker can't run here, or "" when it can."""
    if server() is not None:
        return ""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return UNAVAILABLE_HOST
    return UNAVAILABLE_NO_API


def profile_of(home: Path) -> str:
    """The profile a Hermes home is: profiles/<name>, else "default"."""
    home = Path(home)
    return home.name if home.parent.name == "profiles" and home.name else "default"


class Broker:
    """One bot's broker: its profile home decides which profile every
    session is made and reopened on, never the model."""

    def __init__(self, home: Path, api: Any = None) -> None:
        self.home = Path(home)
        self.profile = profile_of(self.home)
        self._api = api

    @property
    def api(self) -> Any:
        api = self._api if self._api is not None else server()
        if api is None:
            raise BrokerError(unavailable_reason() or UNAVAILABLE_NO_API)
        return api

    def _dispatch(self, method: str, params: dict, timeout: float = RPC_TIMEOUT_S) -> dict:
        return dispatch(self.api, self.profile, method, params, timeout)

    def _unbound(self, method: str, params: dict) -> dict:
        if on_authority(self.api):
            # Each transport has its own connection there: nothing to keep unbound.
            return self._dispatch(method, params)
        methods = self.api._methods
        if method not in methods:
            raise BrokerError(f"unknown method {method}", code=-32601)
        return _answer(
            _on_own_thread(
                lambda: methods[method](f"conduit-work-{uuid.uuid4().hex[:12]}", params)
            ),
            method,
        )

    def _profile_params(self) -> dict:
        return {"profile": self.profile} if self.profile != "default" else {}

    def live(self, session_id: str) -> tuple[str, dict] | None:
        """The live session (runtime id, record) for a stored id on this
        bot's profile, else None. On the authority the record is what its
        snapshot says (``running``), read through the broker's connection."""
        if not session_id:
            return None
        if on_authority(self.api):
            if session_id not in self._authority_session_ids():
                return None
            snapshot = self._snapshot(session_id)
            runtime_id = str(snapshot.get("session_id") or session_id)
            return runtime_id, {
                "session_key": str(snapshot.get("stored_session_id") or runtime_id),
                "running": snapshot.get("running") is True,
                "transport": _transport,
            }
        sessions = getattr(self.api, "_sessions", {})
        home = str(self.home)
        for runtime_id, record in list(sessions.items()):
            if not isinstance(record, dict) or record.get("_finalized"):
                continue
            if str(record.get("session_key") or "") != session_id:
                continue
            record_home = record.get("profile_home")
            if record_home and Path(str(record_home)).resolve() != self.home.resolve():
                continue
            if not record_home and self.profile != "default" and home:
                continue
            return runtime_id, record
        return None

    def _authority_session_ids(self) -> set[str]:
        from ..chats import gateway_chats

        found = gateway_chats.authority_session_ids(self.home)
        if found is None:
            raise BrokerError(f"No session authority here serves {self.profile}")
        return found

    def _snapshot(self, session_id: str) -> dict:
        """The authority's snapshot of a chat (no transcript), opened on the
        broker's connection; it notes the chat's turn and open approvals."""
        return self._dispatch("session.resume", {"session_id": session_id, "omit_messages": True})

    def live_session_ids(self) -> set[str]:
        if on_authority(self.api):
            return self._authority_session_ids()
        sessions = getattr(self.api, "_sessions", {})
        return {
            str(record.get("session_key") or "")
            for record in list(sessions.values())
            if isinstance(record, dict) and not record.get("_finalized")
        }

    def start(
        self,
        *,
        title: str,
        prompt: str,
        idempotency_key: str,
        cwd: str = "",
        created: Callable[[str], None] | None = None,
        yolo: bool | None = None,
        model: dict | None = None,
    ) -> Started:
        """A new hidden session on this bot's profile, with ``prompt`` as its
        first turn. ``created`` hears its stored id before the prompt goes in (or
        right after, when Hermes names it only then). ``yolo``: the session's
        own approval bypass, set before its first turn (None leaves it).
        ``model``: the session's own model (``model``, ``provider``,
        ``reasoning_effort``, as Hermes' per-session override keeps them, so
        a resume keeps it too; ``reasoning_effort`` alone for the profile's
        model at that level); None or {} for the profile's.
        Anything that fails once the session exists ends it again (its turn
        interrupted, the session closed), so no session runs outside the
        registry."""
        # On the authority, _dispatch names the profile and gateway_chats puts the
        # TUI gateway's shape (cols, source desktop, idempotency_key) in its own.
        params: dict[str, Any] = {
            "cols": 96,
            "source": "desktop",
            "title": title,
            "hidden": True,
            "idempotency_key": idempotency_key,
            **self._profile_params(),
        }
        if cwd:
            params["cwd"] = cwd
        # A level alone keeps the profile's model at that level (Hermes' create_overrides).
        if model and (model.get("model") or model.get("reasoning_effort")):
            params.update(
                {
                    key: value
                    for key, value in model.items()
                    if key in ("model", "provider", "reasoning_effort") and value
                }
            )
        made = self._dispatch("session.create", params)
        runtime_id = made.get("session_id")
        if not isinstance(runtime_id, str) or not runtime_id:
            raise BrokerError("session.create gave no session")
        try:
            landed = made.get("profile")
            if isinstance(landed, str) and landed and landed.lower() != self.profile.lower():
                raise BrokerError(
                    f"Hermes put the session on {landed[:64]} instead of {self.profile}"
                )
            stored = made.get("stored_session_id")
            stored = stored if isinstance(stored, str) and stored else self._stored_id(runtime_id)
            told = False
            if stored and created is not None:
                created(stored)
                told = True
            if yolo is not None:
                self._set_yolo(runtime_id, yolo, self._dispatch)
            self._dispatch("prompt.submit", {"session_id": runtime_id, "text": prompt})
            stored = stored or self._stored_id(runtime_id)
            if not stored:
                raise BrokerError("Hermes gave the session no stored id")
            if not told and created is not None:
                created(stored)  # known only now: a failure still ends the session
        except BaseException:
            self._end(runtime_id)
            raise
        return Started(runtime_id, stored, self.profile)

    def _stored_id(self, runtime_id: str) -> str:
        if on_authority(self.api):
            return runtime_id  # the authority names a chat by its stored id
        record = getattr(self.api, "_sessions", {}).get(runtime_id)
        return str(record.get("session_key") or "") if isinstance(record, dict) else ""

    def _end(self, runtime_id: str) -> None:
        """Best effort: a session the broker made but couldn't keep."""
        for method in ("session.interrupt", "session.close"):
            with suppress(Exception):
                self._dispatch(method, {"session_id": runtime_id}, timeout=10)

    def _open(self, session_id: str) -> tuple[str, str, bool, bool | None]:
        """(runtime id, stored id at the lineage tip, whether another client
        holds it, whether its turn runs) for a session on this profile,
        reopening it if needed. Whether it runs is None when the reopen
        didn't say; send reads it then."""
        if on_authority(self.api):
            # Opened on the broker's own connection: nobody else's stream moves.
            # Its snapshot says whether it runs, so send takes no second one
            # (each opens a view and detaches the last, notifier #756).
            snapshot = self._snapshot(session_id)
            runtime_id = snapshot.get("session_id")
            if not isinstance(runtime_id, str) or not runtime_id:
                raise BrokerError("couldn't reopen the session")
            tip = snapshot.get("stored_session_id")
            return (
                runtime_id,
                tip if isinstance(tip, str) and tip else runtime_id,
                False,
                snapshot.get("running") is True,
            )
        found = self.live(session_id)
        if found is not None:
            runtime_id, record = found
            return runtime_id, session_id, record.get("transport") not in (None, _transport), None
        resumed = self._dispatch(
            "session.resume",
            {"session_id": session_id, "source": "desktop", **self._profile_params()},
        )
        runtime_id = resumed.get("session_id")
        if not isinstance(runtime_id, str) or not runtime_id:
            raise BrokerError("couldn't reopen the session")
        landed = (
            (resumed.get("info") or {}).get("profile_name")
            if isinstance(resumed.get("info"), dict)
            else None
        )
        if isinstance(landed, str) and landed and landed.lower() != self.profile.lower():
            self._end(runtime_id)
            raise BrokerError(f"the session reopened on {landed[:64]}, not {self.profile}")
        tip = resumed.get("stored_session_id")
        return runtime_id, tip if isinstance(tip, str) and tip else session_id, False, None

    def send(
        self, session_id: str, text: str, how: str = "auto", yolo: bool | None = None
    ) -> tuple[str, str]:
        """Words into a session: ``auto`` (running: redirect, idle: a new
        turn), ``add`` (steered into the running turn) or ``after`` (queued
        behind it). Returns (what Hermes did, the stored id at the tip):
        "started", "redirected", "steered" or "queued". ``yolo``: the
        session's own approval bypass, set before the words go in."""
        runtime_id, tip, held, running = self._open(session_id)
        call = self._unbound if held else self._dispatch
        if yolo is not None:
            self._set_yolo(runtime_id, yolo, call)
        if running is None:
            found = self.live(tip) or self.live(session_id)
            running = bool(found and found[1].get("running"))
        try:
            return self._send_words(call, runtime_id, tip, text, how, running)
        except BrokerError as error:
            # Only now did the words go out: a timeout from here on may
            # still have them queued, unlike one while reopening (issue 2522).
            error.submitted = True
            raise

    def _send_words(
        self,
        call: Callable[..., dict],
        runtime_id: str,
        tip: str,
        text: str,
        how: str,
        running: bool,
    ) -> tuple[str, str]:
        if how == "after" or (running and how not in ("auto", "add")):
            status = call(
                "prompt.submit", {"session_id": runtime_id, "text": text, "queued": True}
            ).get("status")
            return ("started" if status in RUNNING_NOW else "queued"), tip
        if running and how == "add":
            try:
                status = call("session.steer", {"session_id": runtime_id, "text": text}).get(
                    "status"
                )
                if str(status or "").lower() != "rejected":
                    return "steered", tip
            except BrokerError as error:
                if not error.unsupported:
                    raise
            # Couldn't add it to the turn: it goes after it, never redirecting it.
            status = call(
                "prompt.submit", {"session_id": runtime_id, "text": text, "queued": True}
            ).get("status")
            return ("started" if status in RUNNING_NOW else "queued"), tip
        if running:
            try:
                status = str(
                    call("session.redirect", {"session_id": runtime_id, "text": text}).get("status")
                    or ""
                )
            except BrokerError as error:
                if not error.unsupported:
                    raise
                status = ""
            if status in ("redirected", "queued"):
                return status, tip
        status = call(
            "prompt.submit", {"session_id": runtime_id, "text": text, "queued": True}
        ).get("status")
        return ("started" if status in RUNNING_NOW else "queued"), tip

    def end_bypass(self, session_id: str) -> None:
        """Turns a session's own approval bypass off between turns (the
        user turned approvals back on for workstreams), reopening it if it
        isn't live, so a turn started in it later asks again. Raises when
        Hermes didn't take it."""
        runtime_id, _, held, _ = self._open(session_id)
        self._set_yolo(runtime_id, False, self._unbound if held else self._dispatch)

    def _set_yolo(self, runtime_id: str, on: bool, call: Callable[[str, dict], dict]) -> None:
        """The session's own approval bypass (Hermes' per-session /yolo, kept
        on its row so a resume keeps it), never the process-wide one: the
        call always names the live session, and Hermes refuses a stale one
        instead of widening it. Turning it on can fail quietly (Hermes keeps
        asking, the safe side); turning it off can't."""
        if not runtime_id:
            raise BrokerError("no session to set approvals on")
        params = {
            "session_id": runtime_id,
            "key": "yolo",
            "value": "on" if on else "off",
            **self._profile_params(),
        }
        if not on_authority(self.api):
            # The authority's session bypass is the one with no scope: there a
            # scope names the profile-wide switch (``global``) and refuses any other.
            params["scope"] = "session"
        try:
            call("config.set", params)
        except Exception as error:
            # A Hermes without config.set never turned it on, so there's nothing to turn off.
            if not on and not (isinstance(error, BrokerError) and error.unsupported):
                raise
            logger.warning(
                "conduit_push: couldn't turn %s approvals in a workstream%s",
                "off" if on else "on",
                "; Hermes still asks" if on else "; Hermes never turned them off",
                exc_info=True,
            )

    def stop(self, session_id: str) -> bool:
        """Interrupts the session's turn; False when it isn't running."""
        found = self.live(session_id)
        if found is None or not found[1].get("running"):
            return False
        runtime_id, record = found
        held = record.get("transport") not in (None, _transport)
        (self._unbound if held else self._dispatch)("session.interrupt", {"session_id": runtime_id})
        return True

    def approvals(self, session_id: str, fresh: bool = False) -> list[dict]:
        """The approvals a live session waits on (``approval.pending``), by
        its stored id; none when it isn't live. Read through the method
        table, so the client showing the chat keeps its stream. On the
        authority, what the broker's own view of the chat heard asked and not
        settled answers, unless ``fresh`` (an Approve tap reads the chat)."""
        if on_authority(self.api):
            if session_id not in self._authority_session_ids():
                return []
            seen = getattr(self.api, "seen_approvals", None)
            if not fresh and callable(seen):
                # The Work panel asks every poll for each row that waits: the
                # view answers without a snapshot on the gateway's loop (notifier #764).
                rows = seen(_transport, self.home, session_id)
                if rows is not None:
                    return rows
            # The snapshot lists the prompts still waiting (and notes them, so
            # answer_approval can name one, and the view answers next time).
            prompts = self._snapshot(session_id).get("prompts")
            return [
                {
                    "request_id": prompt["prompt_id"],
                    "command": prompt.get("command") or "",
                    "description": prompt.get("description") or "",
                }
                for prompt in (prompts if isinstance(prompts, list) else [])
                if isinstance(prompt, dict)
                and prompt.get("kind") == "approval"
                and isinstance(prompt.get("prompt_id"), str)
            ]
        found = self.live(session_id)
        if found is None:
            return []
        rows = self._unbound("approval.pending", {"session_id": found[0]}).get("approvals")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def answer_approval(self, session_id: str, request_id: str, choice: str) -> bool:
        """Answers one approval by its request id (``approval.respond``):
        never another one queued in the same session. False when it's no
        longer waiting."""
        found = self.live(session_id)
        if found is None or not request_id:
            return False
        answer = self._unbound(
            "approval.respond", {"session_id": found[0], "choice": choice, "request_id": request_id}
        )
        return bool(answer.get("resolved"))

    def wake(self, chat_id: str, text: str) -> str:
        """A hidden, queued turn into this bot's Bot Chat, the way Pulse
        sends its turns: reopened through the method table with nothing
        bound, so the app keeps its stream. Hermes' status back."""
        authority = on_authority(self.api)
        methods = {"prompt.submit": None} if authority else self.api._methods
        found = None if authority else self.live(chat_id)
        if authority:
            # Viewed on the broker's own connection, so the app keeps its stream.
            runtime_id = str(self._snapshot(chat_id).get("session_id") or "")
            if not runtime_id:
                raise BrokerError("couldn't reopen the Bot Chat")
        elif found is not None:
            runtime_id = found[0]
        else:
            # Bounded, as the authority's snapshot is: Hermes checks only the
            # chat's tip against sessions.max_resume_messages, so a long Bot
            # Chat a restart closed still takes its wake (issue 2395).
            resumed = self._unbound(
                "session.resume",
                {
                    "session_id": chat_id,
                    "source": "desktop",
                    "omit_messages": True,
                    **self._profile_params(),
                },
            )
            runtime_id = str(resumed.get("session_id") or "")
            if not runtime_id:
                raise BrokerError("couldn't reopen the Bot Chat")
        if "prompt.submit" not in methods:
            raise BrokerError("unknown method prompt.submit", code=-32601)
        from ..chats import turn_surface

        # Its turn is the plugin's own, whichever client has the chat open.
        mark = turn_surface.expect_wake(text)
        try:
            status = str(
                self._unbound(
                    "prompt.submit",
                    {
                        "session_id": runtime_id,
                        "text": text,
                        "display_kind": "hidden",
                        "queued": True,
                    },
                ).get("status")
                or ""
            )
        except BrokerError as error:
            # A submit that timed out may still queue the turn (its thread
            # runs on): the mark stays so that turn counts as the plugin's,
            # as gateway_chats keeps its surface line (notifier#659). It
            # goes only when the send is known not to have gone out.
            if not error.uncertain:
                turn_surface.discard_wake(text, mark)
            raise
        except BaseException:
            turn_surface.discard_wake(text, mark)
            raise
        if status not in WAKE_SENT:
            # Refused (as work_tool._send_wake counts it): no turn answers it.
            turn_surface.discard_wake(text, mark)
        return status
