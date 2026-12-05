"""Queue and deliver work wakes."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType

from . import work_broker, work_coord, work_store, work_watch
from .tool_defaults import WORK_TAIL
from .tool_schemas import LINK_RULE
from .work_text import _cut


def _queue_wake(
    runtime: ModuleType,
    home: Path,
    coordinator: str,
    line: str,
    kind: str = "work",
    item: str = "",
    ref: str = "",
) -> None:
    """A line for a Bot Chat's next work update, batched; ``kind`` "ask"
    for an ask from another bot (its turn says how to answer), "answer" for
    the user's yes tapped on a question's card (its turn is theirs), "call" for
    a workstream a call kept with the Bot Chat started: held while that
    call is on (its result is the call's to speak first), then batched.
    Each line is in the outbox until its update is sent, so one a restart
    caught in the batch goes out again (``_replay``); ``item`` is that row
    when it does. "tell" is another bot's note, which needs no answer.
    ``ref`` is kept on the row: an ask's ref, or the profile of the bot that
    sent a note, so a wake Hermes refuses can tell that bot (issue 2395)."""
    key = (str(home), coordinator)
    if kind == "call" and runtime._call_on(home, coordinator):
        if not item:
            try:
                item = work_store.Store(home).outbox_add("", "line_call", coordinator, line)
            except Exception:
                runtime.logger.debug(
                    "conduit_push: couldn't keep a work update line", exc_info=True
                )
                item = ""
        with runtime._wake_lock:
            runtime._call_held.setdefault(key, []).append((line, item))
            start = key not in runtime._call_checks
            if start:
                runtime._call_checks[key] = None
        if start:
            _check_call_hold(runtime, home, coordinator, first=True)
        return
    kind = "work" if kind == "call" else kind
    # Twice: an ask's row is how a refused wake finds it, so one passing
    # failure shouldn't leave the asking bot waiting.
    for _attempt in range(2):
        if item:
            break
        try:
            item = work_store.Store(home).outbox_add(
                ref,
                {"ask": "line_ask", "answer": "line_answer", "tell": "line_tell"}.get(kind, "line"),
                coordinator,
                line,
            )
        except Exception:
            runtime.logger.debug("conduit_push: couldn't keep a work update line", exc_info=True)
            item = ""
    with runtime._wake_lock:
        if item:
            runtime._wake_items.setdefault(key, []).append(item)
        if kind == "ask":
            runtime._wake_asks.setdefault(key, set()).add(line)
        if kind == "answer":
            runtime._wake_answers.setdefault(key, set()).add(line)
        if kind == "tell":
            runtime._wake_tells.setdefault(key, set()).add(line)
        lines, timer = runtime._wakes.get(key, ([], None))
        lines.append(line)
        if timer is None:
            timer = runtime.threading.Timer(
                runtime.WAKE_BATCH_S, runtime._send_wake, args=(home, coordinator)
            )
            timer.daemon = True
            runtime._wakes[key] = (lines, timer)
            timer.start()
        else:
            runtime._wakes[key] = (lines, timer)


def _check_call_hold(
    runtime: ModuleType, home: Path, coordinator: str, first: bool = False
) -> None:
    """Releases a call's held lines once the call is over (or its hold ran
    out); asks again in CALL_HOLD_RETRY_S while it's on."""
    key = (str(home), coordinator)
    if not first and not runtime._call_on(home, coordinator):
        _release_call_lines(runtime, home, coordinator)
        return
    timer = runtime.threading.Timer(
        runtime.CALL_HOLD_RETRY_S, runtime._check_call_hold, args=(home, coordinator)
    )
    timer.daemon = True
    with runtime._wake_lock:
        if key not in runtime._call_checks:
            return  # released meanwhile
        runtime._call_checks[key] = timer
    timer.start()


def _release_call_lines(runtime: ModuleType, home: Path, coordinator: str) -> None:
    key = (str(home), coordinator)
    with runtime._wake_lock:
        held = runtime._call_held.pop(key, [])
        timer = runtime._call_checks.pop(key, None)
    if timer is not None:
        timer.cancel()
    for line, item in held:
        runtime._queue_wake(home, coordinator, line, item=item)


def _send_wake(runtime: ModuleType, home: Path, coordinator: str) -> None:
    key = (str(home), coordinator)
    with runtime._wake_lock:
        lines, _ = runtime._wakes.pop(key, ([], None))
        held_since = runtime._wake_held.pop(key, None)
        # Taken with its lines: an ask queued after this keeps its own mark.
        marked = runtime._wake_asks.get(key, set())
        asks = {line for line in lines if line in marked}
        marked -= asks
        if not marked:
            runtime._wake_asks.pop(key, None)
        tapped = runtime._wake_answers.get(key, set())
        answers = {line for line in lines if line in tapped}
        tapped -= answers
        if not tapped:
            runtime._wake_answers.pop(key, None)
        noted = runtime._wake_tells.get(key, set())
        tells = {line for line in lines if line in noted}
        noted -= tells
        if not noted:
            runtime._wake_tells.pop(key, None)
        items = runtime._wake_items.pop(key, [])
    if not lines:
        return
    now = time.monotonic()
    holding = now - (held_since or now) < runtime.WAKE_BUSY_MAX_S
    if holding and runtime._coordinator_busy(home, coordinator):
        _hold_wake(
            runtime,
            home,
            coordinator,
            lines,
            asks,
            answers,
            tells,
            items,
            held_since or now,
            runtime.WAKE_BUSY_RETRY_S,
        )
        return
    if (
        now - (held_since or now) < runtime.WAKE_WATCH_MAX_S
        and not answers
        and work_watch.reading(home)
    ):
        # The watch is reading what came in (a turn's end, say): its flag goes
        # in this update, so the Bot Chat sees the link before it answers the
        # user rather than in a turn after (Tribbie, 2026-12-01). The user's
        # tapped answer never waits.
        _hold_wake(
            runtime,
            home,
            coordinator,
            lines,
            asks,
            answers,
            tells,
            items,
            held_since or now,
            runtime.WAKE_BUSY_RETRY_S,
        )
        return
    # A turn that starts between the check and the send still gets this
    # queued into it (the window is small); the hold narrows the duplicate
    # Hermes makes of it rather than closing it.
    store = work_store.Store(home)
    # A Bot Chat that keeps its work in step looks at its other work first,
    # and stays silent when the user has nothing to hear (work_coord).
    tail = WORK_TAIL if work_coord.mode(store) == "off" else work_coord.WAKE_TAIL + LINK_RULE
    rest = [line for line in lines if line not in answers]
    text = (
        ""
        if not rest
        else (
            runtime._wake_text(rest, asks, tail, tells)
            if asks or tells
            else runtime.WAKE_HEAD.format(lines="\n".join(rest)) + tail
        )
    )
    # Each line's wait token goes with this update, whatever it carries
    # (notifier issue 917); a hold gives them back for the retry.
    tokens = runtime._take_wait_tokens(lines)
    # Before the send: a submit that timed out may still queue the turn, and
    # its answer should be quiet then too. One Hermes is known not to have
    # taken gives the count back.
    quiet = None if asks or tells or answers else runtime._note_wait_wake(coordinator, tokens, text)
    if answers:
        # The user's tapped yes leads, then whatever else came in with it.
        said = work_coord.ANSWER_HEAD.format(
            lines="\n".join(line for line in lines if line in answers)
        )
        text = said + work_coord.ANSWER_TAIL + ("\n\n" + text if text else " " + LINK_RULE)
    item = ""
    sent = False
    outcome = ""
    told = False
    marked_before: list[str] | None = None
    try:
        item = store.outbox_add("", "wake", coordinator, text)
        if asks or answers:
            # Theirs to have acted on: not a turn the Bot Chat started itself.
            marked_before = work_coord.ask_wake_sent(store, item)
        status = work_broker.Broker(home).wake(coordinator, text)
        sent = True
        outcome = "queued" if status in ("queued", "streaming", "started") else status or "accepted"
        store.outbox_done(item, outcome)
        for line_item in items:
            # As the wake went: a line it never delivered isn't marked delivered.
            store.outbox_done(
                line_item, outcome if outcome in ("queued", "accepted") else "refused"
            )
        if outcome not in ("queued", "accepted"):
            runtime._forget_wait_wake(quiet)
            quiet = None
            _asks_unreached(runtime, home, store, items, f"Hermes answered {outcome}")
            told = True
    except Exception as error:
        broker_error = error if isinstance(error, work_broker.BrokerError) else None
        if not sent and holding and broker_error is not None and broker_error.owner_busy:
            # The process that holds the Bot Chat is mid-turn and sent
            # nothing (issue 2522): held for its turn's end, as a busy Bot
            # Chat here is. Its lines stay undelivered until then, and the
            # update's row goes: the next try writes its own.
            try:
                if item:
                    if marked_before is not None:
                        work_coord.ask_wake_unsent(store, item, marked_before)
                    store.outbox_drop(item)
            except Exception:
                runtime.logger.debug("conduit_push: couldn't drop an update row", exc_info=True)
            runtime._forget_wait_wake(quiet)
            runtime._return_wait_tokens(lines, tokens)
            _hold_wake(
                runtime,
                home,
                coordinator,
                lines,
                asks,
                answers,
                tells,
                items,
                held_since or now,
                runtime.WAKE_OWNER_BUSY_RETRY_S,
            )
            return
        # Not sent: none of it comes back as news after a restart. A write
        # that failed after Hermes took it tries once more to mark the rows
        # delivered, so a restart doesn't hand the same ask or yes over twice.
        for row in ([item] if item else []) + items:
            try:
                store.outbox_done(
                    row, "accepted" if sent and outcome in ("queued", "accepted") else "refused"
                )
            except Exception:
                runtime.logger.debug("conduit_push: couldn't mark an update row", exc_info=True)
        runtime.logger.warning(
            "conduit_push: couldn't wake the Bot Chat with a work update: %s", error
        )
        # Only when Hermes is known not to have taken it: a submit that timed
        # out may still queue the turn, and a write after the send changes nothing.
        if not sent and not (broker_error is not None and broker_error.uncertain):
            runtime._forget_wait_wake(quiet)
            _asks_unreached(runtime, home, store, items, str(error) or type(error).__name__)
        elif sent and not told and outcome and outcome not in ("queued", "accepted"):
            # Refused, and a write on the way failed: the asks still fail.
            runtime._forget_wait_wake(quiet)
            _asks_unreached(runtime, home, store, items, f"Hermes answered {outcome}")


def _hold_wake(
    runtime: ModuleType,
    home: Path,
    coordinator: str,
    lines: list[str],
    asks: set[str],
    answers: set[str],
    tells: set[str],
    items: list[str],
    held_since: float,
    delay: float,
) -> None:
    """Puts a wake's lines back to go in ``delay`` seconds, with whatever
    was queued meanwhile, keeping when they were first held."""
    key = (str(home), coordinator)
    with runtime._wake_lock:
        # Lines queued meanwhile join these; their own timer (if any) finds them gone.
        more, timer = runtime._wakes.pop(key, ([], None))
        if timer is not None:
            timer.cancel()
        retry = runtime.threading.Timer(delay, runtime._send_wake, args=(home, coordinator))
        retry.daemon = True
        runtime._wakes[key] = (lines + more, retry)
        if asks:
            runtime._wake_asks.setdefault(key, set()).update(asks)
        if answers:
            runtime._wake_answers.setdefault(key, set()).update(answers)
        if tells:
            runtime._wake_tells.setdefault(key, set()).update(tells)
        if items:
            runtime._wake_items[key] = items + runtime._wake_items.get(key, [])
        runtime._wake_held[key] = held_since
        retry.start()


def _asks_unreached(
    runtime: ModuleType, home: Path, store: work_store.Store, items: list[str], reason: str
) -> None:
    """Asks from other bots whose wake Hermes refused (a Bot Chat too long
    to reopen, say): no turn will answer them and nothing sends them again,
    so each fails on both sides and the bot that asked hears why, rather
    than waiting on it until someone notices (issue 2395)."""
    try:
        refs = store.outbox_refs_of(items, "line_ask")
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read a refused update's asks", exc_info=True)
        return
    name = runtime._bot_name(home)
    why = f"{name}'s Bot Chat couldn't be woken ({_cut(' '.join(reason.split()), 200)})"
    for ref in refs:
        try:
            ask = store.get(ref)
            if ask is None or ask.kind != "ask_in" or ask.closed_at:
                continue
            if store.update(ask.ref, only_if=("running",), status="failed", error=why) is None:
                continue  # answered or closed meanwhile
            asker_home = runtime._home_of(home, (ask.reply_to or {}).get("bot"))
            if asker_home is None:
                continue
            asker_store = work_store.Store(asker_home)
            theirs = asker_store.by_ask(ask.ask_id, "ask_out")
            if theirs is None or (theirs.executor or {}).get("bot") != work_broker.profile_of(home):
                continue
            stored = asker_store.update(
                theirs.ref, only_if=("waiting",), status="failed", error=why
            )
            chat = runtime._bot_chat_of(asker_home) or theirs.coordinator
            if stored is not None and not theirs.closed_at and chat:
                runtime._queue_wake(
                    asker_home,
                    chat,
                    f"- {theirs.ref}: your ask “{theirs.title}” never reached {name}: "
                    f"{why}. Nothing will answer it; ask again later, or do it another "
                    "way.",
                )
        except Exception:
            runtime.logger.warning(
                "conduit_push: couldn't fail an ask whose wake was refused", exc_info=True
            )
    try:
        notes = store.outbox_texts_of(items, "line_tell")
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read a refused update's notes", exc_info=True)
        return
    for sender, line in notes:
        # A note opens no ask, so only the bot that sent it is told.
        try:
            teller_home = runtime._home_of(home, sender)
            if teller_home is None:
                continue
            chat = runtime._bot_chat_of(teller_home)
            if not chat:
                # A note opens no work row, so no coordinator to fall back on.
                runtime.logger.warning(
                    "conduit_push: couldn't find %s's Bot Chat to say a note never arrived", sender
                )
                continue
            said = line.split("«", 1)[-1].rsplit("»", 1)[0] if "«" in line else line
            # Headed as news from another bot, not the sender's own workstreams;
            # no sender named, so a refused wake of it tells nobody back.
            runtime._queue_wake(
                teller_home,
                chat,
                f"- Your note to {name} («{_cut(said, 120)}») never reached it: "
                f"{why}. Send it again later if it still matters.",
                kind=runtime.TELL_KIND,
            )
        except Exception:
            runtime.logger.warning(
                "conduit_push: couldn't tell a bot its note never arrived", exc_info=True
            )
