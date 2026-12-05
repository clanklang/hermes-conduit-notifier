"""Parse the home bridge wire protocol and sanitize replies."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from . import room_bridge, room_envelope

MAX_OUTPUT_BYTES = 64 * 1024

MAX_ERROR_BYTES = 4096

STOPPED = "The turn was stopped on {name}'s Hermes."

REFUSED = "The member's Hermes refused the request."

_MESSAGES = {
    "invalid_host": "This bridge answers only requests made to its own address on this host.",
    "not_found": "This bridge doesn't carry that request.",
    "invalid_request": "This bridge couldn't read that request.",
    "request_too_large": "That request is larger than this bridge carries.",
    "room_grant_required": "This bridge carries only requests with a room's own grant.",
    "room_approval_elsewhere": "The member's approvals are answered by its owner, on their own Hermes.",
    "invalid_room_dispatch": "That dispatch isn't one this bridge carries.",
    "invalid_room_grant": "This Hermes isn't linked with the member's Hermes.",
    "member_unavailable": "The member's Hermes didn't answer.",
}

_TARGET = re.compile(
    r"/l/(?P<link>[A-Za-z0-9_-]{1,48})/p/(?P<profile>[a-z0-9][a-z0-9_-]{0,63})(?P<path>/[^?#]*)"
)

_GRANT = re.compile(rf"HermesRoom ([\x21-\x7e]{{1,{room_bridge.MAX_GRANT_BYTES}}})")

_KEY = re.compile(rf"[\x21-\x7e]{{1,{room_bridge.MAX_KEY_CHARS}}}")


class _Answered(Exception):
    """An answer to give now, from deep in a request's handling."""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(status)
        self.status, self.body = status, body


@dataclass(frozen=True)
class _Asking:
    """Who a request is for: the Link and its name, the member's profile,
    and the request's grant and the scope its payload says it's for."""

    link: str
    name: str
    profile: str
    grant: str = field(repr=False)
    scope: dict | None

    @property
    def digest(self) -> str:
        return _digest(self.grant)


@dataclass
class _Asked:
    """A request left for the member, and its answer when it comes."""

    asking: _Asking
    route: str
    run: str | None
    key: str | None
    at: float
    waiting: bool = True
    answer: tuple[int, dict, dict | None] | None = None
    event: threading.Event = field(default_factory=threading.Event)


def _apply(run: dict, seq: int, shown: dict, now: float) -> None:
    """A status the member sent, onto the run it's for: one older than the
    last, or for a run that ended here, changes nothing."""
    if run["ended"] is not None or seq <= run["seq"]:
        return
    if shown["status"] == "cancelled":
        # The home's own Stop ends the run here first, so this cancel is
        # another's: it reads interrupted, which gives Hermes a reply to
        # settle (the member sends those so already).
        shown = {"status": "interrupted", "error": STOPPED.format(name=run["name"])}
    run.update(seq=seq, heard=now, shown=shown)
    if shown["status"] in room_bridge.ENDED:
        run["ended"] = now


def _shown(value: Any) -> dict | None:
    """A run's status as the member sent it, with only what Hermes' client
    reads: a completed run's reply, a failure's sentence. None for one whose
    status Hermes' client wouldn't know."""
    status = value.get("status") if isinstance(value, Mapping) else None
    if not isinstance(status, str) or (
        status not in room_bridge.ACTIVE and status not in room_bridge.ENDED
    ):
        return None
    shown = {"status": status}
    output, error = value.get("output"), value.get("error")
    if status == "completed" and isinstance(output, str):
        shown["output"] = room_bridge.cut(output, MAX_OUTPUT_BYTES)
    if status in ("failed", "interrupted") and isinstance(error, str):
        shown["error"] = room_bridge.cut(error, MAX_ERROR_BYTES)
    return shown


def _response(body: Any) -> tuple[str, int, dict, dict | None] | None:
    """A roomlink.response's request id, status, body and run, or None."""
    if (
        not isinstance(body, dict)
        or type(body.get("v")) is not int
        or body["v"] != room_bridge.VERSION
    ):
        return None
    re_id, status, answer, run = (
        body.get("re"),
        body.get("status"),
        body.get("body"),
        body.get("run"),
    )
    if (
        not isinstance(re_id, str)
        or type(status) is not int
        or not isinstance(answer, dict)
        or not (run is None or isinstance(run, dict))
    ):
        return None
    return re_id, status, answer, run


def _status(body: Any) -> tuple[str, int, dict] | None:
    """A roomlink.status's run, seq and status, or None."""
    if (
        not isinstance(body, dict)
        or type(body.get("v")) is not int
        or body["v"] != room_bridge.VERSION
    ):
        return None
    run_id, seq, shown = body.get("run_id"), body.get("seq"), _shown(body)
    if not _is_run_id(run_id) or type(seq) is not int or seq < 1 or shown is None:
        return None
    return run_id, seq, shown


def _passed(status: int, answer: dict, names: tuple[str, ...]) -> tuple[int, dict]:
    """A 2xx's ``names``, and only those; a refusal as _refused has it."""
    if 200 <= status < 300:
        return status, {name: answer[name] for name in names if name in answer}
    return _refused(status, answer)


def _refused(status: int, answer: dict) -> tuple[int, dict]:
    """The member's refusal: its status and code, as Hermes' client reads
    them, with this side's sentence. Anything that isn't a refusal is 503,
    which Hermes' client asks again, never a turn that wasn't admitted."""
    if not 400 <= status < 600:
        return 503, _error("member_unavailable")
    error = answer.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not room_bridge.CODE.fullmatch(code):
        return status, {"error": {"message": REFUSED}}
    return status, {"error": {"code": code, "message": REFUSED}}


def _outgoing(link_id: str, profile: str, path: str, grant: str, now: float) -> dict:
    """A stop or revoke for the outbox, with the message id it keeps, so
    sending it again is the same envelope to the member."""
    return {
        "id": room_envelope.new_message_id(),
        "link": link_id,
        "at": now,
        "request": {
            "v": room_bridge.VERSION,
            "profile": profile,
            "method": "POST",
            "path": path,
            "grant": grant,
        },
    }


def _admission_status(answer: dict) -> str:
    status = answer.get("status")
    return status if isinstance(status, str) and room_bridge.CODE.fullmatch(status) else "started"


def _takes(entry: Mapping[str, Any], asking: _Asking) -> bool:
    """Whether a run, or the admission kept for it, is this side's to answer
    the request for: it's for the request's profile, and the member took the
    request's grant for it."""
    return entry["profile"] == asking.profile and asking.digest in entry["grants"]


def _take(entry: dict, digest: str) -> None:
    if digest not in entry["grants"]:
        entry["grants"].append(digest)


def _digest(grant: str) -> str:
    """How a run keeps a grant the member took for it."""
    return hashlib.sha256(grant.encode("utf-8", "replace")).hexdigest()


def _is_run_id(value: Any) -> bool:
    return isinstance(value, str) and room_bridge.RUN_ID.fullmatch(value) is not None


def _one(headers: Any, name: str) -> str | None:
    """The header's value when the request has it once, else None."""
    values = headers.get_all(name) or []
    return values[0] if len(values) == 1 else None


def _grant(headers: Any) -> str | None:
    value = _one(headers, "Authorization")
    found = _GRANT.fullmatch(value) if value is not None else None
    return found.group(1) if found is not None else None


def _json(body: bytes) -> dict:
    if not body:
        return {}
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        raise _Answered(400, _error("invalid_request")) from None
    if not isinstance(value, dict):
        raise _Answered(400, _error("invalid_request"))
    return value


def _error(code: str, message: str | None = None) -> dict:
    return {"error": {"code": code, "message": message or _MESSAGES[code]}}
