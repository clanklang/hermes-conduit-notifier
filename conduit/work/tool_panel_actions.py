"""Handle Work panel mutations and approvals."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_coord, work_store
from .shown_cards import _SHOWN
from .work_resolution import _show_in_desktop, _tidy_worktree
from .work_text import _cut


def app_act(
    runtime: ModuleType, home: Path, ref: Any, action: str, body: dict | None = None
) -> dict:
    """The user's own action on a workstream from Conduit: ``send`` their
    words straight into it (Reply in W3), ``stop`` it, ``continue`` it or
    ``check`` first after a restart. No Bot Chat turn: the coordinator sees
    it in its next digest. The answer has ``ok``, the row as it is now, and
    ``error`` with a ``note`` when nothing was done. A question's id (P1)
    for ``ref`` is their Approve or Decline on its card (``_app_answer``)."""
    home = Path(home)
    body = body if isinstance(body, dict) else {}
    if work_coord.is_question(ref):
        done = _app_answer(runtime, home, str(ref).strip().upper(), action, body)
        done.pop("told", None)
        return done
    if action not in runtime.APP_ACTIONS:
        return {"ok": False, "error": "unknown_action", "note": f"There's no {action} for work."}
    if action in runtime.APP_APPROVAL:
        # Every approval tap is logged as it arrives, refused or not, so one
        # that answered nothing can be traced afterwards (an overview Approve
        # that looked taken, 2026-11-08).
        runtime.logger.info(
            "conduit_push: %s %s for %r arrived",
            _cut(" ".join(str(ref).split()), 40),
            action,
            _app_request_id(body),
        )
    if runtime.policy(home) == "off":
        return {"ok": False, "error": "off", "note": "Bot workstreams are off for this bot."}
    if action in runtime.APP_MANAGE:
        store = work_store.Store(home) if work_store.exists(home) else None
        if store is None or store.get(ref) is None:
            return {
                "ok": False,
                "error": "no_such_work",
                "note": "That isn't one of this bot's workstreams.",
            }
        if runtime.copy_for(home) is sys.modules[__name__]:
            runtime._sweep(
                home, store
            )  # a run cut off is interrupted, not running, before it's filed
        with runtime._app_lock:
            return _app_manage_act(runtime, store, str(ref), action)
    reason = work_broker.unavailable_reason()
    if reason:
        return {"ok": False, "error": "unavailable", "note": reason}
    store = work_store.Store(home)
    broker = work_broker.Broker(home)
    if runtime.copy_for(home) is sys.modules[__name__]:
        runtime._sweep(home, store, broker)  # before any action, as the tools do
    work = store.get(ref)
    if work is None or work.kind != "workstream":
        return {
            "ok": False,
            "error": "no_such_work",
            "note": "That isn't one of this bot's workstreams.",
        }
    if work.closed_at:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "status": work.status,
            "note": f"{work.ref} is resolved. Reopen it first.",
        }
    if not work.session_id:
        if work.status in runtime._RUNNING_STATES:
            return {
                "ok": False,
                "ref": work.ref,
                "error": "starting",
                "note": f"{work.ref} is still being started.",
            }
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "status": work.status,
            "note": f"{work.ref} never started, so there's nothing to send to. Ask the bot to start it again.",
        }
    with runtime._app_lock:
        # One action at a time: a second tap on Continue sees the first's row.
        return _app_act(runtime, store, broker, work.ref, action, body)


def _answer_for_another_chat(
    runtime: ModuleType, home: Path, args: dict, session_id: Any, chat: str
) -> dict | None:
    """work_propose's id and answer for a question another of the bot's
    chats asked (``chat`` is this one's, "" for the Bot Chat): the user
    answered it here, typed or said on a call. It's recorded as theirs and
    the chat that asked is told, as a tapped answer is, so the answer
    reaches the chat that waits on it. None for a question asked here, or
    an answer work_propose refuses (it says why)."""
    wanted = str(args.get("id") or "").strip().upper()
    if not wanted or args.get("withdraw") or not work_store.exists(home):
        return None
    asked = work_store.Store(home).proposal(wanted)
    if asked is None or asked["status"] != "open" or (asked.get("chat") or "") == chat:
        return None
    if not work_coord.user_wrote(home, session_id):
        return None
    status, choice = work_coord.answer_given(asked, " ".join(str(args.get("answer") or "").split()))
    if not status:
        return None
    words = " ".join(str(args.get("note") or "").split())
    if status == "answered":
        done = _app_answer(
            runtime, home, wanted, work_coord.APP_PICK, {"choice": choice}, note=words
        )
    else:
        done = _app_answer(
            runtime,
            home,
            wanted,
            next(key for key, value in work_coord.APP_ANSWERS.items() if value == status),
            note=words,
        )
    told = done.pop("told", False)
    if done.get("ok"):
        done["note"] = (
            f"Kept: the user's answer to {wanted}, which another chat asked, went to that chat, which "
            "acts on it. Tell them in a line that you passed it on."
            if told
            else f"Kept: the user's no to {wanted} stays on your Bot Chat's board, so it isn't asked again. "
            "Tell them in a line."
        )
    return done


def _app_answer(
    runtime: ModuleType,
    home: Path,
    item: str,
    action: str,
    body: dict | None = None,
    note: str = "",
) -> dict:
    """The user's answer on a question the bot asked them (work_propose),
    tapped on its card: Approve or Decline, ``dismiss`` (no answer), or ``answer`` with the body's
    ``choice``, recorded as their own. It goes to the chat that asked as a
    work update that is theirs, so it acts on it under Ask Me First too: the
    Bot Chat, or the other chat the question was asked in. A Bot Chat's no
    to a question it waited on only stays on its board."""
    body = body if isinstance(body, dict) else {}
    if action == work_coord.APP_PICK:
        answer, choice = "answered", " ".join(str(body.get("choice") or "").split())
    elif action == work_coord.APP_DISMISS:
        answer, choice = "dismissed", ""
    else:
        answer, choice = work_coord.APP_ANSWERS.get(action), ""
    if answer is None:
        return {
            "ok": False,
            "error": "unknown_action",
            "note": f"There's no {action} for a question.",
        }
    if not work_store.exists(home):
        return {
            "ok": False,
            "error": "no_such_work",
            "note": "That isn't one of this bot's questions.",
        }
    store = work_store.Store(home)
    asked = store.proposal(item)
    if asked is None:
        return {
            "ok": False,
            "error": "no_such_work",
            "note": "That isn't one of this bot's questions.",
        }
    if not asked.get("chat") and runtime.policy(home) == "off":
        return {"ok": False, "error": "off", "note": "Bot workstreams are off for this bot."}
    # Asked before the lock: _bot_chat_of may read the bot's settings.
    coordinator = asked.get("chat") or runtime._bot_chat_of(home)
    with runtime._app_lock:
        # One about work resolved since the card was drawn has nothing left to decide.
        work_coord.open_questions(store)
        # One answer: a second tap finds it answered. The answer and its line
        # for the chat are one write (the outbox row).
        done = work_coord.answer_tapped(store, item, answer, coordinator, choice, note)
    line, kept = done.pop("line", ""), done.pop("outbox", "")
    if line:
        runtime._queue_wake(home, coordinator, line, kind="answer", item=kept)
    # For work_propose's note (_answer_for_another_chat): whether the chat that asked was told.
    done["told"] = bool(line)
    return done


def _app_manage_act(runtime: ModuleType, store: work_store.Store, ref: str, action: str) -> dict:
    work = store.get(ref)
    if work is None:
        return {
            "ok": False,
            "error": "no_such_work",
            "note": "That isn't one of this bot's workstreams.",
        }
    if action not in runtime._app_manage(work):
        if action == "resolve" and not work.closed_at:
            note = (
                f"{work.ref} is still working. Stop it first, or let it finish."
                if work.kind == "workstream"
                else f"{work.ref} is still waiting on an answer."
            )
            error = "still_running"
        else:
            error = "not_now"
            note = {
                "pin": f"{work.ref} is already pinned.",
                "unpin": f"{work.ref} isn't pinned.",
                "leave_alone": f"The bot is already kept out of {work.ref}.",
                "coordinate": f"The bot isn't kept out of {work.ref}.",
                "resolve": f"{work.ref} is already resolved.",
                "reopen": f"{work.ref} isn't resolved.",
            }.get(action, f"{work.ref} can't {action} now.")
            if action == "reopen" and work.closed_at:
                note = f"{work.ref} was closed without an answer, so it can't be reopened. Ask the bot to ask again."
            if work.closed_at and action in ("pin", "unpin", "leave_alone", "coordinate"):
                note = f"{work.ref} is resolved. Reopen it first."
        return {"ok": False, "ref": work.ref, "error": error, "status": work.status, "note": note}
    now = time.time()
    if action == "pin":
        done = store.update(work.ref, pinned_at=now)
    elif action == "unpin":
        done = store.update(work.ref, pinned_at=0.0)
    elif action == "leave_alone":
        done = store.update(work.ref, left_alone_at=now)
    elif action == "coordinate":
        done = store.update(work.ref, left_alone_at=0.0)
    elif action == "resolve":
        # Only as it was: a run that began meanwhile isn't resolved under it.
        done = store.update(
            work.ref, only_if=(work.status,), closed_at=now, resolved_by="user", pinned_at=0.0
        )
        if done is not None:
            store.set_meta(_SHOWN + work.ref, "")  # its cards go with it
    else:
        # Stamps its change, so the coordinator's next note shows it's back.
        done = store.update(work.ref, closed_at=0.0, resolved_by="", reopened_at=now)
    if done is None:
        current = store.get(work.ref)
        status = current.status if current else work.status
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "status": status,
            "note": f"{work.ref} is {status.replace('_', ' ')} now, so it wasn't {action}d."
            if action == "resolve"
            else f"{work.ref} changed meanwhile. Try again.",
        }
    if action == "resolve" and done.kind == "workstream":
        _tidy_worktree(store, done.ref)  # removed only when it holds nothing
        _show_in_desktop(store, done)
    return {
        "ok": True,
        "ref": work.ref,
        "status": done.status,
        "work": runtime._app_row(store, done),
    }


def _app_act(
    runtime: ModuleType,
    store: work_store.Store,
    broker: work_broker.Broker,
    ref: str,
    action: str,
    body: dict,
) -> dict:
    work = store.get(ref)
    if work is None:
        return {
            "ok": False,
            "error": "no_such_work",
            "note": "That isn't one of this bot's workstreams.",
        }
    if action in runtime.APP_APPROVAL:
        return _app_answer_approval(runtime, store, broker, work, action, body)
    uncertain = runtime._app_uncertain(store, work)
    allowed = runtime._app_actions(work, uncertain)
    if action not in allowed:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "starting" if work.status == "starting" else "not_now",
            "status": work.status,
            "note": f"{work.ref} can't {action} while it's {work.status.replace('_', ' ')}.",
        }
    if action == "stop":
        if work.status == "interrupted":
            # Nothing runs: the user decided it stays stopped.
            # Its check stays: a later Continue still says the step may have run.
            if store.update(work.ref, status="stopped", only_if=("interrupted",)) is None:
                now = store.get(work.ref)
                status = now.status if now else work.status
                return {
                    "ok": False,
                    "ref": work.ref,
                    "error": "not_now",
                    "status": status,
                    "note": f"{work.ref} is {status.replace('_', ' ')} now, so it wasn't stopped.",
                }
            answer = {"ok": True, "ref": work.ref, "status": "stopped"}
            # Stopped from its chat while its agents ran: they go too, and
            # their results' turn finds it stopped (app issue 2206).
            key = (str(store.home), work.ref)
            with runtime._wake_lock:
                children = set(runtime._agents.get(key) or ())
                if children:
                    runtime._stopped_agents[key] = (time.time(), 0.0)
            if children:
                runtime._stop_agents(children)
        else:
            answer = runtime._stop(store, broker, work)
        if answer.get("ok"):
            # The tool's note names work_send; the user continues it here.
            answer["note"] = f"Stopped {work.ref}. Continue it, or reply, when you're ready."
    else:
        if action == "send":
            text = body.get("text")
            text = text.strip() if isinstance(text, str) else ""
            if not text:
                return {
                    "ok": False,
                    "ref": work.ref,
                    "error": "missing",
                    "note": "Type what to send.",
                }
            if len(text) > runtime.APP_TEXT_CHARS:
                return {
                    "ok": False,
                    "ref": work.ref,
                    "error": "too_long",
                    "note": f"That's longer than {runtime.APP_TEXT_CHARS} characters, so nothing was sent. Shorten it, "
                    "or open the chat and send it there.",
                }
            words = text
            if work.error == runtime._BRIEF_UNSENT or (runtime._call_of(work) and not work.turn_at):
                # Nothing ran: the brief it never had goes in, with the reply.
                words = runtime._with_unsent_brief(
                    store, work, f"The user adds, from Conduit:\n{text}"
                )
            how = body.get("how") if body.get("how") in ("auto", "add", "after") else "auto"
        elif action == "check":
            words = runtime.APP_CHECK.format(
                check=store.get_meta(runtime._CHECK + work.ref) or runtime.APP_CHECK_DEFAULT
            )
            how = "after"
        else:
            step = (
                "its first steps"
                if work.error == runtime._BRIEF_TAKEN
                else work.error.removeprefix("stopped by a restart during ").split(
                    f". {runtime._LOST_REPLY}"
                )[0]
                if work.error
                else ""
            )
            words = (
                runtime.APP_CONTINUE_UNCERTAIN.format(step=step or "a step")
                if uncertain
                else runtime.APP_CONTINUE
            )
            how = "after"
        answer = runtime._deliver(
            store,
            broker,
            work,
            words,
            how,
            kind="user_send",
            answer=words if action == "send" else "",
        )
        if answer.get("ok") and action in ("check", "continue"):
            store.set_meta(runtime._CHECK + work.ref, "")
    now = store.get(work.ref)
    if now is not None:
        answer["work"] = runtime._app_row(store, now, broker=broker)
    return answer


def _app_request_id(body: dict) -> str:
    """An approval tap's request id as logged: one line, cut short."""
    request_id = body.get("request_id")
    return _cut(" ".join(request_id.split()), 120) if isinstance(request_id, str) else ""


def _app_answer_approval(
    runtime: ModuleType,
    store: work_store.Store,
    broker: work_broker.Broker,
    work: work_store.Work,
    action: str,
    body: dict,
) -> dict:
    """Approve once or deny the approval the workstream waits on, by its
    request id: the one the card showed, never another."""
    request_id = body.get("request_id") if isinstance(body.get("request_id"), str) else ""
    shown_id = _app_request_id(body)
    if not request_id:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "missing",
            "note": "Which approval? Open its chat to answer it.",
        }
    if work.status != "needs_you":
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "status": work.status,
            "note": f"{work.ref} isn't waiting on that any more.",
        }
    if action == "approve":
        # Approve only what a card can show whole: read it again by its id.
        try:
            pending = broker.approvals(work.session_id, fresh=True)
        except Exception as error:
            return {
                "ok": False,
                "ref": work.ref,
                "error": "hermes",
                "note": f"Hermes didn't answer: {_cut(str(error), 200)}",
            }
        asked = next((entry for entry in pending if entry.get("request_id") == request_id), None)
        if asked is None:
            runtime.logger.info(
                "conduit_push: %s approve for %r found no such request; Hermes waits on %s",
                work.ref,
                shown_id,
                [entry.get("request_id") for entry in pending],
            )
            return {
                "ok": False,
                "ref": work.ref,
                "error": "not_now",
                "status": work.status,
                "note": f"{work.ref} isn't waiting on that any more.",
            }
        if not runtime._app_approvable(str(asked.get("command") or "")):
            return {
                "ok": False,
                "ref": work.ref,
                "error": "deny_only",
                "note": "The card can't show all of that command. Approve it in its chat, or deny it here.",
            }
    try:
        answered = broker.answer_approval(work.session_id, request_id, runtime.APP_APPROVAL[action])
    except Exception as error:
        # It may have reached Hermes before the error: the log says so.
        runtime.logger.warning(
            "conduit_push: %s %s for %r in %s failed",
            work.ref,
            action,
            shown_id,
            work.session_id,
            exc_info=True,
        )
        return {
            "ok": False,
            "ref": work.ref,
            "error": "hermes",
            "note": f"Hermes didn't take it: {_cut(str(error), 200)}",
        }
    runtime.logger.info(
        "conduit_push: %s %s for %r in %s: Hermes %s it",
        work.ref,
        action,
        shown_id,
        work.session_id,
        "took" if answered else "didn't take",
    )
    if not answered:
        return {
            "ok": False,
            "ref": work.ref,
            "error": "not_now",
            "status": work.status,
            "note": f"{work.ref} isn't waiting on that any more.",
        }
    answer = {"ok": True, "ref": work.ref}
    now = store.get(work.ref)
    if now is not None:
        answer["status"] = now.status
        row = runtime._app_row(store, now, broker=broker)
        # Hermes' answer hook may not have run yet: the answered one isn't offered again.
        if (row.get("approval") or {}).get("request_id") == request_id:
            row["approval"] = None
        answer["work"] = row
    return answer
