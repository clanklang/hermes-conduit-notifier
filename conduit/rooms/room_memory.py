"""Keep unattributed room turns and Pulse's own turns out of memory.

Room agents can still recall their owner's memory. Pulse maintains its own
memory, so its turns skip both recall and retention. The same rules also
cover Hermes' background review, which bypasses the memory manager.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    from . import memory_pulse
except ImportError:  # loaded directly by path
    _pulse_spec = importlib.util.spec_from_file_location(
        f"{__name__}_pulse", Path(__file__).with_name("memory_pulse.py")
    )
    assert _pulse_spec is not None and _pulse_spec.loader is not None
    memory_pulse = importlib.util.module_from_spec(_pulse_spec)
    _pulse_spec.loader.exec_module(memory_pulse)

PULSE_DB = memory_pulse.PULSE_DB
PULSE_TAG = memory_pulse.PULSE_TAG
pulse_asks = memory_pulse.pulse_asks
without_pulse = memory_pulse.without_pulse


try:
    from ... import on_duty  # ty: ignore[import-not-found]
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    _spec = importlib.util.spec_from_file_location(
        "conduit_push_on_duty", Path(__file__).resolve().parents[2] / "on_duty.py"
    )
    assert _spec is not None and _spec.loader is not None
    on_duty = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

STATE_DB = "state.db"
ROOM_SOURCE = "bot_room"

# A member whose room lives on another installation runs in room_<digest>
# (gateway/session_api.room_session_id); a local member's session has an
# ordinary id, so its stored source decides.
ROOM_SESSION_ID = re.compile(r"room_[0-9a-f]{32}")

# Hermes titles each member's session for a room "Group: <room id>", numbered
# " #N" when the title is taken (room_rules reads it the same way).
ROOM_TITLE = re.compile(r"Group: ([A-Za-z0-9][A-Za-z0-9._:-]{0,127})(?: #\d+)?")

SETTINGS_MODULE = "conduit_push_room_settings"
LINEAGE_HOPS = 32

# Hermes' own budget for a read-only reader (hermes_state): a rollback-journal
# store keeps readers waiting while another process commits, and a WAL
# writer's checkpoint shows them "disk I/O error" for a few milliseconds.
READ_TIMEOUT = 5.0

READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05

# Set on a MemoryManager while its session is a room's; a compaction that
# moves the session to a new id keeps it.
MARK = "_conduit_room_session"
HOME = "_conduit_room_home"
_GUARD_FLAG = "__conduit_room_guard__"

# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_room_memory_guards"

_lock = threading.Lock()

# The MemoryManager this load guards, and each method name -> (Hermes' own method, this load's guard)
_guarded_class: Any = None

_guarded: dict[str, tuple[Callable[..., Any], Callable[..., Any]]] = {}

_odd_id_logged = False

_unread_count = 0


def is_room_session(session_id: Any, home: Any = None) -> bool:
    """Whether ``session_id`` is a hosted room member's session, or a
    compaction continuation of one, and the guard covers its room (on a host
    that keeps the plugin to Conduit's rooms, only theirs). Anything
    unreadable counts as no: the guard only skips saving for a session it
    can tell is a room."""
    if ROOM_SESSION_ID.fullmatch(str(session_id or "")) and not _conduit_rooms_only(home):
        return True  # every room is guarded: no need to read which
    return _room_guarded(session_room(session_id, home), home)


def session_room(session_id: Any, home: Any = None) -> str | None:
    """The room ``session_id`` is in, whatever the room settings say: its id,
    "" when unknown (a remote member's session with no row here, a room
    session not titled yet), a legacy Desktop group's display title (no
    Conduit room's id), or None for any other session."""
    value = str(session_id or "")
    if not value:
        return None
    remote = bool(ROOM_SESSION_ID.fullmatch(value))
    global _odd_id_logged
    if not remote and value.startswith("room_") and not _odd_id_logged:
        # Hermes may have changed how it names remote room sessions; then only
        # the stored source below still finds them.
        _odd_id_logged = True
        logger.warning(
            "conduit_push: session %s looks like a group room's but isn't named like one", value
        )
    unknown = "" if remote else None
    if home is None:
        return unknown
    for attempt in range(READ_RETRIES + 1):
        try:
            room = _stored_room(Path(home) / STATE_DB, value)
        except Exception as error:
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                if not remote:
                    _store_unread(value)
                return unknown
            time.sleep(READ_RETRY_PAUSE)
            continue
        return unknown if room is None else room
    return unknown


def _room_guarded(room: str | None, home: Any) -> bool:
    """Whether the guard covers ``room`` (from session_room), read each time
    so a change to the room settings holds from the next call."""
    if room is None:
        return False
    return not _conduit_rooms_only(home) or _settings().applies(room, home)


def _settings() -> Any:
    """room_settings.py: the plugin's own, or loaded by path beside this
    file when this module was."""
    try:
        from . import room_settings

        return room_settings
    except ImportError:
        pass
    module = sys.modules.get(SETTINGS_MODULE)
    if module is None:
        spec = importlib.util.spec_from_file_location(
            SETTINGS_MODULE, Path(__file__).resolve().with_name("room_settings.py")
        )
        if spec is None or spec.loader is None:
            raise ImportError("room_settings.py is missing")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module = sys.modules.setdefault(SETTINGS_MODULE, module)
    return module


def _conduit_rooms_only(home: Any) -> bool:
    """Whether the host keeps the plugin to Conduit's rooms; no when that
    can't be read, so every room is guarded as before."""
    try:
        return bool(_settings().conduit_rooms_only(home))
    except Exception:
        logger.debug("conduit_push: couldn't read the room settings", exc_info=True)
        return False


def _store_unread(session_id: str) -> None:
    """Warns on the first failure and every 100th after: the session then
    counts as an ordinary chat, so if it is a room its turns reach the memory
    provider, and an operator should see that."""
    global _unread_count
    _unread_count += 1
    if _unread_count % 100 == 1:
        logger.warning(
            "conduit_push: couldn't read the session store to tell whether session %s is a group "
            "room (%d times so far); if it is, its turns are saved into the memory provider",
            session_id,
            _unread_count,
            exc_info=True,
        )
    else:
        logger.debug(
            "conduit_push: couldn't tell whether session %s is a group room",
            session_id,
            exc_info=True,
        )


def _stored_room(path: Path, session_id: str) -> str | None:
    """The room a session's turns are in, by its id ("" when no session on
    the way is titled yet, the title itself when it names no room), or None
    when it isn't a room's."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
        config = "model_config" if "model_config" in columns else "NULL"
        title = "title" if "title" in columns else "NULL"
        current = session_id
        room = ""
        for _ in range(LINEAGE_HOPS):
            row = conn.execute(
                f"SELECT source, parent_session_id, {config}, {title} FROM sessions WHERE id = ?",
                (current,),
            ).fetchone()
            if row is None:
                return None
            # The nearest title: a compaction's continuation carries the room's
            # forward, and a delegated child's own ("Subagent: ...") isn't it.
            # A title that names no room (a legacy Desktop group's display
            # name) is kept as it is, which is no Conduit room's id.
            if (
                not room
                and isinstance(row[3], str)
                and row[3].strip()
                and not _delegated(row[0], row[2])
            ):
                match = ROOM_TITLE.fullmatch(row[3])
                room = match.group(1) if match else row[3]
            if str(row[0] or "").strip().lower() == ROOM_SOURCE or ROOM_SESSION_ID.fullmatch(
                current
            ):
                return room
            parent = row[1]
            if not parent:
                return None
            # A compaction carries the room on, and so does a delegated child
            # (it works for the room's turn, as room_rules counts it); a branch
            # is a conversation of its own. Hermes ends the parent and writes
            # the child in one transaction, so a child is never seen half-made.
            if not _delegated(row[0], row[2]):
                ended = conn.execute(
                    "SELECT end_reason FROM sessions WHERE id = ?", (parent,)
                ).fetchone()
                if ended is None or ended[0] != "compression":
                    return None
            current = parent
        return None
    finally:
        conn.close()


def _delegated(source: Any, config: Any) -> bool:
    """Whether a session is a delegated child: Hermes marks one in its
    model_config (tools/delegate_tool), and gives one its subagent source."""
    try:
        marks = json.loads(config) if isinstance(config, str) and config else {}
    except (ValueError, RecursionError):
        marks = {}
    if not isinstance(marks, dict):
        marks = {}
    return not marks.get("_branched_from") and (
        bool(marks.get("_delegate_from")) or str(source or "").strip().lower() == "subagent"
    )


def _pulse_ask(manager: Any, text: Any) -> bool:
    return pulse_asks(_home(manager), [text])[0]


def _home(manager: Any) -> Any:
    return getattr(manager, HOME, None) or _hermes_home()


def review_snapshot(home: Any, session_id: Any, messages: Any, explicit: bool = False) -> Any:
    """What Hermes' background review of ``session_id`` may read: ``messages``
    with Pulse's turns left out, or None when it shouldn't run at all (an
    automatic review in a guarded room, or one a Pulse ask set off: the last
    user message is Pulse's). ``explicit`` is a review the user asked for."""
    if not isinstance(messages, list):
        return messages
    if not explicit and _room_guarded(session_room(session_id, home), home):
        return None
    asks = [row for row in messages if isinstance(row, dict) and row.get("role") == "user"]
    if not explicit and asks and pulse_asks(home, [asks[-1].get("content")])[0]:
        return None
    return without_pulse(home, messages)


def _hermes_home() -> Path | None:
    try:
        from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

        return Path(get_hermes_home())
    except Exception:
        return None


def _in_room(manager: Any, session_id: Any = "") -> bool:
    # MARK keeps the bound session's room, not the decision: the settings are
    # read each call, so a change holds without a rebind.
    home = _home(manager)
    if _room_guarded(getattr(manager, MARK, None), home):
        return True
    value = str(session_id or "")
    return bool(ROOM_SESSION_ID.fullmatch(value)) and is_room_session(value, home)


def _guard(original: Callable[..., Any], wrapper: Callable[..., Any]) -> Callable[..., Any]:
    functools.update_wrapper(wrapper, original)
    setattr(wrapper, _GUARD_FLAG, True)
    return wrapper


def _initialize_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def initialize_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Hermes binds a manager to the agent's session here; a room session's
        # row exists by then (the room's admission writes it).
        home = kwargs.get("hermes_home") or _hermes_home()
        setattr(self, HOME, home)
        setattr(self, MARK, session_room(kwargs.get("session_id", args[0] if args else ""), home))
        return original(self, *args, **kwargs)

    return _guard(original, initialize_all)


def _on_session_switch(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_session_switch(self: Any, *args: Any, **kwargs: Any) -> Any:
        # A compaction continues the same conversation; /new, /resume and
        # /branch move the manager to the session they name. Hermes passes
        # reason by keyword (the method takes it through **kwargs).
        if kwargs.get("reason") != "compression":
            new_session_id = kwargs.get("new_session_id", args[0] if args else "")
            setattr(
                self,
                MARK,
                session_room(new_session_id, getattr(self, HOME, None) or _hermes_home()),
            )
        return original(self, *args, **kwargs)

    return _guard(original, on_session_switch)


def _first(args: tuple, kwargs: dict, name: str) -> Any:
    return kwargs.get(name, args[0] if args else None)


def _replace_messages(self: Any, args: tuple, kwargs: dict, name: str = "messages") -> tuple | None:
    """The call's arguments with Pulse's turns left out of its messages (and
    the same for ``evidence_messages``), or None when nothing is left of them."""
    home = _home(self)
    messages = _first(args, kwargs, name)
    kept = without_pulse(home, messages)
    if kept is not messages and not any(
        isinstance(row, dict) and row.get("role") != "system" for row in kept
    ):
        return None  # nothing but the system prompt is left
    if name in kwargs:
        kwargs = {**kwargs, name: kept}
    elif args:
        args = (kept, *args[1:])
    if isinstance(kwargs.get("evidence_messages"), list):
        kwargs = {**kwargs, "evidence_messages": without_pulse(home, kwargs["evidence_messages"])}
    return args, kwargs


def _sync_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def sync_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_room(self, kwargs.get("session_id")) or _pulse_ask(
            self, _first(args, kwargs, "user_content")
        ):
            return None
        if isinstance(kwargs.get("messages"), list):
            # A turn of the user's own in the Pulse chat: Pulse's earlier turns
            # stay out. Hermes' sync_all takes messages by keyword only.
            kwargs = {**kwargs, "messages": without_pulse(_home(self), kwargs["messages"])}
        return original(self, *args, **kwargs)

    return _guard(original, sync_all)


def _prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Nothing recalled for a Pulse turn, as with no provider: its context
        # is Pulse's own, and the whole ask would be the query.
        if _pulse_ask(self, _first(args, kwargs, "query")):
            return ""
        return original(self, *args, **kwargs)

    return _guard(original, prefetch_all)


def _queue_prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def queue_prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _pulse_ask(self, _first(args, kwargs, "query")):
            return None
        return original(self, *args, **kwargs)

    return _guard(original, queue_prefetch_all)


def _on_turn_start(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_turn_start(self: Any, *args: Any, **kwargs: Any) -> Any:
        message = kwargs.get("message", args[1] if len(args) > 1 else None)
        if _pulse_ask(self, message):
            return None
        # A turn after a Pulse ask has it as the person's last message (Hermes
        # 0.23 passes it for a provider to redo the prefetch queued after it).
        # Pulse queued none, so the provider gets what a first turn gets.
        if _pulse_ask(self, kwargs.get("previous_message")):
            kwargs = {**kwargs, "previous_message": ""}
        return original(self, *args, **kwargs)

    return _guard(original, on_turn_start)


def _on_session_end(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_session_end(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_room(self):
            return None
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return None  # only Pulse's turns: nothing of the user's to extract
        return original(self, *call[0], **call[1])

    return _guard(original, on_session_end)


def _on_pre_compress(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_pre_compress(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Nothing for the summary, the same as a manager without providers;
        # the room's transcript still compresses.
        if _in_room(self):
            return ""
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return ""
        return original(self, *call[0], **call[1])

    return _guard(original, on_pre_compress)


_WRAPPERS = {
    "initialize_all": _initialize_all,
    "on_session_switch": _on_session_switch,
    "sync_all": _sync_all,
    "prefetch_all": _prefetch_all,
    "queue_prefetch_all": _queue_prefetch_all,
    "on_turn_start": _on_turn_start,
    "on_session_end": _on_session_end,
    "on_pre_compress": _on_pre_compress,
}


def install() -> bool:
    """Guards Hermes' MemoryManager, once per process. Each of the methods
    above that this Hermes has is guarded; one it lacks (a Hermes shaped
    differently) is named in the log, because whatever Hermes calls instead
    reaches the provider unguarded. False when there's nothing to guard."""
    global _guarded_class
    with _lock:
        if _guarded_class is not None:
            return True
        try:
            from agent.memory_manager import MemoryManager  # ty: ignore[import-not-found]
        except Exception:
            logger.debug("conduit_push: no Hermes memory manager to guard", exc_info=True)
            return False
        found = {}
        for name in _WRAPPERS:
            method = getattr(MemoryManager, name, None)
            # A guard an earlier load of the plugin left behind wraps Hermes' own.
            while callable(method) and getattr(method, _GUARD_FLAG, False):
                method = getattr(method, "__wrapped__", None)
            if callable(method):
                found[name] = method
        missing = sorted(set(_WRAPPERS) - set(found))
        if missing:
            logger.warning(
                "conduit_push: Hermes' memory manager has no %s, so group room turns and Pulse's "
                "turns may reach the memory provider the way Hermes sends them",
                ", ".join(missing),
            )
        if not found:
            return False
        guards = {name: _WRAPPERS[name](method) for name, method in found.items()}
        for name, guard in guards.items():
            on_duty.put_on(ON_DUTY, MemoryManager, name, guard)
        _guarded.update({name: (found[name], guard) for name, guard in guards.items()})
        _guarded_class = MemoryManager
        return True


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's
    take over, else Hermes' own methods go back (on_duty)."""
    global _guarded_class
    with _lock:
        manager_class, _guarded_class = _guarded_class, None
        for name, (own, guard) in _guarded.items():
            if manager_class is not None:
                on_duty.hand_back(ON_DUTY, manager_class, name, own, guard)
        _guarded.clear()
