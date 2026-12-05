"""Watch for linked room approvals."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from ..rooms import room_work
from . import work_broker, work_store


def _watch_asks(runtime: ModuleType, home: Path) -> None:
    """Watches the room's work asks still waiting for the owner, acting on each answer as it comes (another
    process takes the phone's answer, so this reads the store until none waits)."""
    key = str(home)
    with runtime._ask_lock:
        runtime._ask_armed[key] = time.monotonic()
        if key in runtime._ask_watchers and runtime._ask_watchers[key].is_alive():
            return

        generation = runtime._ask_generation[0]

        def watch() -> None:
            while True:
                with runtime._ask_lock:
                    fresh = (
                        time.monotonic() - runtime._ask_armed.get(key, 0.0)
                        < runtime.ROOM_ASK_FAST_S
                    )
                time.sleep(runtime.ROOM_ASK_POLL_S if fresh else runtime.ROOM_ASK_SLOW_POLL_S)
                if generation != runtime._ask_generation[0]:
                    return
                try:
                    if runtime.check_asks(home):
                        continue
                    # Exit only with no row left, decided under the lock asks are kept under: a row kept
                    # meanwhile is seen here, or finds this watcher gone and arms its own.
                    with runtime._ask_lock:
                        if any(
                            row["kind"] in ("room_ask", "share_ask")
                            for row in work_store.Store(home).outbox_pending()
                        ):
                            continue
                        if runtime._ask_watchers.get(key) is runtime.threading.current_thread():
                            del runtime._ask_watchers[key]
                        return
                except Exception:
                    runtime.logger.debug(
                        "conduit_push: watching a room's work asks failed", exc_info=True
                    )

        thread = runtime.threading.Thread(target=watch, name="conduit-room-work-asks", daemon=True)
        runtime._ask_watchers[key] = thread
        thread.start()


def check_asks(runtime: ModuleType, home: Path) -> bool:
    """Acts on each room's work ask the owner answered, and wakes the bot for each Ask me first answer
    (watch_share_ask); whether any still waits for its answer or for a wake to be tried again."""
    from ...present_store import PresentStore  # ty: ignore[import-not-found]

    store = work_store.Store(home)
    present = PresentStore(home)
    waiting = False
    for row in [row for row in store.outbox_pending() if row["kind"] in ("room_ask", "share_ask")]:
        prompt = present.room_ask(row["target"])
        if prompt is None:
            store.outbox_done(row["id"], "dropped")
        elif prompt["status"] == "waiting":
            waiting = True
        elif row["kind"] == "room_ask":
            runtime._answered(home, store, present, row["target"])
        elif _share_answered(runtime, home, store, present, row, prompt):
            waiting = True
    return waiting


def watch_share_ask(
    runtime: ModuleType, home: Path, prompt_id: str, *, room_id: str, session_id: str, side: str
) -> None:
    """Watches an Ask me first ask (room_asks) its tool stopped waiting for: once the owner answers, the bot's turn
    in the room starts, woken as Run work's news wakes it, and hears the answer privately (room_asks.frame). Kept
    in the outbox, so a restart's watcher still wakes it."""
    store = work_store.Store(home)
    with runtime._ask_lock:
        if any(
            row["kind"] == "share_ask" and row["target"] == prompt_id
            for row in store.outbox_pending()
        ):
            return
        store.outbox_add(
            "",
            "share_ask",
            prompt_id,
            json.dumps({"room": room_id, "session": session_id, "side": side}),
        )
    runtime._watch_asks(home)


def _share_answered(
    runtime: ModuleType, home: Path, store: work_store.Store, present: Any, row: dict, prompt: dict
) -> bool:
    """The owner answered (or the ask ran out): the bot is woken once for an answer its room hasn't heard yet. An
    ask that ran out, or one a turn already heard, wakes nothing. The row stays until the wake is made, so a roster
    that can't be read, a post Hermes refused or a Link store busy just now is tried again on the next look, for
    as long as the room keeps a private line (LINKED_KEEP_S), counted from the owner's answer, so an answer late
    in the ask's life is tried again as long. A roster that no longer names the bot settles it. Whether the row
    is kept for another try."""
    if prompt["status"] not in ("confirmed", "declined", "edit"):
        store.outbox_done(row["id"], "answered")
        return False
    asked = json.loads(row["text"])
    if not any(each["id"] == prompt["id"] for each in present.room_answers(asked["room"])):
        store.outbox_done(row["id"], "answered")
        return False
    handle, woke = "", False
    try:
        if asked.get("side") == "home":
            handle = room_work.handle_of(asked["room"], Path(home), work_broker.profile_of(home))
            if (
                not handle
            ):  # the roster was read and no longer names this bot: no retry will wake it
                store.outbox_done(row["id"], "lost")
                return False
        woke = runtime._wake_linked(
            home,
            room_work.Room(
                room_id=asked["room"],
                session_id=asked["session"],
                handle=handle,
                linked=True,
                side=asked.get("side", "home"),
            ),
        )
    except room_work.Unreadable as error:
        runtime.logger.info(
            "conduit_push: a Linked Room's agent wasn't woken for its owner's answer yet (%s)",
            error,
        )
    if woke:
        store.outbox_done(row["id"], "answered")
        return False
    if max(row["created_at"], prompt.get("finished_at") or 0) < time.time() - runtime.LINKED_KEEP_S:
        store.outbox_done(row["id"], "lost")
        return False
    return True
