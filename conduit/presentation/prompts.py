"""Prompt creation, phone responses, and retention."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any, NotRequired, TypedDict

from .protocol import (
    _INSTALLATION,
    _PROMPT_ID,
    _SESSION_KEY_CONTROL,
    CARD_DEVICE_RECENT_S,
    DEFAULT_TTL_MINUTES,
    FINISHED_TTL_S,
    HOUR_S,
    LINK_ASK_FEATURE,
    MAPS_MODES,
    MAX_ACTION_LABEL_CHARS,
    MAX_EDIT_TEXT_CHARS,
    MAX_LINK_ID_CHARS,
    MAX_MAPS_TO_CHARS,
    MAX_PC_ID_CHARS,
    MAX_PREVIEW_CHARS,
    MAX_PROMPTS,
    MAX_ROOM_ANSWERS_KEPT,
    MAX_ROOM_ANSWERS_KEPT_ALL,
    MAX_ROOM_ASKS_SHOWN,
    MAX_ROOM_ASKS_WAITING,
    MAX_ROOM_ID_CHARS,
    MAX_ROOM_NAME_CHARS,
    MAX_SPOKEN_YES,
    MAX_SPOKEN_YES_CHARS,
    MAX_TITLE_CHARS,
    MAX_TTL_MINUTES,
    MAX_WAITING,
    NAVIGATE_FEATURE,
    OUTCOMES,
    PC_ASK_FEATURE,
    PC_VIA,
    PER_HOUR,
    ROOM_ASK_FEATURE,
    ROOM_ASKS_ALL_PER_HOUR,
    ROOM_ASKS_PER_HOUR,
    ROOM_WORK_FEATURE,
    STATES,
    VIAS,
    PresentError,
    StateLock,
    _line,
    _session_key,
    _text,
)

_PUBLIC = (
    "id",
    "title",
    "preview",
    "action_label",
    "spoken_yes",
    "session_id",
    "created_at",
    "expires_at",
)


class RoomPrompt(TypedDict):
    id: str
    name: str
    work: NotRequired[bool]


def keep_prompt(
    locked: StateLock,
    clock: Callable[[], float],
    title: Any,
    preview: Any,
    action_label: Any = None,
    *,
    spoken_yes: Any = None,
    session_id: Any = None,
    ttl_minutes: Any = None,
    maps: Any = None,
    room: RoomPrompt | None = None,
    link: dict[str, Any] | None = None,
    pc: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """A prompt kept for the phone, and whether it's new: a room's ask
    whose question is still waiting in that room is returned instead.
    Everything is checked and kept under one lock."""
    clean_title = _line(title, MAX_TITLE_CHARS + 1)
    if not clean_title:
        raise PresentError("no_title", 'Give a short title, like "Send to Mei?".')
    if len(clean_title) > MAX_TITLE_CHARS:
        raise PresentError("too_long", f"title is at most {MAX_TITLE_CHARS} characters.")
    clean_preview = _text(preview, MAX_PREVIEW_CHARS + 1)
    if not clean_preview:
        raise PresentError("no_preview", "Give a preview of exactly what will happen (Markdown).")
    if len(clean_preview) > MAX_PREVIEW_CHARS:
        raise PresentError("too_long", f"preview is at most {MAX_PREVIEW_CHARS} characters.")
    label = (
        _line(action_label, MAX_ACTION_LABEL_CHARS + 1) if action_label is not None else "Confirm"
    )
    if not label:
        raise PresentError("invalid", 'action_label is a short button label, like "Send".')
    if len(label) > MAX_ACTION_LABEL_CHARS:
        raise PresentError(
            "too_long", f"action_label is at most {MAX_ACTION_LABEL_CHARS} characters."
        )
    phrases = _spoken_yes(spoken_yes)
    if ttl_minutes is None:
        ttl_minutes = DEFAULT_TTL_MINUTES
    if (
        isinstance(ttl_minutes, bool)
        or not isinstance(ttl_minutes, (int, float))
        or not 1 <= ttl_minutes <= MAX_TTL_MINUTES
    ):
        raise PresentError("invalid", f"ttl_minutes is 1 to {MAX_TTL_MINUTES}.")
    session = _session_key(session_id)
    navigate = None
    if maps is not None:
        navigate = _maps(maps)
        if navigate is None:
            raise PresentError("invalid", "maps is {to, mode} with a place and a travel mode.")
    with locked() as state:
        now = clock()
        if room is not None:
            same = _room_waiting(
                state, room["id"], clean_title, clean_preview, work=bool(room.get("work"))
            )
            if same is not None:
                return _shown(same), False
            feature = ROOM_WORK_FEATURE if room.get("work") else ROOM_ASK_FEATURE
            if not any(
                feature in device.get("features", [])
                and now - device["seen_at"] < CARD_DEVICE_RECENT_S
                for device in state["devices"].values()
            ):
                raise PresentError(
                    "no_device",
                    "No Conduit that shows a room's asks has connected to this "
                    "Hermes profile recently.",
                )
            if len(_room_waiting(state, room["id"])) >= MAX_ROOM_ASKS_WAITING:
                raise PresentError(
                    "too_many", f"{MAX_ROOM_ASKS_WAITING} asks from this room are still waiting."
                )
            # No more than the phone shows, so every ask kept is one the owner sees.
            if (
                sum(
                    prompt["status"] == "waiting" and _elsewhere(prompt)
                    for prompt in state["prompts"]
                )
                >= MAX_ROOM_ASKS_SHOWN
            ):
                raise PresentError(
                    "too_many", f"{MAX_ROOM_ASKS_SHOWN} asks from rooms are still waiting."
                )
            # A room's own budget, apart from the owner's own prompts: its agent is steered by other people.
            recent = [at for at in state["room_asked"].get(room["id"], []) if now - at < HOUR_S]
            if len(recent) >= ROOM_ASKS_PER_HOUR:
                raise PresentError(
                    "rate_limited", f"This room asked {ROOM_ASKS_PER_HOUR} times this hour."
                )
            if (
                sum(now - at < HOUR_S for times in state["room_asked"].values() for at in times)
                >= ROOM_ASKS_ALL_PER_HOUR
            ):
                raise PresentError(
                    "rate_limited", f"Rooms asked {ROOM_ASKS_ALL_PER_HOUR} times this hour."
                )
        elif link is not None:
            if not any(
                LINK_ASK_FEATURE in device.get("features", [])
                and now - device["seen_at"] < CARD_DEVICE_RECENT_S
                for device in state["devices"].values()
            ):
                raise PresentError(
                    "no_device",
                    "No Conduit that shows a Link's asks has connected to this "
                    "Hermes profile recently.",
                )
            if (
                sum(
                    prompt["status"] == "waiting" and _elsewhere(prompt)
                    for prompt in state["prompts"]
                )
                >= MAX_ROOM_ASKS_SHOWN
            ):
                raise PresentError("too_many", f"{MAX_ROOM_ASKS_SHOWN} asks are still waiting.")
        elif not state["devices"]:
            raise PresentError(
                "no_device",
                "No Conduit that shows confirm prompts has connected to this Hermes profile yet.",
            )
        elif pc is not None:
            if not any(
                PC_ASK_FEATURE in device.get("features", [])
                and now - device["seen_at"] < CARD_DEVICE_RECENT_S
                for device in state["devices"].values()
            ):
                raise PresentError(
                    "no_device",
                    "No Conduit that shows a computer's asks has connected to this "
                    "Hermes profile recently.",
                )
            # Its own cap, with a room's asks: a chat asks once and waits for the answer.
            if (
                sum(
                    prompt["status"] == "waiting" and _elsewhere(prompt)
                    for prompt in state["prompts"]
                )
                >= MAX_ROOM_ASKS_SHOWN
            ):
                raise PresentError("too_many", f"{MAX_ROOM_ASKS_SHOWN} asks are still waiting.")
        else:
            recent = [at for at in state["asked"] if now - at < HOUR_S]
            if len(recent) >= PER_HOUR:
                raise PresentError(
                    "rate_limited",
                    "Too many confirm prompts this hour. Ask the user in chat instead.",
                )
        # A room's asks have their own caps, so they never crowd out the owner's own prompts.
        if (
            room is None
            and link is None
            and pc is None
            and sum(
                prompt["status"] == "waiting" and not _elsewhere(prompt)
                for prompt in state["prompts"]
            )
            >= MAX_WAITING
        ):
            raise PresentError(
                "too_many", "Too many prompts are still waiting. Cancel ones you no longer need."
            )
        created = int(now)
        prompt = {
            "id": secrets.token_urlsafe(12),
            "title": clean_title,
            "preview": clean_preview,
            "action_label": label,
            "spoken_yes": phrases,
            "session_id": session,
            "created_at": created,
            "expires_at": created + int(ttl_minutes * 60),
            "status": "waiting",
            "reported": False,
        }
        if navigate is not None:
            prompt["maps"] = navigate
        if room is not None:
            prompt["room"] = room
        if link is not None:
            prompt["link"] = link
        if pc is not None:
            prompt["pc"] = pc
        state["prompts"].append(prompt)
        _trim_prompts(state)
        if room is not None:
            state["room_asked"][room["id"]] = ([*recent, now])[-ROOM_ASKS_PER_HOUR:]
        elif link is None and pc is None:
            state["asked"] = ([*recent, now])[-PER_HOUR:]
        return _shown(prompt), True


def _spoken_yes(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_SPOKEN_YES:
        raise PresentError(
            "invalid", f"spoken_yes is a list of up to {MAX_SPOKEN_YES} short phrases."
        )
    phrases: list[str] = []
    for item in value:
        phrase = _line(item, MAX_SPOKEN_YES_CHARS + 1)
        if not phrase or len(phrase) > MAX_SPOKEN_YES_CHARS:
            raise PresentError(
                "invalid",
                f"Each spoken_yes phrase is short text (up to {MAX_SPOKEN_YES_CHARS} "
                'characters), like "send it".',
            )
        if phrase.casefold() not in (kept.casefold() for kept in phrases):
            phrases.append(phrase)
    return phrases


def _find(state: dict[str, Any], prompt_id: Any) -> dict[str, Any] | None:
    if not isinstance(prompt_id, str):
        return None
    return next((prompt for prompt in state["prompts"] if prompt["id"] == prompt_id), None)


def _public(prompt: dict[str, Any]) -> dict[str, Any]:
    """A waiting prompt as the phone shows it."""
    public = {key: prompt[key] for key in _PUBLIC}
    if prompt.get("maps"):
        public["maps"] = prompt["maps"]
    if prompt.get("room"):
        public["room"] = prompt["room"]
    if prompt.get("link"):
        public["link"] = prompt["link"]
    if prompt.get("pc"):
        public["pc"] = {key: prompt["pc"][key] for key in ("computer", "name", "bot")}
    return public


def _room_waiting(
    state: dict[str, Any],
    room_id: str,
    title: str | None = None,
    preview: str | None = None,
    work: bool = False,
) -> Any:
    """A room's waiting asks, or the one asking ``title`` (case-folded) to share exactly ``preview`` (to start
    exactly ``preview``, for a ``work`` ask), or None: a yes covers only what the owner saw."""
    waiting = [
        prompt
        for prompt in state["prompts"]
        if prompt.get("room", {}).get("id") == room_id and prompt["status"] == "waiting"
    ]
    if title is None:
        return waiting
    return next(
        (
            prompt
            for prompt in waiting
            if prompt["title"].casefold() == title.casefold()
            and prompt["preview"] == preview
            and bool(prompt["room"].get("work")) == work
        ),
        None,
    )


def _room(value: Any) -> RoomPrompt | None:
    """A room's ask's room: its id and name, on one line each."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        return None
    room_id = value["id"].strip()
    if not room_id or len(room_id) > MAX_ROOM_ID_CHARS or _SESSION_KEY_CONTROL.search(room_id):
        return None
    room: RoomPrompt = {
        "id": room_id,
        "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "a room",
    }
    if value.get("work") is True:
        room["work"] = True  # a work ask (ask_room_work), never a share
    return room


def _link(value: Any) -> dict[str, Any] | None:
    """A Link's ask's Link: its id, name and whether there's an answer to share."""
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or not isinstance(value.get("share"), bool)
    ):
        return None
    link_id = value["id"].strip()
    if not link_id or len(link_id) > MAX_LINK_ID_CHARS or _SESSION_KEY_CONTROL.search(link_id):
        return None
    return {
        "id": link_id,
        "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "Someone",
        "share": value["share"],
    }


def _elsewhere(prompt: dict[str, Any]) -> bool:
    """Whether a prompt is a room's, a Link's or a computer's ask, which never reaches a private chat."""
    return bool(prompt.get("room") or prompt.get("link") or prompt.get("pc"))


def _pc(value: Any) -> dict[str, str] | None:
    """A computer's ask's computer (its id and name), the bot asking and the request it holds up."""
    if not isinstance(value, dict):
        return None
    ids = []
    for key in ("computer", "request"):
        item = value.get(key)
        if (
            not isinstance(item, str)
            or not item.strip()
            or len(item) > MAX_PC_ID_CHARS
            or _SESSION_KEY_CONTROL.search(item)
        ):
            return None
        ids.append(item.strip())
    return {
        "computer": ids[0],
        "request": ids[1],
        "name": _line(value.get("name"), MAX_ROOM_NAME_CHARS) or "Computer",
        "bot": _line(value.get("bot"), MAX_ROOM_NAME_CHARS),
    }


def _pc_status(prompt: dict[str, Any]) -> str:
    return (
        prompt["status"]
        if prompt["status"] in ("waiting", "confirmed", "declined", "expired")
        else "cancelled"
    )


def _maps(value: Any) -> dict[str, str] | None:
    """Where a navigate prompt goes, cleaned, or None when it's malformed."""
    if not isinstance(value, dict):
        return None
    to = _line(value.get("to"), MAX_MAPS_TO_CHARS + 1)
    mode = value.get("mode", "driving")
    if not to or len(to) > MAX_MAPS_TO_CHARS or mode not in MAPS_MODES:
        return None
    return {"to": to, "mode": mode}


def _shown(prompt: dict[str, Any]) -> dict[str, Any]:
    """A prompt as the agent reads it."""
    shown = {
        key: prompt[key]
        for key in ("id", "title", "action_label", "status", "created_at", "expires_at")
    }
    for key in ("via", "edit_text", "device", "finished_at"):
        if prompt.get(key) not in (None, ""):
            shown[key] = prompt[key]
    return shown


def _take_result(
    state: dict[str, Any], installation: str, features: list[str], result: Any, now: float
) -> None:
    """A phone's answer to a waiting prompt; anything else is ignored."""
    if not isinstance(result, dict):
        return
    prompt_id = result.get("id")
    outcome = result.get("outcome")
    via = result.get("via", "tap")
    if (
        not isinstance(prompt_id, str)
        or not _PROMPT_ID.match(prompt_id)
        or outcome not in OUTCOMES
        or via not in VIAS
    ):
        return
    prompt = _find(state, prompt_id)
    if prompt is None or prompt["status"] != "waiting":
        return
    # A Go prompt is answered only by a Conduit that opens Maps (it's the only
    # one that gets it).
    if prompt.get("maps") and NAVIGATE_FEATURE not in features:
        return
    if prompt.get("room") and ROOM_ASK_FEATURE not in features:
        return
    if prompt.get("room", {}).get("work") and ROOM_WORK_FEATURE not in features:
        return
    if prompt.get("link") and LINK_ASK_FEATURE not in features:
        return
    if prompt.get("pc") and PC_ASK_FEATURE not in features:
        return
    # Nothing to share on a question: only Say instead or Don't share.
    if prompt.get("link") and outcome == "confirmed" and not prompt["link"]["share"]:
        return
    # Conduit opens Maps by itself, and only as a yes to a Go prompt.
    if via == "auto" and (outcome != "confirmed" or not prompt.get("maps")):
        return
    if prompt.get("pc"):
        # Only Allow lets the chat in; anything else is a no. Nobody reads it as an outcome.
        prompt.update(
            status="confirmed" if outcome == "confirmed" else "declined",
            via=via,
            device=installation,
            finished_at=int(now),
            reported=True,
        )
        return
    prompt.update(
        status=outcome, via=via, device=installation, finished_at=int(now), reported=False
    )
    if outcome == "edit":
        edit_text = _text(result.get("edit_text"), MAX_EDIT_TEXT_CHARS)
        if edit_text:
            prompt["edit_text"] = edit_text


def _trim_prompts(state: dict[str, Any]) -> None:
    """Keeps the newest prompts; finished ones go first, those already reported before the rest, never a waiting
    one or a room's answer its agent hasn't heard (it lasts its week, as one of the newest unheard: _trim_unheard)."""
    _trim_unheard(state)
    prompts = state["prompts"]
    extra = len(prompts) - MAX_PROMPTS
    if extra <= 0:
        return
    done = [
        prompt
        for prompt in prompts
        if prompt["status"] != "waiting" and not (_elsewhere(prompt) and not prompt["reported"])
    ]
    finished = [prompt["id"] for prompt in sorted(done, key=lambda prompt: not prompt["reported"])][
        :extra
    ]
    state["prompts"] = [prompt for prompt in prompts if prompt["id"] not in finished]


def _trim_unheard(state: dict[str, Any]) -> None:
    """Keeps the newest MAX_ROOM_ANSWERS_KEPT answers a room's agent hasn't heard, and the newest
    MAX_ROOM_ANSWERS_KEPT_ALL across rooms."""
    # A computer's ask is read by its tool, never heard.
    unheard = sorted(
        (
            prompt
            for prompt in state["prompts"]
            if _elsewhere(prompt)
            and not prompt.get("pc")
            and prompt["status"] != "waiting"
            and not prompt["reported"]
        ),
        key=lambda prompt: prompt.get("finished_at", prompt["created_at"]),
        reverse=True,
    )
    kept: dict[str, int] = {}
    dropped = set()
    for prompt in unheard:
        room_id = prompt["room"]["id"] if prompt.get("room") else f"link:{prompt['link']['id']}"
        if (
            kept.get(room_id, 0) >= MAX_ROOM_ANSWERS_KEPT
            or sum(kept.values()) >= MAX_ROOM_ANSWERS_KEPT_ALL
        ):
            dropped.add(prompt["id"])
        else:
            kept[room_id] = kept.get(room_id, 0) + 1
    if dropped:
        state["prompts"] = [prompt for prompt in state["prompts"] if prompt["id"] not in dropped]


def _prompt(raw: Any, now: float) -> dict[str, Any] | None:
    """A well-formed prompt from disk, expired when its time ran out, or None
    when it's malformed or too old to keep."""
    if not isinstance(raw, dict):
        return None
    prompt_id, status = raw.get("id"), raw.get("status")
    created, expires = raw.get("created_at"), raw.get("expires_at")
    if (
        not isinstance(prompt_id, str)
        or not _PROMPT_ID.match(prompt_id)
        or status not in STATES
        or not isinstance(raw.get("title"), str)
        or not isinstance(raw.get("preview"), str)
        or not isinstance(raw.get("action_label"), str)
        or not all(
            isinstance(value, int) and not isinstance(value, bool) for value in (created, expires)
        )
    ):
        return None
    spoken = raw.get("spoken_yes")
    prompt: dict[str, Any] = {
        # Cleaned again on the way out, as on the way in: the file is text
        # anyone with the account could edit.
        "id": prompt_id,
        "title": _line(raw["title"], MAX_TITLE_CHARS),
        "preview": _text(raw["preview"], MAX_PREVIEW_CHARS),
        "action_label": _line(raw["action_label"], MAX_ACTION_LABEL_CHARS) or "Confirm",
        "spoken_yes": [
            phrase for phrase in (_line(item, MAX_SPOKEN_YES_CHARS) for item in spoken) if phrase
        ][:MAX_SPOKEN_YES]
        if isinstance(spoken, list)
        else [],
        "session_id": _session_key(raw.get("session_id")),
        "created_at": created,
        "expires_at": expires,
        "status": status,
        "reported": raw.get("reported") is True,
    }
    if raw.get("maps") is not None:
        navigate = _maps(raw.get("maps"))
        if navigate is not None:
            prompt["maps"] = navigate
    if raw.get("room") is not None:
        # One whose room can't be read is dropped, not kept as a plain prompt a private chat would hear.
        room = _room(raw["room"])
        if room is None or not prompt["session_id"]:
            return None
        prompt["room"] = room
    if raw.get("link") is not None:
        link = _link(raw["link"])
        if link is None:
            return None
        prompt["link"] = link
    if raw.get("pc") is not None:
        pc = _pc(raw["pc"])
        if pc is None:
            return None
        prompt["pc"] = pc
    # A computer's own ask may be answered on the computer itself.
    if raw.get("via") in VIAS or (raw.get("via") == PC_VIA and "pc" in prompt):
        prompt["via"] = raw["via"]
    edit_text = _text(raw.get("edit_text"), MAX_EDIT_TEXT_CHARS)
    if edit_text:
        prompt["edit_text"] = edit_text
    device = raw.get("device")
    if isinstance(device, str) and _INSTALLATION.match(device):
        prompt["device"] = device
    finished = raw.get("finished_at")
    if isinstance(finished, int) and not isinstance(finished, bool):
        prompt["finished_at"] = finished
    if status == "waiting" and now >= expires:
        # Nobody answered in time: the agent learns it as a no.
        # A computer's ask is read by its tool, never heard as an outcome.
        prompt.update(status="expired", finished_at=expires, reported="pc" in prompt)
    if prompt["status"] != "waiting" and now - prompt.get("finished_at", expires) > FINISHED_TTL_S:
        return None
    return prompt
