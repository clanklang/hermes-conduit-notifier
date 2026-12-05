"""Route work reports and assemble wake prompts."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import ModuleType

from ..rooms import room_work
from . import work_broker, work_store
from .tool_defaults import WORK_TAIL
from .work_text import _cut


def _room_reply(room: room_work.Room) -> dict:
    reply = {"to": "room", "room": room.room_id, "handle": room.handle, "session": room.session_id}
    if room.linked:
        reply.update(linked=True, side=room.side)
    return reply


def _in_room(work: work_store.Work) -> bool:
    """Whether the work was started from a group room, which hears what it reports."""
    return (work.reply_to or {}).get("to") == "room"


def _report(
    runtime: ModuleType,
    home: Path,
    work: work_store.Work,
    line: str,
    kind: str = "work",
    chat: str | None = None,
    key: str = "",
    item: str = "",
    bot_chat_extra: str = "",
) -> None:
    """A line about a workstream for whoever it reports to: posted in the
    group room it was started from (room_work), else queued for the Bot
    Chat's work update, as is a room's line that couldn't be posted, with
    ``bot_chat_extra`` (what only the Bot Chat can do) after it there. A
    room's line is in the outbox until it's posted, so one a restart cut
    off is posted again (``_replay``), under its own key: the same post."""
    if runtime._in_room(work) and (work.reply_to or {}).get("linked"):
        runtime._report_linked(home, work, line, kind, chat, bot_chat_extra)
        return
    if runtime._in_room(work):
        from ... import location_profiles  # ty: ignore[import-not-found]

        profile = work_broker.profile_of(home)
        others = [
            name for name, _ in location_profiles.profile_homes(Path(home)) if name != profile
        ]
        # One post per report: the profiles tried below share its key, so
        # none posts it twice, and a later report, even word for word, is its own.
        key = key or f"{profile}-{work.ref}-{uuid.uuid4().hex[:16]}"
        store = work_store.Store(home)
        if not item:
            try:
                item = store.outbox_add(work.ref, "line_room", key, line)
            except Exception:
                runtime.logger.debug(
                    "conduit_push: couldn't keep a room's work line", exc_info=True
                )
                item = ""
        # Read again now: a room someone else's agent joined hears no more of it.
        error, handle = room_work.still_here(work.reply_to, Path(home), profile)
        if error is None:
            error = room_work.post(
                {**work.reply_to, "handle": handle},
                bot=runtime._bot_name(home),
                key=key,
                lines=[line],
                profiles=[profile, *others],
            )
        if error is None:
            _settle_room_line(runtime, store, item, "posted")
            return
        line += (
            f" (Its reports go to a group room, where this couldn't be posted: {_cut(error, 120)}. Tell "
            "the user here.)"
        )
    else:
        store, item = None, ""
    target = chat or work.coordinator or runtime._bot_chat_of(home)
    if target:
        runtime._queue_wake(home, target, line + bot_chat_extra, kind=kind)
        # Settled only once the Bot Chat's line is kept: a restart in between posts it again.
        _settle_room_line(runtime, store, item, "refused")
    else:
        _settle_room_line(runtime, store, item, "refused")
        # No room post and no Bot Chat: kept on its row (work_read) and logged.
        runtime.logger.warning(
            "conduit_push: %s's report reached no room and no Bot Chat", work.ref
        )
        try:
            work_store.Store(home).update(
                work.ref, error=_cut(f"Its report couldn't be posted: {line}", 300)
            )
        except Exception:
            runtime.logger.debug(
                "conduit_push: couldn't keep why a report went nowhere", exc_info=True
            )


def _settle_room_line(
    runtime: ModuleType, store: work_store.Store | None, item: str, outcome: str
) -> None:
    if store is None or not item:
        return
    try:
        store.outbox_done(item, outcome)
    except Exception:
        runtime.logger.debug("conduit_push: couldn't mark a room's work line", exc_info=True)


def _wake_text(
    runtime: ModuleType,
    lines: list[str],
    asks: set[str],
    work_tail: str = WORK_TAIL,
    tells: frozenset | set = frozenset(),
) -> str:
    """A work update that carries an ask or a note from another bot."""
    work_lines = [line for line in lines if line not in asks and line not in tells]
    sources = "your workstreams and other bots" if work_lines else "another bot"
    tail = " ".join(
        part
        for part in (
            runtime.ASK_TAIL if asks else "",
            runtime.TELL_TAIL if tells else "",
            work_tail if work_lines else "",
        )
        if part
    )
    return runtime.ASK_WAKE.format(sources=sources, lines="\n".join(lines), tail=tail)


def _coordinator_busy(home: Path, coordinator: str) -> bool:
    try:
        found = work_broker.Broker(home).live(coordinator)
    except Exception:
        return False
    return bool(found and found[1].get("running"))
