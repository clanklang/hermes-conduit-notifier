"""Handle room work approval answers."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from ..rooms import room_work
from . import work_broker, work_store
from .work_text import _cut


def client_enqueue() -> Callable[[dict], None]:
    from ... import client  # ty: ignore[import-not-found]

    return client.enqueue


def _wait_for_owner(runtime: ModuleType, present: Any, prompt: dict) -> dict:
    deadline = time.monotonic() + runtime.ROOM_ASK_WAIT_S
    delay = 0.25
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return prompt
        time.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 1.0)
        try:
            current = present.room_ask(prompt["id"])
        except OSError:
            return prompt
        if current is None or current["status"] != "waiting":
            return current or prompt
        prompt = current


def _answered(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    present: Any,
    prompt_id: str,
    tool_turn: bool = False,
) -> dict | None:
    """Acts on the owner's answer to a room's work ask, once: a yes starts the work (or sends to it), with the
    owner's words when they changed them. The result, or None when it was acted on already."""
    result = _act_on_answer(runtime, home, store, present, prompt_id, tool_turn)
    if result is not None and not tool_turn:
        with runtime._ask_lock:
            runtime._acted[prompt_id] = result
            while len(runtime._acted) > 64:
                runtime._acted.pop(next(iter(runtime._acted)))
    return result


def _act_on_answer(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    present: Any,
    prompt_id: str,
    tool_turn: bool,
) -> dict | None:
    with runtime._ask_lock:
        rows = [
            row
            for row in store.outbox_pending()
            if row["kind"] == "room_ask" and row["target"] == prompt_id
        ]
        if not rows:
            return None
        if prompt_id in runtime._asks_done:
            # Acted on already: a row kept since never acts a second time.
            for each in rows:
                store.outbox_done(each["id"], "dropped")
            return None
        row = rows[-1]
        try:
            prompt = present.room_ask(prompt_id)
        except OSError:
            return None
        if prompt is None:
            for each in rows:
                store.outbox_done(each["id"], "dropped")
            return None
        if prompt["status"] == "waiting":
            return None
        asked = json.loads(row["text"])
        action = asked["action"]
        # Every row for it: one answer acts once, even if two were ever kept.
        for each in rows:
            store.outbox_done(each["id"], "answered")
        present.mark_heard([prompt_id])
        status = prompt["status"]
        acts = status == "confirmed" or (status == "edit" and bool(prompt.get("edit_text")))
        runtime._asks_done[prompt_id] = None
        while len(runtime._asks_done) > 256:
            runtime._asks_done.pop(next(iter(runtime._asks_done)))
        if not tool_turn:
            # Until the watcher is done, a tool turn waiting on this answer hears what's being done.
            runtime._acted[prompt_id] = (
                {
                    "ok": True,
                    "status": "acting",
                    "note": (
                        "Your owner said yes, and it's being done now: what comes of it reaches you here privately."
                    ),
                }
                if acts
                else {
                    "ok": False,
                    "error": status if status in runtime._ASK_NOTES[action] else "declined",
                    "note": runtime._ASK_NOTES[action].get(
                        status, runtime._ASK_NOTES[action]["declined"]
                    ),
                }
            )
    room = room_work.Room(
        room_id=asked["room"],
        session_id=asked["session"],
        handle=asked.get("handle", ""),
        linked=True,
        side=asked.get("side", "home"),
    )
    words = asked["words"]
    if status == "edit" and prompt.get("edit_text"):
        words = prompt["edit_text"]
    elif status != "confirmed":
        result = {
            "ok": False,
            "error": status if status in runtime._ASK_NOTES[action] else "declined",
            "note": runtime._ASK_NOTES[action].get(status, runtime._ASK_NOTES[action]["declined"]),
        }
        if not tool_turn:
            runtime._tell_room(
                home,
                room,
                f"- Your owner didn't OK “{_cut(asked['title'], 60)}”: "
                f"{'nothing was started' if action == 'start' else 'nothing was sent'}.",
            )
        return result
    # Run work may have been turned off meanwhile: only a room that still runs work gets it.
    error, _ = room_work.still_here(
        runtime._room_reply(room), Path(home), work_broker.profile_of(home)
    )
    if error is not None:
        result = {"ok": False, "error": "run_work_off", "note": f"Nothing was done: {error}."}
        if not tool_turn:
            runtime._queue_wake(
                home,
                runtime._bot_chat_of(home),
                f"- Your OK for “{_cut(asked['title'], 60)}” in a Linked Room "
                f"came after {error}, so nothing was done.",
            )
            runtime._tell_room(
                home,
                room,
                f"- Your owner's OK for “{_cut(asked['title'], 60)}” came after {error}, "
                "so nothing was done.",
            )
        return result
    broker = work_broker.Broker(home)
    if action == "start":
        result = runtime._start(
            home,
            store,
            broker,
            {"title": asked["title"], "instructions": words, "new": True},
            runtime._bot_chat_of(home),
            room=room,
        )
        shown = {
            key: result[key]
            for key in ("ok", "ref", "title", "status", "link", "error")
            if key in result
        }
        shown["note"] = (
            f"Your owner said yes{' with their own words' if status == 'edit' else ''}: started "
            f"{result.get('ref')}. It works in the background, and what it reports reaches you here "
            "privately. "
            if result.get("ok")
            else "Your owner said yes, but it couldn't start: " + _cut(result.get("note", ""), 200)
        )
    else:
        work = store.get(row["ref"])
        if work is None:
            gone = {
                "ok": False,
                "error": "no_such",
                "note": "That work is gone, so nothing was sent.",
            }
            if not tool_turn:
                runtime._tell_room(
                    home,
                    room,
                    f"- Your owner OK'd sending to {row['ref'] or 'your work'}, but that work "
                    "is gone, so nothing was sent.",
                )
            return gone
        # Its next report comes back to this room, as work_send's does; put back if nothing was sent.
        here, before = runtime._room_reply(room), work.reply_to or {}
        moved = before != here
        if moved:
            work = store.update(work.ref, reply_to=here) or work
        result = {}
        try:
            result = runtime._send(
                home,
                store,
                broker,
                work,
                {"text": words, "how": "auto"},
                runtime._bot_chat_of(home),
                in_room=True,
            )
        finally:
            if moved and not result.get("ok"):
                store.update(work.ref, reply_to=before)
        shown = {
            key: result[key] for key in ("ok", "ref", "title", "status", "error") if key in result
        }
        shown["note"] = (
            f"Your owner said yes{' with their own words' if status == 'edit' else ''}: sent to "
            f"{work.ref}."
            if result.get("ok")
            else "Your owner said yes, but it couldn't be sent: "
            + _cut(result.get("note", ""), 200)
        )
    if not tool_turn:
        runtime._tell_room(home, room, f"- {shown['note']}")
    return shown
