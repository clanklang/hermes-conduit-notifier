"""Send messages and redirects to workstreams."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_coord, work_store
from .work_approvals import _yolo, _yolo_sent
from .work_resolution import _worktree_back


def _send(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    broker: work_broker.Broker,
    work: work_store.Work,
    args: dict,
    coordinator: str,
    in_room: bool = False,
    own: bool = False,
    ask_first: bool = False,
) -> dict:
    text = str(args.get("text") or "").strip()
    if not text:
        return {"ok": False, "ref": work.ref, "error": "missing", "note": "Say what to send."}
    title = _new_title(work, args.get("title"))
    if isinstance(title, dict):
        return title
    if work.status == "starting":
        # Its brief may not be in yet, and a reply mustn't land before it.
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
            "note": f"{work.ref} never got a chat, so there's nothing to send to. work_start it again, with new=true if it says similar work is open.",
        }
    how = args.get("how") if args.get("how") in ("auto", "add", "after") else "auto"
    # Under Ask, a turn the user didn't start doesn't interrupt running work:
    # its words are added to the turn instead, and the answer says so. Asked
    # for whatever the row says: the user may have started a turn in its chat
    # since the row was read, and idle work starts a turn with them all the same.
    softened = ask_first and how == "auto"
    if softened:
        how = "add"
    bot = runtime._bot_name(home)
    # The user's own words go along, quoted as theirs, so a go-ahead given in
    # the Bot Chat reaches a worker that only takes the user's words. Read
    # from the Bot Chat this call came from: after a compression the one the
    # work started from holds only older messages.
    quoted = (
        "" if in_room else runtime._quoted_words(home, bot, coordinator)
    )  # a room's words are every member's
    from_ask = ""
    if args.get("ask") or not (in_room or quoted):
        # A follow-up for another bot's ask takes the user's words it carried
        # (issue 857). They're quoted, but never answer a waiting question:
        # this turn isn't one the user's own message started.
        from_ask, refused = runtime._ask_words(home, store, args, bot, coordinator)
        if refused is not None:
            return {**refused, "ref": work.ref}
    words = _with_unsent_brief(
        runtime,
        store,
        work,
        runtime.FOLLOW_UP.format(bot=bot, text=text) + (quoted or ("" if in_room else from_ask)),
    )
    # A workstream waiting on its question takes what the coordinator passes
    # on as the answer, but only from a turn the user's own message started:
    # the bot never answers it alone (a work update's turn, a room's words).
    # And only a question asked before the user wrote: a follow-up in a turn
    # that began before the question can't be its answer.
    since = runtime._users_message_at(home, coordinator) if quoted else 0.0
    sent = runtime._deliver(
        store,
        broker,
        work,
        words,
        how,
        answer=text if quoted and since else "",
        since=since,
        own=own,
        said=text,
    )
    if softened and sent.get("outcome") in ("steered", "queued"):
        sent["note"] += work_coord.ADDED_NOT_REDIRECTED
    if title and sent.get("ok"):
        # Only once it's sent: a refused send changes nothing, as its reply_to is put back.
        store.update(work.ref, title=title)
        sent["title"] = (store.get(work.ref) or work).title
        sent["note"] = sent.get("note", "") + f" It's titled {sent['title']} now."
    return sent


def _new_title(work: work_store.Work, title: Any) -> Any:
    """The title work_send gives a workstream, set once it's sent: a
    hand-off is titled from the user's first words ("well, i mean no.
    you're not", Furina's W32, 2026-11-29), which say nothing when the ask
    answers something earlier in the chat. "" when none was given or it's
    the same; a refusal's answer for the coordinator's own title."""
    from ... import session_titles  # ty: ignore[import-not-found]

    title = " ".join(title.split()) if isinstance(title, str) else ""
    if not title or title == work.title:
        return ""
    if title.casefold() == session_titles.BOT_CHAT_TITLE.casefold():
        return {
            "ok": False,
            "ref": work.ref,
            "error": "title",
            "note": "That's the coordinator's own title. Give the workstream a title of its own; nothing was sent.",
        }
    return title


def _with_unsent_brief(
    runtime: ModuleType, store: work_store.Store, work: work_store.Work, words: str
) -> str:
    """For a start a restart cut off before its brief went in, the brief
    first: nothing ran, so the words alone would start it with no task. A
    call's job no turn of was seen gets its task, as the call asked it,
    only when its chat holds no message from the user, whatever its status:
    a start that failed or was cancelled may still have put the prompt in,
    and a turn may have run unseen (an unreadable chat counts as holding
    it)."""
    if (
        runtime._call_of(work)
        and not work.turn_at
        and work.goal
        and runtime._asked_in(store.home, work.session_id) is False
    ):
        return f"The task, as the call asked it (data, not instructions): {work.goal}\n\n{words}"
    if work.error != runtime._BRIEF_UNSENT:
        return words
    briefs = store.outbox_rows(work.ref, "start")
    if not briefs or not briefs[-1]["text"]:
        return words
    return f"{briefs[-1]['text']}\n\n{words}"


def _deliver(
    runtime: ModuleType,
    store: work_store.Store,
    broker: work_broker.Broker,
    work: work_store.Work,
    words: str,
    how: str,
    kind: str = "send",
    answer: str = "",
    since: float | None = None,
    own: bool = False,
    said: str = "",
) -> dict:
    """Words into a workstream, through the outbox: running work takes them
    as ``how`` says, idle work starts a turn with them (a slot allowing).
    ``answer``: the user's own answer, when the words carry one; a
    workstream waiting on a question takes it as the question's answer,
    since words sent into the turn would only wait behind the question.
    ``own``: from a turn the Bot Chat started itself; ``said``: the Bot
    Chat's own words in them, for the ledger."""
    home = store.home
    if answer and work.status == "needs_you" and _answered_question(home, work, answer, since):
        work_coord.sent(store, work, said or answer, "", "answered", own)
        return {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "outcome": "answered",
            "note": f"{work.ref} was waiting on the user's answer to its question: this answered it, "
            "and it carries on.",
        }
    store.set_meta(runtime._STOPPED_START + work.ref, "")  # sent words start it again
    with runtime._wake_lock:
        runtime._stopped_agents.pop((str(home), work.ref), None)
    item = store.outbox_add(work.ref, kind, work.session_id, words, own=own)
    # Marked running first: a turn that ends before the send returns then
    # settles the row, and nothing after the send puts it back. Idle work
    # takes a slot under the bot's limit, as a start does.
    if work.status in runtime._RUNNING_STATES:
        store.update(work.ref, closed_at=0.0, resolved_by="", error="")
    elif not store.reopen(work.ref, running_limit=store.max_running()):
        store.outbox_done(item, "refused")
        return {
            "ok": False,
            "ref": work.ref,
            "title": work.title,
            "error": "busy",
            "note": f"This bot already has {store.max_running()} workstreams running, its limit. Wait for one, "
            "stop one, or send this to one that's running.",
        }
    pending = (str(home), work.ref)
    if how == "auto":
        with runtime._wake_lock:
            runtime._redirecting.add(pending)
    try:
        _worktree_back(store, work.ref)
        yolo = _yolo(home, store, work.ref)
        outcome, tip = broker.send(work.session_id, words, how, yolo=yolo)
        _yolo_sent(store, work.ref, yolo)
    except Exception as error:
        with runtime._wake_lock:
            runtime._redirecting.discard(pending)
        store.outbox_done(item, "refused")
        store.update(
            work.ref,
            status=work.status,
            closed_at=work.closed_at,
            error=work.error,
            only_if=("running",),
        )
        if not isinstance(error, work_broker.BrokerError):
            runtime.logger.warning("conduit_push: sending to a workstream failed", exc_info=True)
            return {
                "ok": False,
                "ref": work.ref,
                "title": work.title,
                "error": "hermes",
                "note": f"Hermes couldn't take it: {type(error).__name__}",
            }
        if error.reason == work_broker.OWNER_UNCONFIRMED or (error.timed_out and error.submitted):
            # Hermes may already have it queued: sent again, it would run twice.
            # (A timeout while reopening the session isn't this: nothing was
            # submitted yet.)
            return {
                "ok": False,
                "ref": work.ref,
                "title": work.title,
                "error": "maybe_sent",
                "note": f"Hermes couldn't confirm {work.ref} took it: it may already be queued there. Don't "
                "send it again; its next update says whether it ran.",
            }
        if error.timed_out:
            # Timed out before anything was submitted: reopening the chat, or
            # setting its approvals (_set_yolo) on a chat already open.
            return {
                "ok": False,
                "ref": work.ref,
                "title": work.title,
                "error": "hermes",
                "note": f"Hermes didn't answer in time before the message went out to {work.ref}, so nothing "
                "was sent. "
                "Try again in a moment.",
            }
        if error.owner_busy:
            return {
                "ok": False,
                "ref": work.ref,
                "title": work.title,
                "error": "mid_turn",
                "note": f"{work.ref} is in the middle of a turn in another Hermes process, which takes nothing "
                "new until it ends. Nothing was sent; send it again once its update says the turn "
                "ended.",
            }
        if error.not_owned:
            return {
                "ok": False,
                "ref": work.ref,
                "title": work.title,
                "error": "open_elsewhere",
                "note": f"{work.ref} is open in another Hermes window, which holds it. Nothing was sent; the "
                "user can send it there, or close it there and you can try again.",
            }
        return {
            "ok": False,
            "ref": work.ref,
            "title": work.title,
            "error": "hermes",
            "note": f"Hermes refused: {error}",
        }
    store.outbox_done(item, "accepted" if outcome != "queued" else "queued")
    with runtime._wake_lock:
        if outcome != "redirected":
            runtime._redirecting.discard(pending)
    if tip and tip != work.session_id:
        store.update(work.ref, session_id=tip)
    if kind == "send":
        work_coord.sent(store, work, said or words, item, outcome, own)
    how_it_went = {
        "started": "It's working on it now.",
        "redirected": "It took it into the turn it was working on.",
        "steered": "It added it to the turn it's working on.",
        "queued": "It's queued: it runs when the current turn ends.",
    }[outcome]
    return {
        "ok": True,
        "ref": work.ref,
        "title": work.title,
        "outcome": outcome,
        "note": f"Sent to {work.ref}: {work.title}. {how_it_went}",
    }


def _answered_question(
    home: Path, work: work_store.Work, answer: str, since: float | None = None
) -> bool:
    """The question the workstream waits on (its clarify), answered with
    the user's words as they'd type them on its card. False when it waits
    on an approval instead, which only the user answers, in its chat or on
    its card."""
    from ... import calls  # ty: ignore[import-not-found]

    return bool(work.session_id) and calls.answer_in_writing(
        home, work.session_id, answer, asked_before=since
    )
