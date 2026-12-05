"""Filter room sessions from Hermes past-chat search results."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .rules_store import ROOM_SESSION_ID, ROOM_SOURCE, ROOM_TITLE

# Hermes' profile ids (hermes_constants.PROFILE_ID_RE).
_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

SEARCH_FAILED = "Past-chat search failed; try again."


def mentions_rooms(result: Any) -> bool:
    """Whether a tool result's text names a group room's session."""
    return isinstance(result, str) and (
        ROOM_SOURCE in result or ROOM_TITLE in result or bool(ROOM_SESSION_ID.search(result))
    )


def filter_search(
    result: Any,
    home: Any,
    profile: Any,
    *,
    hidden: Callable[[tuple[str, ...], Any, Path], bool],
    warn: Callable[..., None],
) -> str | None:
    """A session_search result with the sessions of rooms with other people's
    agents taken out, or None when it has none. A read of one of those
    sessions comes back as Hermes' own "not found", and a result that
    mentions rooms in a shape this doesn't know as a failed search.
    ``profile``: the profile whose sessions were searched, when not this one."""
    if not isinstance(result, str):
        return None

    def unknown() -> str | None:
        if not mentions_rooms(result):
            return None
        warn(
            "search shape",
            "conduit_push: couldn't read a past-chat search result that mentions group rooms, "
            "so it went to the agent as a failed search",
            exc_info=False,
        )
        return json.dumps({"success": False, "error": SEARCH_FAILED})

    try:
        payload = json.loads(result)
    except (ValueError, RecursionError):
        return unknown()
    if not isinstance(payload, dict):
        return unknown()
    if payload.get("success") is not True:
        # Hermes' own error, passed on as it is.
        return None if "error" in payload else unknown()
    if home is None:
        # Never in a running Hermes: without a home the room stores can't be
        # read, so a room's helper can't be told from any other chat.
        if not mentions_rooms(result):
            return None
        warn(
            "search home",
            "conduit_push: past-chat search ran with no Hermes home to check it in, so a "
            "result that names group rooms went to the agent as a failed search",
            exc_info=False,
        )
        return json.dumps({"success": False, "error": SEARCH_FAILED})
    searched = _profile_home(Path(home), profile)
    if searched is None:
        # Hermes gives no profile such a name today, and refuses a search of
        # one: which store holds that profile's rooms can't be told.
        if not mentions_rooms(result):
            return None
        warn(
            "search profile",
            "conduit_push: past-chat search read profile %r, a name the plugin can't "
            "place, so a result that names group rooms went to the agent as a failed search",
            str(profile)[:64],
            exc_info=False,
        )
        return json.dumps({"success": False, "error": SEARCH_FAILED})
    mode = payload.get("mode")
    if mode in ("read", "scroll"):
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return unknown()
        meta = payload.get("session_meta") if isinstance(payload.get("session_meta"), dict) else {}
        if not hidden((session_id,), meta.get("source"), searched):
            return None
        return json.dumps(
            {"success": False, "error": f"session_id not found: {session_id}"}, ensure_ascii=False
        )
    results = payload.get("results")
    if not isinstance(results, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("session_id"), str) and entry["session_id"]
        for entry in results
    ):
        return unknown()
    kept = [
        entry
        for entry in results
        if not hidden(
            (str(entry.get("session_id") or ""), str(entry.get("parent_session_id") or "")),
            entry.get("source"),
            searched,
        )
    ]
    if len(kept) == len(results):
        return None
    payload["results"] = kept
    if "count" in payload:
        payload["count"] = len(kept)
    return json.dumps(payload, ensure_ascii=False)


def _profile_home(home: Path, profile: Any) -> Path | None:
    """The home of the profile a search read, or None for a name not of the
    shape Hermes gives a profile."""
    # As Hermes reads a profile name (hermes_cli.profiles.normalize_profile_name).
    name = str(profile or "").strip().lower()
    if not name:
        return home
    if not _PROFILE.fullmatch(name):
        return None
    root = home.parent.parent if home.parent.name == "profiles" else home
    return root if name == "default" else root / "profiles" / name
