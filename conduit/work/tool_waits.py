"""Track waiting work and the pushes that already announced it."""

from __future__ import annotations

from collections import OrderedDict
from types import ModuleType
from typing import Any

from . import work_store
from .tool_schemas import LINK_RULE
from .work_links import _link
from .work_text import _cut


def needs_you(
    runtime: ModuleType, session_id: Any, description: Any = None, *, question: bool = False
) -> None:
    home, work = runtime._workstream(session_id)
    if work is None or home is None or work.status not in ("starting", "running"):
        return
    work_store.Store(home).update(work.ref, status="needs_you", only_if=("starting", "running"))
    what = (
        _cut(description, 160)
        if isinstance(description, str) and description.strip()
        else "an approval"
    )
    if work.coordinator or runtime._in_room(work):
        # Its link, so a user on Hermes Desktop, where workstreams aren't
        # listed, can open it and answer there (Eric 2026-11-03).
        link = (
            _link(work.ref, work.session_id, (work.executor or {}).get("bot"))
            if work.session_id
            else ""
        )
        who = (
            (
                runtime.ROOM_WAITS_ON_QUESTION
                if runtime._in_room(work)
                else runtime.WAITS_ON_QUESTION
            )
            if question
            else runtime.WAITS_ON_APPROVAL
        )
        line = f"- {work.ref} “{work.title}” is waiting on the user ({what}). {who}" + (
            f" {link} {LINK_RULE}" if link else ""
        )
        # The plugin's own push tells the user (notifier issue 908): once it
        # is queued (wait_pushed), a work update of nothing else sends none
        # from the Bot Chat's answer. A room's line reaches the Bot Chat only
        # with more after it, never as a waits-only update (#919 review).
        if not runtime._in_room(work):
            _note_wait_line(runtime, session_id, line)
        runtime._report(home, work, line, kind="call" if runtime._call_of(work) else "work")


def _bounded(runtime: ModuleType, entries: OrderedDict[Any, Any]) -> None:
    while len(entries) > runtime.MAX_WAIT_LINES:
        entries.popitem(last=False)


def _note_wait_line(runtime: ModuleType, session_id: Any, line: str) -> None:
    if not isinstance(session_id, str) or not session_id:
        return
    with runtime._wait_lock:
        token = next(runtime._wait_next)
        runtime._wait_unpushed.pop(session_id, None)
        runtime._wait_unpushed[session_id] = token
        _bounded(runtime, runtime._wait_unpushed)
        runtime._wait_tokens[line] = [*runtime._wait_tokens.pop(line, []), token]
        _bounded(runtime, runtime._wait_tokens)


def wait_pushed(runtime: ModuleType, session_id: Any) -> None:
    """The wait needs_you noted for ``session_id`` has its push queued: only
    then may the Bot Chat's answer to it go without one. A push that was
    dropped (a full queue, a lost pairing) leaves the Bot Chat's answer as
    the user's notice, as before."""
    if not isinstance(session_id, str) or not session_id:
        return
    with runtime._wait_lock:
        token = runtime._wait_unpushed.pop(session_id, None)
        if token is None:
            return
        runtime._wait_pushed[token] = None
        _bounded(runtime, runtime._wait_pushed)


def _take_wait_tokens(runtime: ModuleType, lines: list[str]) -> list[int | None]:
    """The token each line of an update carries: the oldest wait queued with
    that line's words, or None for a line that isn't a wait. Every update
    takes them, one with an ask, a tell or a tapped answer too, so none is
    left for a later update to borrow."""
    with runtime._wait_lock:
        taken: list[int | None] = []
        for line in lines:
            tokens = runtime._wait_tokens.get(line)
            taken.append(tokens.pop(0) if tokens else None)
            if tokens is not None and not tokens:
                del runtime._wait_tokens[line]
        return taken


def _return_wait_tokens(runtime: ModuleType, lines: list[str], tokens: list[int | None]) -> None:
    """An update held for a retry gives its lines' tokens back, ahead of any
    queued since, for the retry to take with them."""
    with runtime._wait_lock:
        for line, token in reversed(list(zip(lines, tokens, strict=False))):
            if token is not None:
                runtime._wait_tokens[line] = [token, *runtime._wait_tokens.pop(line, [])]
        _bounded(runtime, runtime._wait_tokens)


def _note_wait_wake(
    runtime: ModuleType, coordinator: str, tokens: list[int | None], text: str
) -> tuple[str, str] | None:
    """A work update about to go to ``coordinator``: one whose every line is
    a wait whose own push was queued is kept by its text, for its turn to
    find. Returns its key, to forget again if it never goes."""
    if not tokens or not text.strip():
        return None
    key = (coordinator, text.strip())
    with runtime._wait_lock:
        if not all(token is not None and token in runtime._wait_pushed for token in tokens):
            # A count an earlier send of these words left (one that timed
            # out may never become a turn) mustn't quiet this one's answer
            # (#919 review): an extra banner over a missing one.
            runtime._wait_wakes.pop(key, None)
            return None
        runtime._wait_wakes[key] = runtime._wait_wakes.pop(key, 0) + 1
        _bounded(runtime, runtime._wait_wakes)
        return key


def _forget_wait_wake(runtime: ModuleType, key: tuple[str, str] | None) -> None:
    """An update counted by ``_note_wait_wake`` that Hermes is known not to
    have taken, or that waits for a retry, gives its count back."""
    if key is None:
        return
    with runtime._wait_lock:
        left = runtime._wait_wakes.pop(key, 0)
        if left > 1:
            runtime._wait_wakes[key] = left - 1


def note_wait_wake(runtime: ModuleType, session_id: Any, turn_id: Any, user_message: Any) -> None:
    """A Bot Chat turn starts (pre_llm_call): one whose message is a work
    update of waits only is noted by its turn id. A turn whose message isn't
    that text word for word (Hermes joined it with another) pushes as before."""
    if not isinstance(turn_id, str) or not turn_id or not isinstance(user_message, str):
        return
    key = (str(session_id or ""), user_message.strip())
    with runtime._wait_lock:
        left = runtime._wait_wakes.pop(key, 0)
        if not left:
            return
        if left > 1:
            runtime._wait_wakes[key] = left - 1
        runtime._wait_turns.pop(turn_id, None)
        runtime._wait_turns[turn_id] = None
        while len(runtime._wait_turns) > runtime.MAX_WAIT_LINES:
            runtime._wait_turns.popitem(last=False)


def waits_only_turn(runtime: ModuleType, turn_id: Any, *, end: bool = False) -> bool:
    """Whether this turn answers a work update of waits only (note_wait_wake),
    which sends no push; its end forgets it."""
    if not isinstance(turn_id, str) or not turn_id:
        return False
    with runtime._wait_lock:
        if end:
            return (
                runtime._wait_turns.pop(turn_id, runtime._MISSING_TURN) is not runtime._MISSING_TURN
            )
        return turn_id in runtime._wait_turns


def note_update_turn(runtime: ModuleType, session_id: Any, turn_id: Any, user_message: Any) -> None:
    """A Bot Chat turn starts (pre_llm_call): one whose message is a work
    update keeps the refs its lines name, in order, for its push to say
    which work it's about."""
    if not isinstance(turn_id, str) or not turn_id or not isinstance(user_message, str):
        return
    if not user_message.startswith("Work update from "):
        return
    refs = list(dict.fromkeys(runtime._UPDATE_REF.findall(user_message)))
    if not refs:
        return
    with runtime._update_lock:
        runtime._update_turns.pop(turn_id, None)
        runtime._update_turns[turn_id] = (str(session_id or ""), refs)
        while len(runtime._update_turns) > runtime.MAX_WAIT_LINES:
            runtime._update_turns.popitem(last=False)


def update_place(runtime: ModuleType, session_id: Any, turn_id: Any) -> str:
    """Which work a Bot Chat's answer to a work update is about, for its push:
    one workstream by its ref and title ("W3 · Fix the export"), several by
    their refs ("W3, W5"); "" for any other turn, or work this bot's registry
    no longer has."""
    if not isinstance(turn_id, str) or not turn_id:
        return ""
    with runtime._update_lock:
        noted = runtime._update_turns.get(turn_id)
    if noted is None or noted[0] != str(session_id or ""):
        return ""
    try:
        home = runtime._home()
        store = runtime._store(home) if home is not None else None
        works = (
            [work for work in (store.get(ref) for ref in noted[1]) if work is not None]
            if store
            else []
        )
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read the work an update names", exc_info=True)
        return ""
    if len(works) == 1:
        work = works[0]
        return f"{work.ref} · {work.title}" if work.title else work.ref
    return ", ".join(work.ref for work in works)


def forget_update_turn(runtime: ModuleType, turn_id: Any) -> None:
    """The turn ended: its update's refs go."""
    if isinstance(turn_id, str) and turn_id:
        with runtime._update_lock:
            runtime._update_turns.pop(turn_id, None)


def wait_title(runtime: ModuleType, session_id: Any) -> str:
    """A coordinated workstream's name on its approval or question push:
    its ref and title ("W3 · Fix the export"), so the push reads as the Bot
    Chat's work (the subtitle names the bot); "" for any other chat."""
    try:
        _, work = runtime._workstream(session_id)
        if work is None or not work.coordinator or runtime._in_room(work):
            return ""
        return f"{work.ref} · {work.title}" if work.title else work.ref
    except Exception:
        return ""


def answered(runtime: ModuleType, session_id: Any) -> None:
    """The user answered a workstream's approval or question: it's working
    again (unless its turn has ended meanwhile)."""
    home, work = runtime._workstream(session_id)
    if work is None or home is None or work.status != "needs_you":
        return
    work_store.Store(home).update(work.ref, status="running", only_if=("needs_you",))
