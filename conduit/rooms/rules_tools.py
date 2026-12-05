"""Enforce per-room choices for tool calls."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any

from .room_choices import NEVER, ChoicesStore, RoomChoices
from .rules_store import RoomTurn

# The tiers are allowlists (decision 9). Use my data adds the room-safe data
# tools (choosing it picks them: there's only free/busy so far, N8); Custom
# adds any the owner picks. Hermes keeps every turn under the profile's own
# toolsets either way.
LOOK_TOOLS = frozenset({"web_search", "web_extract", "x_search", "vision_analyze"})

# Use my data's free/busy (room_free_busy): only when the owner is busy.
FREE_BUSY_TOOL = "conduit_free_busy"

# Data tools that share nothing beyond what a room needs.
DATA_TOOLS: frozenset[str] = frozenset({FREE_BUSY_TOOL})

TIERS: dict[str, frozenset[str]] = {
    "talk": frozenset(),
    "look": LOOK_TOOLS,
    "data": LOOK_TOOLS | DATA_TOOLS,
    "custom": frozenset(),
}

SEARCH_TOOL = "session_search"

# Tool Search's bridge lists tools and calls one by name. Hermes peels the
# bridge before the hooks run (agent/tool_executor), so they see the tool it
# calls by that tool's own name and check it like a direct call. When it
# can't (an error while it checks the call), they see tool_call, and Hermes
# runs the tool it names without asking them again: those names are checked.
BRIDGE_CALL = "tool_call"

BRIDGE_TOOLS = frozenset({"tool_search", "tool_describe", BRIDGE_CALL})

_LEARNING_TOOLS = frozenset({"memory", "skill_manage"})

# Ask me first's tool (room_asks): allowed by the room's share, not its tools.
ASK_TOOL = "conduit_ask_owner"

# Run work's tool (work_tool, Eric 2026-11-07): allowed by the room's Run work, not its tools.
WORK_TOOL = "conduit_room_work"

# A picture sent into the room (Conduit's room files, dashboard/api/rooms.py)
# is looked at with this tool in every tier, Talk only included, so every
# agent in the room can see what was sent to all of them (Eric 2026-11-08).
# Only a file under this host's room-files root; nothing else it could load.
LOOK_TOOL = "vision_analyze"

ROOM_FILES = ("conduit", "room-files")

_RULES = "Blocked by your owner's rules for this group room"

TALK_ONLY_BLOCK = (
    f"{_RULES}: here you talk, without tools. Answer from what you know, or say you can't "
    "look it up here."
)

TALK_SEARCH_BLOCK = (
    f"{_RULES}: here you talk, and searching your owner's past chats is the only tool allowed. "
    "Answer from what you know or find there, or say you can't look it up here."
)

TOOL_BLOCK = f"{_RULES}: {{tool}} isn't one of the tools allowed here."

SEARCH_BLOCK = f"{_RULES}: searching your owner's past chats is off here."

LEARNING_BLOCK = (
    f"{_RULES}: nothing from a room with other people's agents is saved to memory or skills. "
    "What's said here still counts within this room."
)

NEVER_BLOCK = f"{_RULES}: {{tool}} is never used in a room with other people's agents."

ASK_BLOCK = (
    f"{_RULES}: asking your owner is for rooms set to Ask me first, and this one isn't. Follow what "
    "your owner allows you to share here."
)

WORK_BLOCK = (
    f"{_RULES}: your owner hasn't turned on Run work for this room, so no work starts from it. Say "
    "your owner can turn it on for this room, or ask you in your Bot Chat."
)

UNKNOWN_ROOM_BLOCK = (
    "Blocked: the room this turn is in couldn't be read, so your owner's rules for it couldn't "
    "be checked. Answer without tools this time."
)

SESSION_UNREAD_BLOCK = (
    "Blocked for now: this chat's record couldn't be read, so whether your owner's rules for "
    "group rooms apply couldn't be checked. Try the tool again in a moment."
)

UNREADABLE_CHOICES_BLOCK = (
    "Blocked: your owner's choices for this room couldn't be read. Answer without tools this time."
)


def choices_for(turn: RoomTurn, home: Any) -> RoomChoices:
    """The owner's choices for the turn's room: its own, else the defaults
    (also for a room whose id isn't known yet)."""
    store = ChoicesStore(home)
    return store.get(turn.room_id) if turn.room_id else store.defaults()


def allowed_tools(choices: RoomChoices) -> frozenset[str]:
    allowed = set(TIERS.get(choices.tools, frozenset()))
    if choices.tools == "custom":
        allowed |= set(choices.custom_tools)
    if choices.search_chats:
        allowed.add(SEARCH_TOOL)
    if choices.share == "nothing":
        # Busy times are something personal (FREE_BUSY_LINES).
        allowed.discard(FREE_BUSY_TOOL)
    return frozenset(allowed - NEVER - {ASK_TOOL, WORK_TOOL})


def looks_at_room_file(tool_name: Any, args: Any, home: Any) -> bool:
    """Whether the call is ``LOOK_TOOL`` on a file under ``home``'s room-files
    root: a picture sent into a room, which every tier may look at."""
    if str(tool_name or "") != LOOK_TOOL or not isinstance(args, dict) or home is None:
        return False
    source = args.get("image_url")
    if not isinstance(source, str) or not source or "\x00" in source or "://" in source:
        return False
    path = os.path.expanduser(source.strip())
    if not os.path.isabs(path):
        return False
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        return False
    # Conduit uploads without a profile, so the files are the root home's;
    # every profile's are read too, as Linked Rooms carries them (a room
    # names a file the same whichever profile it was uploaded under).
    homes = [Path(home)]
    try:
        from . import room_identity

        homes.append(Path(room_identity.root_home(home)))
    except Exception:
        pass
    for each in list(homes):
        with contextlib.suppress(OSError):
            homes.extend(child for child in (each / "profiles").iterdir() if child.is_dir())
    roots = {os.path.realpath(os.path.join(str(each), *ROOM_FILES)) for each in homes}
    return any(real.startswith(root + os.sep) for root in roots)


def tool_block(
    tool_name: Any, choices: RoomChoices, args: Any = None, home: Any = None
) -> str | None:
    """Why a room turn with other people's agents can't call ``tool_name``
    under ``choices``, or None when it can. ``args``: the call's arguments
    (a ``tool_call`` is checked by the tools it names). ``home``: this
    host's Hermes home, whose room files every tier may look at."""
    name = str(tool_name or "")
    if name == BRIDGE_CALL:
        called_names = _called_names(args)
        called_calls = _called_calls(args)
        for called, called_args in called_calls:
            block = tool_block(called, choices, called_args, home)
            if block is not None:
                return block
        # Only looks at the room's pictures: allowed wherever the bridge is.
        if called_calls and all(
            looks_at_room_file(called, called_args, home) for called, called_args in called_calls
        ):
            return None
        # One whose tool can't be read is let through only where some tool is.
        if not called_names and not allowed_tools(choices):
            return TALK_ONLY_BLOCK
    if name == ASK_TOOL:
        return None if choices.share == "ask" else ASK_BLOCK
    if name == WORK_TOOL:
        return None if choices.run_work else WORK_BLOCK
    if looks_at_room_file(name, args, home):
        return None
    if name in _LEARNING_TOOLS:
        return LEARNING_BLOCK
    if name in NEVER:
        return NEVER_BLOCK.format(tool=name)
    if name == SEARCH_TOOL and not choices.search_chats:
        return SEARCH_BLOCK
    allowed = allowed_tools(choices)
    # Tool Search's bridge reaches the allowed tools Hermes defers behind it.
    if name in allowed or (
        name in BRIDGE_TOOLS and (allowed or choices.share == "ask" or choices.run_work)
    ):
        return None
    if not allowed - {SEARCH_TOOL}:
        return TALK_SEARCH_BLOCK if SEARCH_TOOL in allowed else TALK_ONLY_BLOCK
    return TOOL_BLOCK.format(tool=name or "That tool")


def _called_calls(args: Any) -> list[tuple[str, Any]]:
    """Each call a ``tool_call`` names, with its own arguments when it gives them."""
    if not isinstance(args, dict):
        return []
    calls = args.get("calls")
    if isinstance(calls, str):
        try:
            calls = json.loads(calls)
        except (ValueError, RecursionError):
            calls = None
    if isinstance(calls, dict):
        calls = [calls]
    entries = [*(calls if isinstance(calls, list) else ()), args]
    found = []
    for entry in entries:
        if isinstance(entry, dict) and str(entry.get("name") or "").strip():
            called_args = entry.get("arguments", entry.get("args"))
            if isinstance(called_args, str):
                try:
                    called_args = json.loads(called_args)
                except (ValueError, RecursionError):
                    called_args = None
            found.append((str(entry.get("name")).strip(), called_args))
    return found


def _called_names(args: Any) -> list[str]:
    """The tools a ``tool_call`` names, read as Hermes reads them
    (tools/tool_search_validation): ``calls`` as a list, one call or JSON
    text, else the single ``name``. Both are read, so neither slips by."""
    if not isinstance(args, dict):
        return []
    calls = args.get("calls")
    if isinstance(calls, str):
        try:
            calls = json.loads(calls)
        except (ValueError, RecursionError):
            calls = None
    if isinstance(calls, dict):
        calls = [calls]
    entries = [*(calls if isinstance(calls, list) else ()), args]
    names = (str(entry.get("name") or "").strip() for entry in entries if isinstance(entry, dict))
    return [name for name in names if name]
