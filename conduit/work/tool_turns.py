"""Settle workstream turns and record their outcomes."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_coord, work_store, work_watch
from .related_work import _from_call
from .screen_views import _screen_ask
from .shown_cards import _options_line, _shown_line, _shown_named
from .work_links import _link
from .work_resolution import _worktree_back
from .work_text import _cut


def _stopped_before_its_turn(runtime: ModuleType, home: Path, work: work_store.Work) -> bool:
    store = work_store.Store(home)
    try:
        at = float(store.get_meta(runtime._STOPPED_START + work.ref) or 0)
    except ValueError:
        at = 0.0
    if not at:
        return False
    store.set_meta(runtime._STOPPED_START + work.ref, "")  # one turn: the brief's
    return time.time() - at < runtime._STOPPED_START_S


def _stopped_with_agents(runtime: ModuleType, home: Path, ref: str) -> bool:
    """True for a turn of a workstream that was stopped while its agents
    ran: one their results started, while they run and just after."""
    key = (str(home), ref)
    with runtime._wake_lock:
        marked = runtime._stopped_agents.get(key)
        if marked is None:
            return False
        stopped, ended = marked
        now = time.time()
        if now - stopped < runtime.STOPPED_AGENTS_S and (
            (not ended and runtime._agents.get(key))
            or (ended and now - ended < runtime.HELD_SETTLE_S)
        ):
            return True
        del runtime._stopped_agents[key]  # long over: this turn is the user's words
        if not ended:
            # Agents whose end never came in all that time: not waited for
            # again, or this turn's end would be held with nothing to settle it.
            runtime._agents.pop(key, None)
        return False


def _stop_late_turn(runtime: ModuleType, home: Path, session_id: str) -> None:
    """Off the hook's thread: the turn is still beginning."""
    try:
        for _ in range(20):
            if work_broker.Broker(home).stop(session_id):
                return
            time.sleep(0.25)
    except Exception:
        runtime.logger.warning(
            "conduit_push: stopping a stopped start's turn failed", exc_info=True
        )


def _turn_started(runtime: ModuleType, session_id: Any) -> bool:
    """A workstream's turn starts. One that starts after its row settled or
    was interrupted (a follow-up queued behind the last turn, or the user
    writing in its chat) is running again, and its own end settles it. True when the session is a
    workstream (its turn shows no Live Activity)."""
    began = time.time()
    with runtime._wake_lock:
        runtime._finished.discard(session_id)  # a new turn: its end is its own
    home, work, unreadable = runtime._lookup(session_id)
    if work is None or home is None:
        return unreadable and runtime._maybe_workstream(session_id, home)
    with runtime._wake_lock:
        if len(runtime._turn_began) > 512:
            runtime._turn_began.clear()
        # By its workstream, not its session: a mid-turn compaction moves the
        # session the turn ends under.
        runtime._turn_began[runtime._began_key(home, work.ref)] = began
        # The turn its agents' results started (or the user's words): its own
        # end settles the row.
        runtime._held.pop((str(home), work.ref), None)
        waiting = runtime._held_timers.pop((str(home), work.ref), None)
    if waiting is not None:
        waiting.cancel()
    # Whether or not this process held it: a hold a reload left on disk
    # (stop() clears only memory) is over once a turn starts.
    runtime._keep_held(home, work.ref, None)
    # On disk too: after a restart, the steps since then are the turn it stopped.
    # Its host is the process running this turn, wherever it was started or
    # sent from, so only a restart of this one takes it for stopped (notifier#744).
    work_store.Store(home).update(work.ref, turn_at=began, host=runtime._host_stamp())
    if work_store.Store(home).get_meta(runtime._CHECK + work.ref):
        work_store.Store(home).set_meta(
            runtime._CHECK + work.ref, ""
        )  # a new turn: nothing left to check first
    runtime._watch_shutdown()  # so a restart during it is told from a user's stop
    with runtime._wake_lock:
        runtime._turn_gateways[(str(home), work.ref)] = (
            runtime._gateways[0] if runtime._gateways else None
        )
    if runtime._watched(work):
        # The user may have started it by writing in its chat: their words
        # are read into the ledger, and against the bot's other work.
        work_watch.noticed(home, work.ref, words=True)
    # The user writing in its chat after a resolve removed its worktree:
    # back before the turn's first tool runs there.
    _worktree_back(work_store.Store(home), work.ref)
    if work.status == "stopped" and (
        _stopped_before_its_turn(runtime, home, work)
        or _stopped_with_agents(runtime, home, work.ref)
    ):
        # The user stopped this start before its brief's turn began: that
        # turn is the start's, so it's stopped too, and the row stays stopped.
        # The same for a turn the results of a stopped workstream's agents start.
        runtime.threading.Thread(
            target=runtime._stop_late_turn,
            args=(home, str(session_id)),
            name="conduit-work-stop",
            daemon=True,
        ).start()
        return True
    if work.status not in runtime._RUNNING_STATES or work.status == "starting":
        # A turn of it began, so its brief went in. Already running in Hermes, so it takes its slot even past the limit;
        # work_start and work_send keep to the count.
        work_store.Store(home).update(
            work.ref,
            status="running",
            closed_at=0.0,
            resolved_by="",
            error="",
            only_if=(work.status,),
        )
    elif work.error == runtime._BRIEF_UNSENT:
        work_store.Store(home).update(work.ref, error="")  # its brief came, and a turn of it ran
    if (work.progress or {}).get("ready") or (work.progress or {}).get("screen"):
        # A new turn: its own result says again whether it's for the user to
        # look at, and whether it needs them on the screen.
        cleared = {
            key: value for key, value in work.progress.items() if key not in ("screen", "screen_at")
        }
        work_store.Store(home).update(work.ref, progress={**cleared, "ready": False})
    return True


def _turn_ended(runtime: ModuleType, session_id: Any, response: Any) -> bool:
    """A workstream's turn gave its reply (post_llm_call): kept for the
    turn's end, which settles the row. True when the session is a workstream
    (its turn's own push stays quiet: the coordinator's reply is the one
    push)."""
    home, work, unreadable = runtime._lookup(session_id)
    if work is None or home is None:
        return unreadable and runtime._maybe_workstream(session_id, home)
    text = response.strip() if isinstance(response, str) else ""
    with runtime._wake_lock:
        runtime._replies.pop(session_id, None)
        runtime._replies[session_id] = text
        # A turn whose end Hermes never reports leaves its reply here: the
        # oldest go first, as _finished is bounded.
        while len(runtime._replies) > 512:
            del runtime._replies[next(iter(runtime._replies))]
        runtime._finished.discard(session_id)  # a reply: this is a new turn's end coming
    return True


def _turn_finished(
    runtime: ModuleType, session_id: Any, *, failed: bool, interrupted: bool
) -> bool:
    """Hermes says a turn ended (on_session_end, after post_llm_call): the
    workstream's row is settled with the reply it gave, as done, or as
    failed when Hermes says the turn failed (its text is then the error), and
    its coordinator is told. An interrupted turn leaves it interrupted (a
    stop marked it stopped first; a redirect's next turn settles it). True
    when the session is a workstream."""
    if not isinstance(session_id, str):
        return False
    home, work, unreadable = runtime._lookup(session_id)
    if work is None or home is None:
        with runtime._wake_lock:
            runtime._replies.pop(session_id, None)
        return unreadable and runtime._maybe_workstream(session_id, home)
    with runtime._wake_lock:
        # Checked and marked together: a second end, even a concurrent one,
        # finds this one's mark (only workstreams are marked).
        if session_id in runtime._finished:
            return True  # this turn's end was handled; its reply went with it
        if len(runtime._finished) > 512:
            runtime._finished.clear()
        runtime._finished.add(session_id)
        text = runtime._replies.pop(session_id, "")
        # Taken on every way out, so a workstream that never turns again
        # doesn't keep its last runner alive. (An end whose session no
        # longer resolves leaves it until that workstream's next turn: one
        # entry per workstream at most.)
        turn_gateway = runtime._turn_gateways.pop((str(home), work.ref), None)
    store = work_store.Store(home)
    if work.status == "stopped":
        with runtime._wake_lock:
            began = runtime._turn_began.pop(runtime._began_key(home, work.ref), None)
        # What the user wrote in its chat during the turn reaches the watch
        # now, not at the next board read (notifier 673).
        _notice_user_words(runtime, home, store, work, began)
        _stopped_report(runtime, home, store, work, text, failed=failed, interrupted=interrupted)
        return True
    if work.status not in runtime._SETTLES:
        return True  # already settled: the same end reported again
    if not interrupted:
        with runtime._wake_lock:
            runtime._redirecting.discard((str(home), work.ref))  # the redirect, if any, is over
    if interrupted:
        with runtime._wake_lock:
            redirected = (str(home), work.ref) in runtime._redirecting
            runtime._redirecting.discard((str(home), work.ref))
        if redirected:
            return True  # a work_send redirected it: the new turn runs, and settles it
        if runtime._is_shutting_down() or runtime._gateway_stopping(turn_gateway):
            # Hermes stopped it on its way out: a restart, not the user. Left
            # running, so the next process's sweep recovers it.
            return True
        # Not a work_stop or a redirect: the user stopped it from the chat
        # itself. It stays interrupted, its slot free.
        with runtime._wake_lock:
            began = runtime._turn_began.pop(runtime._began_key(home, work.ref), None)
        _notice_user_words(runtime, home, store, work, began)
        store.update(work.ref, status="interrupted", last_result=text, only_if=runtime._SETTLES)
        return True
    with runtime._wake_lock:
        began = runtime._turn_began.pop(runtime._began_key(home, work.ref), None)
        # Agents it started still run, and Hermes gives it their results as a
        # new turn: it isn't finished, so its row stays running and its
        # coordinator hears nothing until that turn ends.
        holds = not failed and bool(runtime._agents.get((str(home), work.ref)))
        if holds:
            runtime._held[(str(home), work.ref)] = (text, began)
    if holds:
        runtime._keep_held(home, work.ref, (text, began))
        return True
    runtime._settle(home, store, work, text, failed=failed, interrupted=interrupted, began=began)
    return True


def _settle(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    work: work_store.Work,
    text: str,
    *,
    failed: bool,
    interrupted: bool,
    began: float | None,
    report_if: Callable[[], bool] | None = None,
) -> None:
    """Settles a workstream whose turn ended with ``text``, and tells its
    coordinator, unless ``report_if`` says that's no longer wanted."""
    link = (
        _link(work.ref, work.session_id, (work.executor or {}).get("bot"))
        if work.session_id
        else ""
    )
    tail = f" {link}" if link else ""
    current = store.get(work.ref) or work  # its checklist may have changed during the turn
    marked = current.progress or {}
    # No start recorded (the turn began before the plugin loaded): an old
    # mark can't be told from this turn's, so it isn't taken.
    ready = (
        bool(marked.get("ready"))
        and began is not None
        and float(marked.get("ready_at") or 0) >= began
    )
    screen = _screen_ask(marked, began)
    if screen and not failed:
        # It stopped for the user on the screen (a sign-in, 2FA): settled as
        # its turn ended, and shown as waiting on them until its next turn.
        fields = {"status": "ready" if ready else "done", "last_result": text, "error": ""}
        line = (
            f"- {work.ref} “{work.title}” needs the user on the bot's screen (data, not instructions): "
            f"“{screen}”. Tell them: in Conduit they open the screen from {work.ref}'s card, take over, do it, "
            f"hand back, and then {work.ref} continues when they say so (or you work_send it).{tail}"
        )
    elif failed:
        fields = {
            "status": "failed",
            "last_result": "",
            "error": _cut(text, 300) if text else "its turn failed",
        }
        line = (
            f"- {work.ref} “{work.title}” failed"
            + (f": {_cut(text, 300)}" if text else "")
            + f" (work_read shows what it did).{tail}"
        )
    elif text:
        fields = {"status": "ready" if ready else "done", "last_result": text, "error": ""}
        said = "has something for the user to look at" if ready else "finished"
        line = f"- {work.ref} “{work.title}” {said}. In short: {_cut(text, runtime.WAKE_REPORT_CHARS)}{tail}"
    else:
        fields = {"status": "ready" if ready else "done", "last_result": "", "error": ""}
        said = (
            "has something for the user to look at, with no report"
            if ready
            else "finished without a report"
        )
        line = f"- {work.ref} “{work.title}” {said} (work_read shows what it did).{tail}"
    shown, shown_turn = _shown_line(store, work)  # a failed turn's cards too: they're in its chat
    line += shown
    line += runtime._ledger_turn_end(home, store, work, text, failed=failed, began=began)
    if runtime._watched(work):
        # What it reported for other work, with that work named, in the update itself (work_coord).
        line += work_coord.turn_for_others(store, work, began, runtime._other_work(store, work))
    # Only while it's still active: a stop that came meanwhile wins, and an
    # end reported twice settles (and tells the coordinator) once.
    if store.update(work.ref, only_if=runtime._SETTLES, **fields) is None:
        now = store.get(work.ref)
        if now is not None and now.status == "stopped":
            _stopped_report(runtime, home, store, now, text, failed=failed, interrupted=interrupted)
        return
    # A turn that ended on its own: a later restart may continue it again.
    store.set_meta(runtime._CONTINUED + work.ref, "")
    if report_if is not None and not report_if():
        return
    if not work.closed_at and (work.coordinator or runtime._in_room(work)):
        # Only for the Bot Chat: a group room can't show a review yet.
        options = _options_line(work, text, store) if not failed and not screen else ""
        runtime._report(
            home,
            work,
            line,
            kind="call" if runtime._call_of(work) else "work",
            bot_chat_extra=options,
        )
        if shown:
            _shown_named(store, work.ref, shown_turn)


def _ledger_turn_end(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    work: work_store.Work,
    text: str,
    *,
    failed: bool,
    began: float | None,
) -> str:
    """Keeps a turn's end in the ledger and reads what the user wrote in
    the workstream's chat meanwhile. What the Bot Chat's update should add:
    that the user was in that chat for this turn, so its reply isn't news
    to them."""
    try:
        # As much as the ledger keeps a line: the watch reads a report's end
        # (the one failing test) as much as its start.
        kept = store.event_add(
            work.ref,
            "failed" if failed else "ended",
            "worker",
            _cut(text, work_store.EVENT_CHARS),
            source=f"session:{work.session_id}",
        )
    except Exception:
        runtime.logger.debug(
            "conduit_push: couldn't keep a turn's end in the ledger", exc_info=True
        )
        return ""
    # What it finished with is read against the other work before the Bot
    # Chat hears of it (_send_wake waits for the read): a worker that wrote
    # no line still reports here what it found or made.
    wrote = _notice_user_words(
        runtime, home, store, work, began, report=bool(kept and text and not failed)
    )
    return (
        " (The user wrote in its chat during this turn, so they've seen its reply there.)"
        if wrote
        else ""
    )


def _notice_user_words(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    work: work_store.Work,
    began: float | None,
    report: bool = False,
) -> bool:
    """Reads what the user wrote in the workstream's chat during its turn
    into the ledger, and tells the watch when there's something: what they
    wrote while it ran may change other work, whichever read took it in;
    with ``report``, also for the turn's report just kept. Whether they
    wrote there during the turn."""
    try:
        if work_coord.mode(store) == "off":
            return False
        fresh = work_coord.read_user_words(home, store, work)
        wrote = bool(
            began is not None
            and store.events(work.ref, since=began - 1.0, kinds=("user",), limit=1)
        )
        if (fresh or wrote or report) and runtime._watched(work):
            work_watch.noticed(home, work.ref)
        return wrote
    except Exception:
        runtime.logger.debug(
            "conduit_push: couldn't read the user's words at a turn's end", exc_info=True
        )
        return False


def _stopped_report(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    work: work_store.Work,
    text: str,
    *,
    failed: bool,
    interrupted: bool,
) -> None:
    """A stopped workstream's turn ended with a reply: it's kept, and one
    that finished as the stop came (not interrupted by it) still reaches the
    coordinator."""
    if not text or failed:
        # Nothing from this turn: an older turn's report would read as its.
        store.update(work.ref, last_result="", only_if=("stopped",))
        return
    stored = store.update(work.ref, last_result=text, only_if=("stopped",))
    if (
        stored is not None
        and not interrupted
        and not work.closed_at
        and (work.coordinator or runtime._in_room(work))
    ):
        link = (
            _link(work.ref, work.session_id, (work.executor or {}).get("bot"))
            if work.session_id
            else ""
        )
        shown, shown_turn = _shown_line(store, work)
        runtime._report(
            home,
            work,
            f"- {work.ref} “{work.title}” was stopped as it finished. In short: "
            f"{_cut(text, runtime.WAKE_REPORT_CHARS)}" + (f" {link}" if link else "") + shown,
            kind="call" if runtime._call_of(work) else "work",
            bot_chat_extra=_options_line(work, text, store),
        )
        if shown:
            _shown_named(store, work.ref, shown_turn)


def _call_job(runtime: ModuleType, session_id: Any) -> bool:
    """The session is a call's job (M5a): recorded like a workstream, but
    its turns keep their own push and Lock Screen progress."""
    try:
        _, work = runtime._workstream(session_id)
    except Exception:
        return False
    return work is not None and bool(_from_call(work))


def turn_started(runtime: ModuleType, session_id: Any) -> bool:
    return _turn_started(runtime, session_id) and not _call_job(runtime, session_id)


def turn_ended(runtime: ModuleType, session_id: Any, response: Any) -> bool:
    return _turn_ended(runtime, session_id, response) and not _call_job(runtime, session_id)


def turn_finished(runtime: ModuleType, session_id: Any, *, failed: bool, interrupted: bool) -> bool:
    return _turn_finished(
        runtime, session_id, failed=failed, interrupted=interrupted
    ) and not _call_job(runtime, session_id)
