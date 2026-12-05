"""Adopt call jobs and release work held during calls."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from . import work_broker, work_store
from .related_work import _from_call
from .work_text import _cut


def _call_of(work: work_store.Work) -> str:
    """ "phone" or "watch" for any job a call started: a call's job, or a
    coordinator's workstream a call kept with the Bot Chat started."""
    if _from_call(work):
        return _from_call(work)
    by = work.requested_by if isinstance(work.requested_by, dict) else {}
    return (
        cast(str, by.get("via"))
        if work.kind == "workstream"
        and by.get("by") == "call"
        and by.get("via") in work_store.CALL_VIA
        else ""
    )


def call_ended(
    runtime: ModuleType,
    home: Path,
    chat_id: Any,
    after: float = 0.0,
    before: float | None = None,
    call: Any = "",
) -> bool:
    """A call kept with the Bot Chat was saved, or ended, so it's over: the
    updates its workstreams held go out, ``after`` seconds from now (the
    phone's end of a call comes as its turns are saved, which go first).
    True when it was the Bot Chat's. ``call``: the call's own id, so only
    its hold ends (and a job of it kept later arms none); without one,
    ``before`` (the end's own time) keeps a later call's hold."""
    home = Path(home)
    if not isinstance(chat_id, str) or not chat_id.strip() or not work_store.exists(home):
        return False
    call = _call_id(call)
    store = work_store.Store(home)
    # The chat a hold was set for is the Bot Chat, even when its title can't be read now.
    if not store.get_meta(runtime._CALL_ON + chat_id.strip()) and not runtime.is_bot_chat(
        chat_id.strip(), home
    ):
        return False
    coordinator = runtime._bot_chat_of(home) or chat_id.strip()
    if call:
        ended = store.get_meta(runtime._CALL_ENDED + coordinator).split()
        if call not in ended:
            store.set_meta(runtime._CALL_ENDED + coordinator, " ".join(([*ended, call])[-8:]))
    began, holder = _call_hold(runtime, store, coordinator)
    if holder and holder != call:
        # A named call's hold ends with that call's own end (`call-ended`),
        # never with a save or another call's end.
        return True
    if not call and before is not None and began > before:
        return True  # another call on the Bot Chat since: its hold is its own
    if after > 0:
        since = time.time() if before is None else before

        def again() -> None:
            with runtime._wake_lock:
                runtime._call_grace.discard(later)
            call_ended(runtime, home, chat_id, before=since, call=call)

        later = runtime.threading.Timer(after, again)
        later.daemon = True
        with runtime._wake_lock:
            runtime._call_grace.add(later)
        later.start()
        return True
    store.set_meta(runtime._CALL_ON + coordinator, "")
    # Off the save's thread: a voice save holds its lock while this runs.
    now = runtime.threading.Timer(0, runtime._release_call_lines, args=(home, coordinator))
    now.daemon = True
    now.start()
    return True


def _call_id(call: Any) -> str:
    """A call's id as the phone names it: one short token, else none."""
    call = call.strip() if isinstance(call, str) else ""
    return (
        call if call and len(call) <= 100 and not any(c.isspace() or c == "|" for c in call) else ""
    )


def _call_hold(runtime: ModuleType, store: work_store.Store, coordinator: str) -> tuple[float, str]:
    """When the Bot Chat's hold began (0 for none) and the call it's for ('' unknown)."""
    began, _, holder = (store.get_meta(runtime._CALL_ON + coordinator) or "").partition("|")
    try:
        return float(began or 0), holder
    except ValueError:
        return 0.0, ""


def _call_on(runtime: ModuleType, home: Path, coordinator: str) -> bool:
    """Whether a call kept with this Bot Chat is still going (it started a
    workstream and hasn't been saved), within CALL_HOLD_MAX_S."""
    try:
        began, _ = _call_hold(runtime, work_store.Store(home), coordinator)
    except Exception:
        return False
    return bool(began) and time.time() - began < runtime.CALL_HOLD_MAX_S


def adopt(
    runtime: ModuleType,
    home: Path,
    session_id: Any,
    title: Any,
    *,
    via: str,
    goal: Any = "",
    chat: Any = None,
    result: Any = None,
    call: Any = None,
) -> dict:
    """A job a voice call started, kept in its bot's registry (M5a): the
    call made the session and follows it as before; the row journals its
    steps, settles with its turns, waits for the user after a restart, and
    shows in the Work panel and the Bot Chat's note, marked as a call's. It
    never wakes the Bot Chat (the call told the user) and never counts
    against the coordinator's limit. A call kept with the Bot Chat (``chat``,
    Eric 2026-11-02) makes it the coordinator's own workstream instead:
    counted (never refused: the call started it), in its note as its own,
    and its updates held until the call is saved (``call_ended``) or
    CALL_HOLD_MAX_S passes, so the call speaks the result first and the
    coordinator reports it after.
    ``result``: the reply of a turn that already ended before the phone
    adopted it (its hooks found no row then), so the row settles with it.
    ``call``: the call's own id, so its end releases only its hold, and a
    job of a call already over arms none. A session already kept answers with
    its row. It's starting until its chat holds the request (then running),
    so a job whose prompt never went in is the panel's stuck start, not work running."""
    home = Path(home)
    if not isinstance(session_id, str) or not all(
        isinstance(value, (str, type(None))) for value in (title, goal, chat, result, call)
    ):
        return {
            "ok": False,
            "error": "invalid",
            "note": "session_id, title, goal, chat, result and call are text.",
        }
    if via not in work_store.CALL_VIA:
        return {
            "ok": False,
            "error": "invalid",
            "note": f"via is one of {', '.join(work_store.CALL_VIA)}.",
        }
    if isinstance(call, str) and call.strip() and not _call_id(call):
        return {
            "ok": False,
            "error": "invalid",
            "note": "call is one short token (no spaces or |, at most 100).",
        }
    session = str(session_id or "").strip()
    if not session:
        return {"ok": False, "error": "missing", "note": "Name the job's session."}
    if len(session) > 200:
        return {
            "ok": False,
            "error": "invalid",
            "note": "That session id is too long to be a session's.",
        }
    if runtime._is_child(session):
        # A subagent's or a fork's session is its parent's work, never a call's job.
        return {
            "ok": False,
            "error": "invalid",
            "note": "That's a subagent's session, not a call's job.",
        }
    titled = runtime._titled_bot_chat(session, home)
    if titled is True:
        # The coordinator's own chat is never a job of its work.
        return {
            "ok": False,
            "error": "invalid",
            "note": "That's the bot's Bot Chat, not a call's job.",
        }
    if titled is None:
        # Its title couldn't be read, so it may be the Bot Chat: kept next time.
        return {
            "ok": False,
            "error": "unavailable",
            "note": "This bot's chats can't be read right now.",
        }
    if runtime.policy(home) == "off":
        # The bot's work is off (or can't run here): the call keeps its job as before.
        return {
            "ok": False,
            "error": "off",
            "note": "This bot's workstreams are off, so the job isn't kept.",
        }
    store = work_store.Store(home)
    known = store.by_session(session)
    if known is None:
        lineage = runtime._compacted_from(home, session, store)
        if isinstance(lineage, work_store.Work) and not runtime._call_of(lineage):
            # A workstream's own session after a compaction: it stays the workstream's.
            return {
                "ok": False,
                "error": "taken",
                "note": f"That session continues {lineage.ref}, not a call's job.",
            }
        if isinstance(lineage, work_store.Work):
            # The same call's job after a compaction: its row follows it.
            store.update(lineage.ref, session_id=session)
            moved = cast(work_store.Work, store.get(lineage.ref))
            return {
                "ok": True,
                "ref": moved.ref,
                "adopted": False,
                "work": runtime._app_row(store, moved),
            }
    shown = " ".join(str(title or "").split()) or "Voice job"
    began = time.time()
    # Looked up and added in one transaction, with its session from the
    # start: the same session twice, even at once, is one row.
    # The phone adopts once Hermes took the request, so its turn may have
    # begun (its hooks finding no row yet): one whose chat holds the
    # request is running, and its turn's end settles it.
    # One kept with its reply had its turn, whatever its chat shows yet.
    status = (
        "running" if isinstance(result, str) or runtime._asked_in(home, session) else "starting"
    )
    asked = (
        runtime._titled_bot_chat(chat.strip(), home)
        if isinstance(chat, str) and chat.strip()
        else False
    )
    if asked is None:
        # Whether the call's chat is the Bot Chat can't be read: kept next time.
        return {
            "ok": False,
            "error": "unavailable",
            "note": "This bot's chats can't be read right now.",
        }
    coordinator = runtime._bot_chat_of(home) if asked is True else ""
    if asked is True and not coordinator:
        # Its title is the Bot Chat's but the chat can't be found yet: kept next time.
        return {
            "ok": False,
            "error": "unavailable",
            "note": "This bot's chats can't be read right now.",
        }
    if coordinator:
        # The coordinator's own, started by its call: it hears of it once the call is saved.
        work = store.add(
            "workstream",
            title=shown,
            goal=" ".join(str(goal or "").split()),
            coordinator=coordinator,
            requested_by={"by": "call", "via": via},
            executor={"bot": work_broker.profile_of(home)},
            reply_to={"to": "coordinator", "session": coordinator},
            status=status,
            session_id=session,
        )
    else:
        work = store.add(
            "workstream",
            title=shown,
            goal=" ".join(str(goal or "").split()),
            coordinator="",
            requested_by={"by": via},
            executor={"bot": work_broker.profile_of(home)},
            reply_to={"to": via},
            status=status,
            session_id=session,
        )
    assert work is not None
    call = _call_id(call)
    if (
        coordinator
        and runtime._call_of(work)
        and work.coordinator == coordinator
        and work.created_at >= began
        and call not in store.get_meta(runtime._CALL_ENDED + coordinator).split()
    ):
        # Its updates wait for the call to end (one already over, kept late, arms none).
        store.set_meta(
            runtime._CALL_ON + coordinator, f"{time.time()}|{call}" if call else str(time.time())
        )
    if not runtime._call_of(work):
        # The session is already one of the bot's own workstreams: it stays that.
        return {
            "ok": False,
            "error": "taken",
            "note": f"That session is {work.ref}, not a call's job.",
        }
    adopted = work.created_at >= began  # else the row the session already had
    if adopted and not isinstance(result, str) and work.status == "running" and not work.host:
        # Its turn began before the row did, so its start stamped nothing: this
        # process, where the phone runs the call's chats, runs it (notifier#744).
        work = store.update(work.ref, host=runtime._host_stamp()) or work
    if adopted and isinstance(result, str) and work.status == "running":
        # Its turn ended before it was kept: settled as its end would have.
        runtime._turn_ended(session, result)
        runtime._turn_finished(session, failed=False, interrupted=False)
        work = store.get(work.ref) or work
    return {"ok": True, "ref": work.ref, "adopted": adopted, "work": runtime._app_row(store, work)}


def call_start_failed(runtime: ModuleType, home: Path, session_id: Any, error: Any) -> bool:
    """A call's job whose start failed or was cancelled after it was kept
    (its prompt may still have gone in): its row says so, rather than
    staying a start. Only a row that's
    still starting; True when one was settled."""
    if not isinstance(session_id, str) or not session_id or not work_store.exists(Path(home)):
        return False
    store = work_store.Store(Path(home))
    work = store.by_session(session_id)
    if work is None or not runtime._call_of(work):
        return False
    return (
        store.update(
            work.ref,
            only_if=("starting",),
            status="failed",
            error=_cut(f"didn't start: {error}", 300),
        )
        is not None
    )
