"""Validate member bridge requests and shape replies."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from typing import Any

from . import room_bridge, room_links


def bind(root: Any, link_id: str, scope: Mapping[str, Any]) -> None:
    """Lets the Link ``link_id`` carry requests whose grants are for
    ``scope`` (``home_install_id``, ``room_id``, ``member_id``,
    ``target_profile``): N5 binds it when this installation's agent joins a
    room over the Link. ValueError for what isn't a scope or a Link's id."""
    checked = room_bridge.checked_scope(scope)
    if checked is None:
        raise ValueError("That isn't a room grant's scope")
    if not room_links._is_id(link_id):
        raise ValueError("That isn't a Link's id")
    with room_bridge.Store(root).update() as state:
        scopes = state["member"]["bindings"].setdefault(link_id, [])
        if checked not in scopes:
            scopes.append(checked)


def unbind(root: Any, link_id: str, scope: Mapping[str, Any] | None = None) -> None:
    """Ends one of the Link's bindings, or all of them with no ``scope``."""
    with room_bridge.Store(root).update() as state:
        bindings = state["member"]["bindings"]
        kept = (
            []
            if scope is None
            else [bound for bound in bindings.get(link_id, []) if bound != dict(scope)]
        )
        if kept:
            bindings[link_id] = kept
        else:
            bindings.pop(link_id, None)


PASS = "(pass)"

NOTICE = "I've used all my turns in this room for today, so I'll sit out until tomorrow."

REFUSED = "This agent's Hermes refused the request."

_MESSAGES = {
    "not_found": "This agent's Hermes doesn't take that request from a room.",
    "room_approval_elsewhere": "This agent's approvals are answered by its owner, on their own Hermes.",
    "invalid_room_grant": "Room authorization is invalid or expired.",
    "invalid_room_dispatch": "The dispatch isn't one this agent's Hermes takes from a room.",
    "member_unavailable": "This agent's Hermes didn't answer.",
}

# Hermes' client reads these codes from an invalid_room_dispatch's message
# (tui_gateway/hosted_room_peer_http._LEGACY_DISPATCH_MESSAGE_CODES): its
# API server says a grant that doesn't cover the dispatch that way. The
# message stays on this host, so the code goes as the client would read it.
_DISPATCH_MESSAGE_CODES = (
    ("room grant", "invalid_room_grant"),
    ("capability catalog changed", "room_capability_catalog_changed"),
    ("execution policy changed", "room_execution_policy_changed"),
)

# A member's turn prompt, as Hermes builds it
# (gateway/hosted_room_discussion._build_prompt), and its mention rule
# (_MENTION_RE, compared casefolded; @all and @everyone mention everyone).
_OPENING = re.compile(
    r'\[Discussion: ".*?"\] You are @([A-Za-z0-9][A-Za-z0-9._:-]*), one participant with '
)

_NEW = "\n\nNew messages in this thread since your last turn (oldest first):"

_RULES = "\n\nRules for this Discussion:\n"

_AUTHOR = re.compile(r"  (?:User \(user\)|@([A-Za-z0-9][A-Za-z0-9._:-]*)): ")

_MENTION = re.compile(r"@([A-Za-z0-9][A-Za-z0-9._:-]*)", re.IGNORECASE)

_EVERYONE = frozenset({"all", "everyone"})


def asked(prompt: Any) -> bool | None:
    """Whether a new message in a room turn's prompt mentions the agent it's
    for (the agent's own messages aside), by Hermes' mention rule; None for
    a prompt that isn't one Hermes builds."""
    if not isinstance(prompt, str):
        return None
    opening, start, end = _OPENING.match(prompt), prompt.find(_NEW), prompt.rfind(_RULES)
    if opening is None or start < 0 or end < start:
        return None
    me, section = opening.group(1).casefold(), prompt[start + len(_NEW) : end]
    if section and not section.startswith("\n"):
        return None
    own = False
    # A message is a line with two spaces and its author; the lines after
    # it without them are the rest of its text.
    for line in section.split("\n")[1:]:
        author = _AUTHOR.match(line)
        if author is not None:
            own = author.group(1) is not None and author.group(1).casefold() == me
            line = line[author.end() :]
        if not own and any(
            match.group(1).casefold() in (me, *_EVERYONE) for match in _MENTION.finditer(line)
        ):
            return True
    return False


def _key_of(fields: Mapping[str, Any]) -> str | None:
    """The Idempotency-Key Hermes' client sends with a dispatch."""
    task_id, generation = fields.get("task_id"), fields.get("execution_generation")
    if not isinstance(task_id, str) or type(generation) is not int:
        return None
    return f"room:{task_id}:{generation}"


def _pass_id(link_id: str, key: str) -> str:
    """A pass or notice run's id: from the Link and the key, so asking again gets the same run."""
    return "run_" + hashlib.sha256(f"{link_id}\0{key}".encode()).hexdigest()[:32]


def _error(code: str) -> dict:
    return {"error": {"code": code, "message": _MESSAGES[code]}}


def _refused(reply: Callable[..., dict], status: int | None, answer: dict) -> dict:
    """Hermes' refusal with its status and code, as its client reads them,
    never its text; anything else, no answer included, is 503, which
    Hermes' client takes as one it can ask again, never as a turn that
    wasn't admitted."""
    if status is None or not 400 <= status < 600:
        return reply(503, _error("member_unavailable"))
    error = answer.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not room_bridge.CODE.fullmatch(code):
        return reply(status, {"error": {"message": REFUSED}})
    if code == "invalid_room_dispatch" and isinstance(error, dict):
        message = str(error.get("message") or "").lower()
        code = next((read for needle, read in _DISPATCH_MESSAGE_CODES if needle in message), code)
    return reply(status, {"error": {"code": code, "message": REFUSED}})


def _passed(
    reply: Callable[..., dict], status: int | None, answer: dict, names: tuple[str, ...]
) -> dict:
    """A 2xx's ``names``, and only those; a refusal as _refused has it."""
    if status is not None and 200 <= status < 300:
        return reply(status, {name: answer[name] for name in names if name in answer})
    return _refused(reply, status, answer)
