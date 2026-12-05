"""Resolve Bot Chat identity and policy for a profile."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_store


def policy(runtime: ModuleType, home: Path | None = None) -> str:
    """This bot's setting: on (lookups) unless the user turned it off or
    picked strict or open (M3: on for every bot where workstreams can run). A registry that exists but can't
    be read is "strict": the coordinator's limits hold until it can be read
    again."""
    home = home or runtime._home()
    if home is None:
        return "off"
    if not work_store.exists(home):
        # The default holds only where workstreams can run: a bot the user
        # never set up keeps its Bot Chat's tools on a Hermes that can't.
        return "off" if work_broker.unavailable_reason() else work_store.DEFAULT_POLICY
    key = str(home)
    now = time.monotonic()
    hit = runtime._policy_cache.get(key)
    if hit and now - hit[0] < runtime.POLICY_CACHE_S:
        return hit[1]
    try:
        value = work_store.Store(home).policy()
    except Exception:
        runtime.logger.warning(
            "conduit_push: couldn't read the work registry; holding the Bot Chat to strict",
            exc_info=True,
        )
        return "strict"
    runtime._policy_cache[key] = (now, value)
    return value


def quick_steps(runtime: ModuleType, home: Path) -> int:
    """The steps this bot's Quick Things Here turn does in the Bot Chat
    (work_store.QUICK_STEPS; the default when it can't be read)."""
    key = str(home)
    now = time.monotonic()
    hit = runtime._quick_steps_cache.get(key)
    if hit and now - hit[0] < runtime.POLICY_CACHE_S:
        return hit[1]
    try:
        value = (
            work_store.Store(home).quick_steps() if work_store.exists(home) else runtime.QUICK_STEPS
        )
    except Exception:
        return runtime.QUICK_STEPS
    runtime._quick_steps_cache[key] = (now, value)
    return value


def has_registry(runtime: ModuleType) -> bool:
    home = runtime._home()
    return home is not None and work_store.exists(home)


def available(runtime: ModuleType) -> bool:
    """Shown to the model only for a bot whose workstreams are on."""
    return policy(runtime) != "off"


def is_bot_chat(runtime: ModuleType, session_id: Any, home: Path | None = None) -> bool:
    """Whether the session is this bot's canonical Bot Chat, and not a
    subagent or a fork of it."""
    if runtime._is_child(session_id.strip() if isinstance(session_id, str) else ""):
        return False
    return runtime._titled_bot_chat(session_id, home) is True


def _titled_bot_chat(runtime: ModuleType, session_id: Any, home: Path | None = None) -> bool | None:
    """Whether the session is titled as this bot's Bot Chat (a fork of it
    runs under the same id); None when its title couldn't be read."""
    session_id = session_id.strip() if isinstance(session_id, str) else ""
    home = home or runtime._home()
    if not session_id or home is None:
        return False
    from ... import session_titles  # ty: ignore[import-not-found]

    # A new chat's title waits on its live session until its first turn
    # ends (the row meanwhile carries the first message), so that one wins.
    title = _pending_title(session_id, home)
    if not title:
        key = (str(home), session_id)
        now = time.monotonic()
        hit = runtime._title_cache.get(key)
        if hit and now - hit[0] < runtime.TITLE_CACHE_S:
            title = hit[1]
        else:
            try:
                title = session_titles.read_or_raise(home, session_id)
            except Exception:
                runtime.logger.debug(
                    "conduit_push: couldn't read the title of %s", session_id, exc_info=True
                )
                return None
            if len(runtime._title_cache) > 512:
                runtime._title_cache.clear()
            runtime._title_cache[key] = (now, title)
    return title == session_titles.BOT_CHAT_TITLE


def _pending_title(session_id: str, home: Path) -> str:
    api = work_broker.server()
    if api is None or work_broker.on_authority(api):
        # The authority keeps no pending title on a record of its own.
        return ""
    try:
        found = work_broker.Broker(home, api).live(session_id)
    except Exception:
        return ""
    if found is None:
        return ""
    value = found[1].get("pending_title")
    return value.strip() if isinstance(value, str) else ""


def _bot_name(home: Path) -> str:
    from ... import session_titles  # ty: ignore[import-not-found]

    try:
        return session_titles._bot_name(home)
    except Exception:
        return "the bot"
