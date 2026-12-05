"""Journal classification and recovery of interrupted or unrecorded steps."""

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("hermes.plugins.conduit_push")

# Tools whose step changes nothing outside the chat: an open one doesn't make
# a stopped turn uncertain. An allow list: a tool nobody classified counts as
# one that changes things.
READ_TOOLS = frozenset(
    {
        "read_file",
        "search_files",
        "web_search",
        "web_extract",
        "session_search",
        "skills_list",
        "skill_view",
        "conduit_health",
        "conduit_location",
        "conduit_inbox",
        "clarify",
        "todo",
        "work_progress",
        "work_list",
        "work_read",
        "tool_search",
        "tool_describe",
    }
)
# A bridged step's journal name: this, then the tools its tool_call calls.
BRIDGED = "tool_call:"


def _shown_tool(tool: str) -> str:
    """A step's tool as the model and the user know it: a bridged step by
    the tools it called, or as tool_call when they couldn't be read."""
    if not tool.startswith(BRIDGED):
        return tool
    return tool[len(BRIDGED) :].replace(",", ", ") or "tool_call"


def _reads_only(tool: str) -> bool:
    """A step that changes nothing: a read, or a tool_call whose every call
    is one (a call that can't be read counts as a change)."""
    if tool.startswith(BRIDGED):
        names = [name for name in tool[len(BRIDGED) :].split(",") if name]
        return bool(names) and all(name in READ_TOOLS for name in names)
    return tool in READ_TOOLS


# Steps whose journal row couldn't be written, by session, kept in a file
# of their own (in the bot's conduit/ folder) for recovery to count.
_UNJOURNALED_FILE = "work-unjournaled.json"
_unjournaled_lock = threading.Lock()


def _note_unjournaled(home: Path, session_id: str, tool: str) -> None:
    """Written outside the registry, which is what just failed."""
    path = Path(home) / "conduit" / _UNJOURNALED_FILE
    with _unjournaled_lock:
        try:
            data = _read_unjournaled(path)
            data[session_id] = {"at": time.time(), "tool": tool}
            newest = dict(
                sorted(data.items(), key=lambda item: item[1].get("at", 0), reverse=True)[:200]
            )
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(newest), encoding="utf-8")
            temp.replace(path)
        except Exception:
            logger.warning(
                "conduit_push: couldn't note a workstream step its journal missed", exc_info=True
            )


def _read_unjournaled(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    return (
        {key: value for key, value in data.items() if isinstance(value, dict)}
        if isinstance(data, dict)
        else {}
    )


def _take_unjournaled(home: Path, sessions: set[str]) -> dict[str, dict]:
    """The missed steps of these sessions, taken out of the file as
    recovery reads them; other sessions' stay for a later restart."""
    path = Path(home) / "conduit" / _UNJOURNALED_FILE
    with _unjournaled_lock:
        data = _read_unjournaled(path)
        taken = {key: value for key, value in data.items() if key in sessions}
        if taken:
            rest = {key: value for key, value in data.items() if key not in sessions}
            try:
                if rest:
                    temp = path.with_suffix(".tmp")
                    temp.write_text(json.dumps(rest), encoding="utf-8")
                    temp.replace(path)
                else:
                    path.unlink()
            except OSError:
                logger.debug("conduit_push: couldn't update the missed-steps file", exc_info=True)
    return taken


def _retire_auto_continue(home: Path, session_id: str) -> str:
    """Hermes re-runs a crash-killed turn when its chat is reopened soon
    after (``desktop.auto_continue``): for a workstream that's the blind
    re-run recovery is there to prevent, so its marker goes ("cleared";
    "none" when there was none). A marker a live sibling process wrote is
    its own account of a running turn and stays ("held"). "unsure": one
    whose writer couldn't be checked, cleared but maybe still running.
    "failed": a marker that couldn't be read or cleared, which Hermes may
    still act on."""
    try:
        from tui_gateway.turn_marker import (  # ty: ignore[import-not-found]
            clear_turn_marker,
            marker_writer_state,
            read_turn_marker,
        )
    except Exception:
        return "none"
    try:
        marker = read_turn_marker(home, session_id)
        if marker is None:
            return "none"
        state = marker_writer_state(marker)
        if state == "alive" and marker.get("writer_pid") != os.getpid():
            return "held"
        # Cleared unless provably alive: Hermes' own resume re-runs an
        # "unknown" one. Whether to continue is left to the user then.
        clear_turn_marker(home, session_id)
        if state != "dead" and marker.get("writer_pid") != os.getpid():
            return "unsure"
    except Exception:
        logger.warning("conduit_push: couldn't retire a workstream's turn marker", exc_info=True)
        return "failed"
    return "cleared"
