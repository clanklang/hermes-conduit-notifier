"""Dispatch workstream tools and stop work."""

from __future__ import annotations

import json
import time
from types import ModuleType
from typing import Any

from ..rooms import room_work
from . import work_broker, work_coord, work_store
from .shown_cards import _SHOWN
from .work_notes import _note
from .work_resolution import _show_in_desktop, _tidy_worktree


def handle(runtime: ModuleType, name: str, args: Any, *, session_id: Any = None) -> str:
    try:
        return json.dumps(_handle(runtime, name, _arguments(args), session_id), ensure_ascii=False)
    except Exception as error:
        runtime.logger.warning("conduit_push: %s failed", name, exc_info=True)
        return json.dumps(
            {
                "ok": False,
                "error": "failed",
                "note": f"That didn't work ({type(error).__name__}). Nothing else was changed.",
            }
        )


def _arguments(args: Any) -> dict:
    """A tool's arguments as an object: a JSON string is read, and a
    guessed {"name": ..., "arguments": {...}} wrapper is opened."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    if not isinstance(args, dict):
        return {}
    inner = args.get("arguments")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    if isinstance(inner, dict) and set(args) <= {"name", "arguments"}:
        return inner
    return args


def _handle(runtime: ModuleType, name: str, args: dict, session_id: Any) -> dict:
    home = runtime._home()
    if home is None:
        return {"ok": False, "error": "unavailable", "note": work_broker.UNAVAILABLE_NO_API}
    if name == "work_progress":
        # Only writes a row that exists: it keeps working if the bot's
        # workstreams were turned off while this one runs.
        return runtime._progress(home, args, session_id)
    if runtime.policy(home) == "off":
        return {"ok": False, "error": "off", "note": runtime.OFF}
    reason = work_broker.unavailable_reason()
    if reason:
        return {"ok": False, "error": "unavailable", "note": reason}
    room = None
    if not runtime.is_bot_chat(session_id, home):
        inside = runtime._workstream(session_id, home)[1]
        if inside is not None and name in runtime.WORKER_READS:
            return runtime._worker_read(home, inside, name, args)
        if inside is not None:
            return {"ok": False, "error": "not_bot_chat", "note": runtime.IN_WORKSTREAM}
        try:
            room = room_work.room_of(session_id, home, work_broker.profile_of(home))
        except room_work.ElsewhereOwn:
            return {"ok": False, "error": "room_elsewhere", "note": room_work.ELSEWHERE_OWN}
        except room_work.OthersHere:
            return {"ok": False, "error": "room_with_others", "note": room_work.WITH_OTHERS}
        except room_work.NoReportsHere:
            return {"ok": False, "error": "legacy_group", "note": room_work.LEGACY_GROUP}
        except room_work.NotAMember:
            return {"ok": False, "error": "not_a_member", "note": room_work.NOT_A_MEMBER}
        except room_work.Unreadable:
            return {"ok": False, "error": "unavailable", "note": room_work.UNREADABLE}
        chat = str(session_id or "").strip()
        if (
            room is None
            and name == "work_propose"
            and chat
            and not runtime._is_child(chat)
            and not runtime._from_a_peer(chat)
        ):
            # Any chat of the bot's may ask a question that waits on the user
            # (Eric, 2026-11-21): its answer comes back to that chat.
            return runtime._answer_for_another_chat(
                home, args, session_id, chat
            ) or work_coord.propose(home, work_store.Store(home), args, session_id, chat=chat)
        if room is None:
            return {"ok": False, "error": "not_bot_chat", "note": runtime.NOT_BOT_CHAT}
        if name not in room_work.TOOLS:
            return {"ok": False, "error": "bot_chat_only", "note": room_work.BOT_CHAT_ONLY}
    if name == "work_note":
        return _note(home, args)
    if name == "work_directory":
        return runtime.directory_tool.handle(runtime._here(home), args, masked=runtime._masked)
    store = work_store.Store(home)
    if name == "work_propose":
        return runtime._answer_for_another_chat(home, args, session_id, "") or work_coord.propose(
            home, store, args, session_id
        )
    if name == "work_list":
        runtime._sweep(home, store)
        return runtime._list(store, args)
    if name == "work_ask":
        return runtime._ask(home, store, args, str(session_id).strip())
    if name == "work_reply":
        return runtime._reply(home, store, args)
    if name == "work_tell":
        return runtime._tell(home, store, args)
    if name == "work_close":
        runtime._sweep(home, store)  # after recovery, which mustn't continue what this closes
        work = store.get(args.get("ref"))
        if work is None:
            return runtime._no_such(args.get("ref"))
        if work.pinned_at and not work.closed_at:
            return {
                "ok": False,
                "ref": work.ref,
                "error": "pinned",
                "note": f"The user pinned {work.ref}, so it stays open until they resolve it. Ask them if "
                "they want it resolved.",
            }
        if work.kind == "ask_in" and work.status in work_store.ACTIVE and not work.closed_at:
            return runtime._decline(home, store, work)
        if work.kind == "ask_out" and work.status == "waiting" and not work.closed_at:
            return runtime._withdraw(home, store, work)
        if work.kind == "workstream" and work.status in ("starting", "running", "needs_you"):
            return {
                "ok": False,
                "ref": work.ref,
                "error": "still_running",
                "note": f"{work.ref} is still working. Stop it first with work_stop, or let it finish.",
            }
        if work.closed_at:
            return {
                "ok": True,
                "ref": work.ref,
                "title": work.title,
                "note": f"{work.ref} is already closed.",
            }
        if work.kind == "workstream" and work.reopened_at > work.turn_at:
            return {
                "ok": False,
                "ref": work.ref,
                "error": "reopened",
                "note": f"The user reopened {work.ref}, so it stays open until they resolve it or it runs again.",
            }
        store.update(work.ref, closed_at=time.time(), resolved_by="bot")
        store.set_meta(_SHOWN + work.ref, "")  # its cards go with it
        _show_in_desktop(store, work)
        closed = {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "note": f"Closed {work.ref}: {work.title}. It's in the user's Resolved list now.",
        }
        left = _tidy_worktree(store, work.ref)
        if left and not left.get("pruned"):
            closed["worktree"] = left
            closed["note"] += (
                f" Its worktree is kept at {left.get('path')} (branch {left.get('branch')}): it has "
                "work in it. Tell the user, who decides whether to merge it."
            )
        return closed
    broker = work_broker.Broker(home)
    runtime._sweep(home, store, broker)
    if name == "work_start":
        if room is not None:
            return runtime._start(home, store, broker, args, runtime._bot_chat_of(home), room=room)
        if store.coordination() == "ask" and work_coord.self_started(home, session_id, store):
            return {"ok": False, "error": "ask_first", "note": work_coord.ASK_FIRST_START}
        return runtime._start(home, store, broker, args, str(session_id).strip())
    work = store.get(args.get("ref"))
    if work is None:
        return runtime._no_such(args.get("ref"))
    if name == "work_read":
        return runtime._read(home, work, bool(args.get("transcript")))
    if work.kind != "workstream":
        what = (
            (
                f"{work.ref} is your ask to {runtime._ask_bot(work)}; its answer comes back to you. To add to it, ask "
                "again with work_ask."
            )
            if work.kind == "ask_out"
            else (
                f"{work.ref} is an ask from {runtime._ask_bot(work)}. Answer it with work_reply, or start a workstream for it."
            )
        )
        return {"ok": False, "ref": work.ref, "error": "ask", "note": what}
    # How independently the Bot Chat acts counts only in a turn it started
    # itself (a work update's): the user's own message is acted on as it says.
    setting = store.coordination() if room is None else "off"
    own = setting != "off" and work_coord.self_started(home, session_id, store)
    if own and work.left_alone_at:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "left_alone",
            "note": work_coord.LEFT_ALONE.format(ref=work.ref),
        }
    if name == "work_stop":
        if own and setting == "ask":
            return {
                "ok": False,
                "ref": work.ref,
                "error": "ask_first",
                "note": work_coord.ASK_FIRST_STOP.format(ref=work.ref),
            }
        return _stop(runtime, store, broker, work)
    if own:
        count = work_coord.too_many_own_sends(store, work.ref)
        if count:
            return {
                "ok": False,
                "ref": work.ref,
                "error": "too_many",
                "note": work_coord.TOO_MANY.format(ref=work.ref, count=count),
            }
    # Its next report goes where it was last sent from: this room, or the Bot
    # Chat. Set before the send, so a turn that ends first, or a restart's
    # lost-send notice, reaches whoever sent it; put back if nothing was sent.
    here = (
        runtime._room_reply(room)
        if room is not None
        else {"to": "coordinator", "session": str(session_id).strip()}
    )
    before = work.reply_to or {}
    moved = before != here and (room is not None or runtime._in_room(work))
    if moved:
        work = store.update(work.ref, reply_to=here) or work
    sent: dict = {}
    try:
        sent = runtime._send(
            home,
            store,
            broker,
            work,
            args,
            str(session_id),
            in_room=room is not None,
            own=own,
            ask_first=own and setting == "ask",
        )
    finally:
        if moved and not sent.get("ok"):
            store.update(work.ref, reply_to=before)
    return sent


def _stop(
    runtime: ModuleType, store: work_store.Store, broker: work_broker.Broker, work: work_store.Work
) -> dict:
    home = store.home
    # Marked first: the interrupted turn's end, which may come before
    # the interrupt returns, then reads as the stop, not as finished.
    store.update(work.ref, status="stopped")
    with runtime._wake_lock:
        runtime._redirecting.discard((str(home), work.ref))
        # A stop is its end, whatever its agents bring.
        waited = runtime._held.pop((str(home), work.ref), None) is not None
        waiting = runtime._held_timers.pop((str(home), work.ref), None)
        children = set(runtime._agents.get((str(home), work.ref)) or ())
        running = bool(children)
        if running or waited:
            # Hermes stops them with a running turn only: the turns their
            # results start find the row stopped and are stopped too. Their
            # last may have ended already, its results' turn still to come.
            now = time.time()
            if len(runtime._stopped_agents) > 512:
                for stale in [
                    owner
                    for owner, (at, _) in runtime._stopped_agents.items()
                    if now - at >= runtime.STOPPED_AGENTS_S
                ]:
                    del runtime._stopped_agents[stale]
            runtime._stopped_agents[(str(home), work.ref)] = (now, 0.0 if running else now)
    if waiting is not None:
        waiting.cancel()
    if waited:
        runtime._keep_held(home, work.ref, None)
    try:
        stopped = broker.stop(work.session_id)
    except Exception as error:
        store.update(work.ref, status=work.status, only_if=("stopped",))
        if not isinstance(error, work_broker.BrokerError):
            runtime.logger.warning("conduit_push: stopping a workstream failed", exc_info=True)
            error = type(error).__name__
        return {
            "ok": False,
            "ref": work.ref,
            "error": "hermes",
            "note": f"Hermes couldn't stop it: {error}",
        }
    # Its background agents go with it (app issue 2206), once its turn has
    # stopped: a stop Hermes refused leaves them running with it.
    agents = runtime._stop_agents(children) if children else 0
    with_agents = runtime._with_agents(agents)
    # A stop ends the continued turn too: the next restart may continue it again.
    store.set_meta(runtime._CONTINUED + work.ref, "")
    if stopped:
        return {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "status": "stopped",
            "note": f"Stopped {work.ref}: {work.title}{with_agents}. work_send continues it.",
        }
    if work.status in ("starting", "running", "needs_you"):
        # Nothing was running, so the row's turn has ended (its end may
        # have come while this stop was marked): it stays stopped.
        if work.status == "starting":
            # Or its brief's turn hasn't begun yet: when it does, it's stopped.
            store.set_meta(runtime._STOPPED_START + work.ref, str(time.time()))
        return {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "status": "stopped",
            "note": (
                f"{work.ref} wasn't working on anything; it's marked stopped{with_agents}. "
                "work_send continues it."
            ),
        }
    if children:
        # Its agents ran on (stopped from its chat, say): they're stopped, and
        # so is it, so their results' turn finds it stopped, as the app's Stop.
        return {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "status": "stopped",
            "note": (
                f"Stopped {work.ref}{with_agents}. "
                + (
                    ""
                    if with_agents
                    else "Its background agents run on, but their results won't start it. "
                )
                + "work_send continues it."
            ),
        }
    store.update(work.ref, status=work.status, only_if=("stopped",))
    return {
        "ok": True,
        "ref": work.ref,
        "title": work.title,
        "status": work.status,
        "note": f"{work.ref} wasn't working on anything.",
    }
