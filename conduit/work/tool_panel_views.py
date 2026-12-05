"""Render Work panel lists and item actions."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import ModuleType

from . import work_broker, work_coord, work_store
from .related_work import _from_call
from .screen_views import _row_screen, _row_screen_ask, _screen_snapshot
from .step_journal import _shown_tool
from .work_resolution import _worktree_of
from .work_text import _cut


def app_list(
    runtime: ModuleType, home: Path, *, resolved: bool = False, before: float | None = None
) -> dict:
    """The bot's work for the Work panel: every open (unresolved) row,
    active work first, then the rest by when it last changed, each with
    what the user can do with it, and the counts the Work strip shows.
    ``resolved``: the Resolved list instead, last resolved first, a page at
    a time (``before``: resolved before that time). The open list also has
    ``coordination``: its ``mode`` and, when it's on, ``items``, what the Bot
    Chat did to keep the work in step over the last day (work_coord.app_items)."""
    home = Path(home)
    mode = runtime.policy(home)
    out = {
        "policy": mode,
        "bot": runtime._bot_name(home),
        "bot_chat": runtime._bot_chat_of(home),
        "bot_chat_agents": runtime.bot_chat_agents(home),
        "work": [],
        "counts": {"working": 0, "needs_you": 0, "ready": 0, "waiting": 0, "questions": 0},
        "max_running": work_store.DEFAULT_MAX_RUNNING,
        "resolved_count": 0,
        "workstream_sessions": [],
    }
    # Who drives the bot's screen now, apart from who used it last
    # (screen_lock; Eric 2026-11-05): any of its chats may hold it.
    out["screen"] = _screen_snapshot(home)
    if resolved:
        out["more"] = False
    if not work_store.exists(home):
        return out
    store = work_store.Store(home)
    if mode != "off" and runtime.copy_for(home) is sys.modules[__name__]:
        # Only the copy whose hooks see this bot's turns recovers its work,
        # and only while its workstreams are on, as the tools do.
        try:
            runtime._sweep(home, store)
        except Exception:
            runtime.logger.debug("conduit_push: work sweep failed", exc_info=True)
    out["max_running"] = store.max_running()
    out["resolved_count"] = store.count(closed=True)
    # Every workstream's chat, listed or not, so Conduit keeps a resolved
    # one out of its chat lists as Hermes does.
    out["workstream_sessions"] = store.session_ids()
    screen = out["screen"]
    # Open work stays listed however old: it leaves when the user or the
    # bot resolves it (nothing resolves itself, Eric 2026-11-01).
    open_rows = store.list(limit=-1, by_change=True)
    counts = out["counts"]
    for work in open_rows:
        if work.kind == "workstream" and work.status in ("starting", "running"):
            counts["working"] += 1
        elif work.kind == "workstream" and (
            work.status in ("needs_you", "interrupted") or _row_screen_ask(work)
        ):
            counts["needs_you"] += 1
        elif work.kind == "workstream" and work.status == "ready":
            counts["ready"] += 1
        elif work.kind == "ask_out" and work.status == "waiting":
            counts["waiting"] += 1
    asked: list | None = None
    if mode != "off" and work_coord.mode(store) != "off":
        # What the Bot Chat asked the user and waits on: theirs to answer,
        # counted apart so an older app's "needs you" stays its workstreams'.
        asked = work_coord.open_questions(store)
        counts["questions"] = len(asked)
    if resolved:
        rows = store.resolved(before=before, limit=runtime.APP_RESOLVED_ROWS + 1)
        out["more"] = len(rows) > runtime.APP_RESOLVED_ROWS
        out["work"] = [
            _app_row(runtime, store, work, on=mode != "off", screen=screen)
            for work in rows[: runtime.APP_RESOLVED_ROWS]
        ]
        return out

    # Every open row: active work and work cut off first, then the rest
    # by when it last changed.
    rows = sorted(
        open_rows,
        key=lambda work: (not work.active and work.status != "interrupted", -work.updated_at),
    )
    # A workstream waiting on an approval shows it, read from Hermes in the
    # process its sessions run in.
    broker = None
    if (
        mode != "off"
        and not work_broker.unavailable_reason()
        and any(work.status == "needs_you" for work in rows)
    ):
        broker = work_broker.Broker(home)
    out["work"] = [
        _app_row(runtime, store, work, on=mode != "off", broker=broker, screen=screen)
        for work in rows
    ]
    # What the Bot Chat did to keep the work in step, with why (work_coord).
    setting = work_coord.mode(store)
    out["coordination"] = {"mode": setting, "items": []}
    if mode != "off" and setting != "off":
        try:
            # Titles of only the work the items cite (notifier issue 822).
            out["coordination"]["items"] = work_coord.app_items(store, asked=asked)
        except Exception:
            runtime.logger.debug("conduit_push: couldn't read the coordination list", exc_info=True)
    return out


def _app_model(work: work_store.Work) -> dict | None:
    picked = (work.executor or {}).get("model") if work.kind == "workstream" else None
    return dict(picked) if isinstance(picked, dict) and picked.get("model") else None


def _app_row(
    runtime: ModuleType,
    store: work_store.Store,
    work: work_store.Work,
    *,
    on: bool = True,
    broker: work_broker.Broker | None = None,
    screen: dict | None = None,
) -> dict:
    row = {
        "ref": work.ref,
        "kind": work.kind,
        "status": work.status,
        "title": work.title,
        "goal": _cut(work.goal, runtime.APP_GOAL_CHARS),
        "session_id": work.session_id,
        "profile": str((work.executor or {}).get("bot") or "") if work.kind == "workstream" else "",
        "created_at": work.created_at,
        "updated_at": work.updated_at,
        "closed": bool(work.closed_at),
        "closed_at": work.closed_at,
        "resolved_by": work.resolved_by if work.closed_at else "",
        "pinned": bool(work.pinned_at),
        "left_alone": bool(work.left_alone_at),
        # The model the bot named for it at its start (issue 2788); None: the Workstream Model's.
        "model": _app_model(work),
        "result": _cut(work.last_result, runtime.APP_RESULT_CHARS)
        if work.status in runtime._REPORTED
        else "",
        "error": work.error if work.status in ("failed", "interrupted", "stopped") else "",
        "checklist": [
            step for step in (work.progress or {}).get("steps") or [] if isinstance(step, dict)
        ],
        "step": "",
        "uncertain": False,
        "actions": [],
        "manage": [],
    }
    if work.kind != "workstream":
        row["bot"] = runtime._ask_bot(work)
        row["manage"] = _app_manage(runtime, work) if on else []
        return row
    if work.status in runtime._RUNNING_STATES:
        open_steps = store.steps(work.ref, open_only=True, limit=1)
        if open_steps:
            step = open_steps[-1]
            row["step"] = _shown_tool(step["tool"]) + (
                f": {step['summary']}" if step["summary"] else ""
            )
    row["uncertain"] = _app_uncertain(runtime, store, work)
    # Its own turn has ended and this many delegate agents it started still
    # run: its card says it waits for them (app issue 2142).
    row["agents"] = (
        runtime.awaited_agents(store.home, work.ref)
        if work.status in runtime._RUNNING_STATES
        else 0
    )
    tree = _worktree_of(store, work.ref)
    # Its own branch, for the user to merge (M4); "" when it has none.
    row["branch"] = str(tree.get("branch") or "") if tree else ""
    # A call's job (M5): "phone" or "watch", else "".
    row["from_call"] = _from_call(work)
    # A coordinator's workstream a call started: the phone stops its job with it.
    row["call"] = runtime._call_of(work) if not row["from_call"] else ""
    # The screen: "controlling" only while it holds it now, "waiting" while
    # it waits for it; when it used it last, apart (Eric 2026-11-05).
    row["screen"], row["screen_used_at"] = _row_screen(
        work, screen or {}, work_broker.profile_of(store.home)
    )
    row["screen_ask"] = _row_screen_ask(work)
    # The group room it reports to, when it was started (or last sent to) from one: its card names it.
    row["room"] = str((work.reply_to or {}).get("room") or "") if runtime._in_room(work) else ""
    row["approval"] = None
    if (
        on
        and broker is not None
        and work.status == "needs_you"
        and work.session_id
        and not work.closed_at
    ):
        row["approval"] = _app_approval(runtime, broker, work)
    # With workstreams off the routes refuse every action, so none is offered.
    row["actions"] = _app_actions(runtime, work, row["uncertain"]) if on else []
    # How the user files it, apart from what it does next.
    row["manage"] = _app_manage(runtime, work) if on else []
    return row


def _app_approval(
    runtime: ModuleType, broker: work_broker.Broker, work: work_store.Work
) -> dict | None:
    """The approval the workstream waits on, for its "Needs you" card: the
    first one Hermes names by its request (one without would be answered by
    the session's queue, which its chat answers). None when it can't be read."""
    try:
        pending = broker.approvals(work.session_id)
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read a workstream's approvals", exc_info=True)
        return None
    for entry in pending:
        request_id = entry.get("request_id")
        if isinstance(request_id, str) and request_id:
            command = str(entry.get("command") or "")
            approvable = _app_approvable(runtime, command)
            return {
                "request_id": request_id,
                "command": command
                if approvable
                else _cut(command, runtime.APP_APPROVAL_COMMAND_CHARS),
                "description": _cut(
                    str(entry.get("description") or ""), runtime.APP_APPROVAL_TEXT_CHARS
                ),
                "approvable": approvable,
            }
    return None


def _app_approvable(runtime: ModuleType, command: str) -> bool:
    """The card shows all of it as written, so Approve approves what it showed."""
    return bool(command.strip()) and len(command) <= runtime.APP_APPROVAL_COMMAND_CHARS


def _app_uncertain(runtime: ModuleType, store: work_store.Store, work: work_store.Work) -> bool:
    """A restart cut it off during a step that can change things, and no
    turn of it has run since: stopping it keeps that, so a later Continue
    still says the step may have run."""
    return work.status in ("interrupted", "stopped") and bool(
        store.get_meta(runtime._CHECK + work.ref)
    )


def _app_manage(runtime: ModuleType, work: work_store.Work) -> list[str]:
    """How the user files it: pin it, resolve it, or reopen it from the
    Resolved list. Work still at it isn't resolved: stop it first."""
    if work.closed_at:
        # An ask closed without its answer can't be taken up again: the
        # other bot's side closed too. It's asked again instead.
        return [] if work.kind != "workstream" and work.status == "stopped" else ["reopen"]
    still_at_it = (
        (work.kind == "workstream" and work.status in runtime._RUNNING_STATES)
        or (work.kind == "ask_out" and work.status == "waiting")
        or (work.kind == "ask_in" and work.status in work_store.ACTIVE)
    )
    # Keep {bot} out (leave_alone): the Bot Chat sends it nothing and doesn't stop it on its
    # own (work_coord); "coordinate" hands it back.
    alone = (
        ["coordinate" if work.left_alone_at else "leave_alone"] if work.kind == "workstream" else []
    )
    return ["unpin" if work.pinned_at else "pin"] + ([] if still_at_it else ["resolve"]) + alone


def _app_actions(runtime: ModuleType, work: work_store.Work, uncertain: bool) -> list[str]:
    if work.kind != "workstream" or not work.session_id or work.closed_at:
        # Resolved work is reopened first.
        return []
    if work.status == "starting":
        # Its brief may not be in yet: a reply could land before it, and a
        # stop be undone as the brief's turn begins. It's running in moments;
        # one that's still starting after that is stuck, and Stop ends it.
        return ["stop"] if time.time() - work.updated_at > runtime._STARTING_STUCK_SECONDS else []
    if work.status in runtime._RUNNING_STATES:
        return ["send", "stop"]
    if (
        work.status in ("interrupted", "stopped", "failed")
        and runtime._call_of(work)
        and not work.turn_at
    ):
        # A call's job no turn of was seen: there's nothing to carry on from,
        # and the user's words are its task.
        return ["stop", "send"] if work.status == "interrupted" else ["send"]
    if work.status in ("interrupted", "stopped") and work.error == runtime._BRIEF_UNSENT:
        # Nothing ran: the user's reply is its brief.
        return ["stop", "send"] if work.status == "interrupted" else ["send"]
    if work.status == "interrupted":
        return ["check", "continue", "stop", "send"] if uncertain else ["continue", "stop", "send"]
    if work.status == "stopped":
        return ["check", "continue", "send"] if uncertain else ["continue", "send"]
    return ["send"]
