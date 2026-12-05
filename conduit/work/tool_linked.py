"""Deliver updates into linked rooms."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from pathlib import Path
from types import ModuleType

from ..rooms import room_rules, room_work
from . import work_broker, work_store


def _tell_room(
    runtime: ModuleType, home: Path, room: room_work.Room, line: str, wake: bool = True
) -> None:
    """A line for the bot's next turn in the room, privately, with a post that wakes it: here where it's hosted
    here, else asked of the room's home over the Link (room_work_news). ``wake`` False: the line waits for the
    bot's next turn there."""
    store = work_store.Store(home)
    try:
        store.outbox_add("", "line_linked", room.room_id, room_rules.scrub(line))
    except (OSError, sqlite3.Error) as error:
        # What was done stands; the work's next report reaches the room again.
        runtime.logger.info(
            "conduit_push: a Linked Room's private line couldn't be kept (%s)", type(error).__name__
        )
    if room.side == "home" or wake:
        _wake_linked(runtime, home, room, line)


def _wake_linked(runtime: ModuleType, home: Path, room: room_work.Room, line: str = "") -> bool:
    """Starts the bot's turn in a Linked Room with the bare mention (room_work.LINKED_POST): posted here where it's
    hosted here, else asked of the room's home over the Link (room_work_news). What the turn hears is framed into
    it privately; ``line`` is only kept with a post's journal row. Whether it was posted (or the home asked)."""
    store = work_store.Store(home)
    if room.side == "home" and room.handle:
        profile = work_broker.profile_of(home)
        key = f"{profile}-{room.room_id}-{uuid.uuid4().hex[:16]}"
        # Journaled under its key, so a restart that cut it off posts it again (as line_room is).
        try:
            item = store.outbox_add(
                "",
                "post_linked",
                key,
                json.dumps(
                    {
                        "room": room.room_id,
                        "session": room.session_id,
                        "handle": room.handle,
                        "line": line,
                    }
                ),
            )
        except (OSError, sqlite3.Error):
            item = ""
        return _post_linked(runtime, home, room, key, line, item)
    if room.side == "member":
        from ... import room_identity, room_work_news  # ty: ignore[import-not-found]

        error = room_work_news.ask_home(
            room_identity.root_home(home), room.room_id, work_broker.profile_of(home)
        )
        if error is not None:
            runtime.logger.info(
                "conduit_push: a Linked Room's home wasn't asked to post work news (%s)", error
            )
        return error is None
    return False


def _post_linked(
    runtime: ModuleType, home: Path, room: room_work.Room, key: str, line: str, item: str = ""
) -> bool:
    """The post that wakes the bot in a Linked Room hosted here (it says nothing of the news itself)."""
    profile = work_broker.profile_of(home)
    error = room_work.post(
        runtime._room_reply(room),
        bot=runtime._bot_name(home),
        key=key,
        lines=[line],
        profiles=[profile],
    )
    if error is not None:
        runtime.logger.info(
            "conduit_push: a Linked Room's work news couldn't be posted (%s)", error
        )
    if item:
        with contextlib.suppress(OSError, sqlite3.Error):
            work_store.Store(home).outbox_done(item, "posted" if error is None else "lost")
    return error is None


def frame_room(runtime: ModuleType, home: Path, room_id: str, session_id: str) -> list[str]:
    """What this room's work reported since the bot's last turn there, for the turn now starting."""
    room_turn_begin(runtime, home, session_id)
    store = work_store.Store(home)
    rows = [
        row
        for row in store.outbox_pending()
        if row["kind"] == "line_linked" and row["target"] == room_id
    ]
    if not rows:
        return []
    with runtime._linked_lock:
        runtime._linked_framed[session_id] = [row["id"] for row in rows]
        while len(runtime._linked_framed) > 256:
            del runtime._linked_framed[next(iter(runtime._linked_framed))]
    return [runtime.LINKED_FRAME.format(line=" ".join(row["text"].split())) for row in rows]


def room_turn_begin(runtime: ModuleType, home: Path, session_id: str) -> None:
    room_turn_ended(runtime, home, session_id, None)


def room_turn_replied(runtime: ModuleType, session_id: str, did: bool) -> None:
    with runtime._linked_lock:
        if did and session_id in runtime._linked_framed:
            runtime._linked_replied.add(session_id)
        else:
            runtime._linked_replied.discard(session_id)


def room_turn_ended(
    runtime: ModuleType, home: Path, session_id: str, answered: bool | None
) -> None:
    with runtime._linked_lock:
        items = runtime._linked_framed.pop(session_id, None)
        did = session_id in runtime._linked_replied
        runtime._linked_replied.discard(session_id)
    if items and did and answered is not False:
        store = work_store.Store(home)
        for item in items:
            store.outbox_done(item, "heard")


def _report_linked(
    runtime: ModuleType,
    home: Path,
    work: work_store.Work,
    line: str,
    kind: str,
    chat: str | None,
    bot_chat_extra: str = "",
) -> None:
    """A Linked Room's work line: for the bot privately at its next turn in the room, posted there as a bare
    mention where the room is hosted here, and to the Bot Chat as well (it's the owner's work)."""
    reply = work.reply_to or {}
    room = room_work.Room(
        room_id=str(reply.get("room") or ""),
        session_id=str(reply.get("session") or ""),
        handle=str(reply.get("handle") or ""),
        linked=True,
        side=str(reply.get("side") or "home"),
    )
    target = chat or work.coordinator or runtime._bot_chat_of(home)
    if target:
        from ... import room_asks  # ty: ignore[import-not-found]

        runtime._queue_wake(
            home,
            target,
            line
            + bot_chat_extra
            + runtime.LINKED_COPY.format(room=room_asks._room_name(room.room_id)),
            kind=kind,
        )
    if not room.room_id:
        return
    error, handle = room_work.still_here(reply, Path(home), work_broker.profile_of(home))
    if error is not None and "Run work is off" not in error:
        runtime.logger.info(
            "conduit_push: %s's news for its Linked Room isn't posted (%s)", work.ref, error
        )
    _tell_room(
        runtime,
        home,
        room_work.Room(
            room_id=room.room_id,
            session_id=room.session_id,
            handle=handle if error is None else "",
            linked=True,
            side=room.side,
        ),
        line,
        wake=error is None,
    )
