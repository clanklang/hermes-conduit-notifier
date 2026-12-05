"""Register and dispatch room work."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from types import ModuleType
from typing import Any

from ..rooms import room_work
from . import work_broker, work_store
from .work_text import _cut


def register_room_work(runtime: ModuleType, ctx: Any) -> None:
    """Registers conduit_room_work in the rooms toolset, shown where Linked Rooms are set up."""
    if not hasattr(ctx, "register_tool"):
        return

    def check() -> bool:
        from ... import room_asks  # ty: ignore[import-not-found]

        return runtime.available() and room_asks.available()

    def handler(args: Any, session_id: Any = None, **_: Any) -> str:
        return handle_room_work(runtime, args, session_id=session_id)

    tool = {
        "name": runtime.ROOM_WORK_TOOL,
        "toolset": runtime.ROOM_WORK_TOOLSET,
        "schema": runtime.ROOM_WORK_SCHEMA,
        "handler": handler,
        "check_fn": check,
    }
    try:
        try:
            ctx.register_tool(
                **tool, description=runtime.ROOM_WORK_SCHEMA["description"], emoji="🚀"
            )
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:
        runtime.logger.warning(
            "conduit_push: could not register %s", runtime.ROOM_WORK_TOOL, exc_info=True
        )


def handle_room_work(runtime: ModuleType, args: Any, *, session_id: Any = None) -> str:
    try:
        return json.dumps(
            _room_work(runtime, runtime._arguments(args), session_id), ensure_ascii=False
        )
    except Exception as error:
        runtime.logger.warning("conduit_push: %s failed", runtime.ROOM_WORK_TOOL, exc_info=True)
        return json.dumps(
            {
                "ok": False,
                "error": "failed",
                "note": f"That didn't work ({type(error).__name__}). Nothing else was changed.",
            }
        )


def _room_work(runtime: ModuleType, args: dict, session_id: Any) -> dict:
    name = runtime.ROOM_WORK_ACTIONS.get(str(args.get("action") or "").strip().lower())
    if name is None:
        return {
            "ok": False,
            "error": "action",
            "note": "action is start, list, read, send or stop.",
        }
    session = str(session_id or "").strip()
    if session and runtime._is_child(session):
        return {
            "ok": False,
            "error": "subagent",
            "note": "Only the room's own turn can start its work. Report back; the main agent can.",
        }
    home = runtime._home()
    if home is None:
        return {"ok": False, "error": "unavailable", "note": work_broker.UNAVAILABLE_NO_API}
    if runtime.policy(home) == "off":
        return {"ok": False, "error": "off", "note": runtime.OFF}
    reason = work_broker.unavailable_reason()
    if reason:
        return {"ok": False, "error": "unavailable", "note": reason}
    try:
        room = room_work.linked_room_of(session, home, work_broker.profile_of(home))
    except room_work.ElsewhereOwn:
        return {"ok": False, "error": "room_elsewhere", "note": room_work.ELSEWHERE_OWN}
    except room_work.NotLinked:
        return {"ok": False, "error": "not_linked", "note": room_work.NOT_LINKED}
    except room_work.RunWorkOff:
        return {"ok": False, "error": "run_work_off", "note": room_work.RUN_WORK_OFF}
    except room_work.NoReportsHere:
        return {"ok": False, "error": "unavailable", "note": room_work.UNTITLED}
    except room_work.NotAMember:
        return {"ok": False, "error": "not_a_member", "note": room_work.NOT_A_MEMBER}
    except room_work.Unreadable:
        return {"ok": False, "error": "unavailable", "note": room_work.UNREADABLE}
    store = work_store.Store(home)
    if name == "work_list":
        runtime._sweep(home, store)
        mine = [
            work
            for work in store.list(include_closed=False, limit=500)
            if _of_room(work, room.room_id)
        ]
        return {
            "ok": True,
            "work": [_linked_row(runtime, work) for work in mine],
            "note": "" if mine else "No work for this room yet.",
        }
    if name == "work_start":
        return _ask_for_room(runtime, home, store, room, "start", args)
    # Swept first, as handle does: a row recovered after a restart is read and stopped as it is now.
    broker = work_broker.Broker(home)
    runtime._sweep(home, store, broker)
    work = store.get(args.get("ref"))
    if work is None or work.kind != "workstream" or not _of_room(work, room.room_id):
        # Only this room's: the owner's other work isn't the room's to see.
        return {
            "ok": False,
            "error": "no_such",
            "note": "That isn't one of this room's workstreams. "
            f"{runtime.ROOM_WORK_TOOL} action=list shows them.",
        }
    if name == "work_read":
        read = runtime._read(home, work, False)
        return {
            key: read[key]
            for key in ("ok", "ref", "title", "status", "result", "error", "note")
            if key in read
        }
    if name == "work_stop":
        stopped = runtime._stop(store, broker, work)
        return {
            key: stopped[key]
            for key in ("ok", "ref", "title", "status", "error", "note")
            if key in stopped
        }
    # Refused before the owner is asked: a yes couldn't send it.
    if work.status == "starting":
        return {
            "ok": False,
            "ref": work.ref,
            "error": "starting",
            "note": f"{work.ref} is still being started. Send it this once it's running.",
        }
    if not work.session_id:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "note": f"{work.ref} never got a chat, so there's nothing to send to. Start the work again "
            f"with {runtime.ROOM_WORK_TOOL} action=start.",
        }
    return _ask_for_room(runtime, home, store, room, "send", args, work)


def _of_room(work: work_store.Work, room_id: str) -> bool:
    asked = work.requested_by or {}
    return asked.get("via") == "linked_room" and asked.get("room") == room_id


def _linked_row(runtime: ModuleType, work: work_store.Work) -> dict:
    row = runtime._row(work)
    return {key: row[key] for key in ("ref", "title", "status", "result", "link") if key in row}


def _ask_for_room(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    room: room_work.Room,
    action: str,
    args: dict,
    work: work_store.Work | None = None,
) -> dict:
    """Asks the owner to OK a start (or a send to ``work``), waiting a little for the answer; on a yes it goes."""
    from ... import room_asks  # ty: ignore[import-not-found]
    from ...present_store import MAX_PREVIEW_CHARS, PresentError, PresentStore, first_line  # ty: ignore[import-not-found]

    if action == "start":
        words = next(
            (
                str(args[key]).strip()
                for key in ("instructions", "goal", "task", "prompt")
                if isinstance(args.get(key), str) and args[key].strip()
            ),
            "",
        )
        title = " ".join(str(args.get("title") or "").split()) or _cut(
            " ".join(words.split()[:6]), 60
        )
        if not title or not words:
            return {
                "ok": False,
                "error": "missing",
                "note": "Give the work a title and instructions.",
            }
        asked = f"Start “{_cut(title, 60)}”?"
    else:
        assert work is not None
        words = str(args.get("text") or "").strip()
        if not words:
            return {"ok": False, "ref": work.ref, "error": "missing", "note": "Say what to send."}
        title = work.title
        asked = f"Send to {work.ref} “{_cut(work.title, 50)}”?"
    if len(words) > MAX_PREVIEW_CHARS:
        return {
            "ok": False,
            "error": "too_long",
            "note": f"That's more than {MAX_PREVIEW_CHARS} characters for your owner to read. Say it shorter.",
        }
    present = PresentStore(home)
    try:
        prompt, new = present.ask_room_work(
            asked,
            words,
            room_id=room.room_id,
            room_name=room_asks._room_name(room.room_id),
            session_id=room.session_id,
            send=action != "start",
        )
    except PresentError as error:
        return {
            "ok": False,
            "error": error.code,
            "note": runtime.ROOM_ASK_UNAVAILABLE.format(why=error),
        }
    # Kept for a later answer, so a restart's watcher still acts on it; an ask
    # still waiting whose row was never kept gets it now. Kept before the
    # phone hears of it: a yes with no row would start nothing.
    failed = ""
    with runtime._ask_lock:  # two identical asks at once keep one row
        # Answered meanwhile (the other ask's row already acted on): no new row, it's answered below.
        with contextlib.suppress(OSError):
            prompt = present.room_ask(prompt["id"]) or prompt
        # An ask this call just made keeps its row even if it's answered already.
        if (new or prompt["status"] == "waiting") and not any(
            row["kind"] == "room_ask" and row["target"] == prompt["id"]
            for row in store.outbox_pending()
        ):
            try:
                store.outbox_add(
                    work.ref if work is not None else "",
                    "room_ask",
                    prompt["id"],
                    json.dumps(
                        {
                            "action": action,
                            "title": title,
                            "words": words,
                            "room": room.room_id,
                            "session": room.session_id,
                            "handle": room.handle,
                            "side": room.side,
                        }
                    ),
                )
            except (OSError, sqlite3.Error) as error:
                failed = type(error).__name__
    if failed:
        with contextlib.suppress(OSError):
            present.withdraw_room_work(prompt["id"])
        return {
            "ok": False,
            "error": "unavailable",
            "note": runtime.ROOM_ASK_UNAVAILABLE.format(why=f"the ask couldn't be kept ({failed})"),
        }
    if new:
        room_asks._nudge(
            prompt,
            f"{room_asks._room_name(room.room_id)}: {first_line(words)}",
            runtime.client_enqueue(),
            work_broker.profile_of(home),
        )
        prompt = runtime._wait_for_owner(present, prompt)
    if prompt["status"] == "waiting":
        runtime._watch_asks(home)
        return {"ok": True, "status": "waiting", "note": runtime._ASK_NOTES[action]["waiting"]}
    return (
        runtime._answered(home, store, present, prompt["id"], tool_turn=True)
        or runtime._acted.pop(prompt["id"], None)
        or {
            "ok": False,
            "error": "answered",
            "note": "Your owner answered that already; nothing more was done.",
        }
    )
