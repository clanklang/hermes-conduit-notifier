"""Per-workstream approval settings and session bypass bookkeeping."""

import logging
import time
from pathlib import Path

from . import work_broker, work_store
from .related_work import _from_call

logger = logging.getLogger("hermes.plugins.conduit_push")

# How long a settings change spends reopening workstreams to turn
# approvals back on in them (end_bypasses); live ones are always reached.
END_BYPASS_BUDGET_S = 20.0
# A workstream whose session this turned approvals off in (_yolo).
_YOLO_SET = "yolo_set:"


def approval_mode(home: Path) -> str:
    """The bot's approval mode in Hermes (``approvals.mode``): manual,
    smart or off, read as Hermes reads it; manual when unreadable."""
    from ... import room_setup, session_titles  # ty: ignore[import-not-found]

    try:
        data = session_titles._yaml_load(
            (Path(home) / "config.yaml").read_text(encoding="utf-8-sig")
        )
    except Exception:
        return "manual"
    section = data.get("approvals") if isinstance(data, dict) else None
    return room_setup._approval_mode(
        section.get("mode", "manual") if isinstance(section, dict) else "manual"
    )


def workstream_approvals(home: Path) -> str:
    """The user's setting for this bot's workstreams (Edit Bot > Work):
    "chats" (as Hermes asks in the bot's chats), "ask" or "off"."""
    try:
        return work_store.Store(home).workstream_approvals()
    except Exception:
        logger.warning(
            "conduit_push: couldn't read the workstreams' approvals setting", exc_info=True
        )
        return work_store.DEFAULT_WORKSTREAM_APPROVALS


def workstream_rule(home: Path) -> str:
    """Which APPROVAL_RULES a new workstream's brief carries: the bot's
    Hermes mode for "chats"; for "ask", the user's own words, with Hermes'
    prompts too unless the bot's approvals are off in Hermes ("ask": the
    rule alone); "off" for "off"."""
    setting = workstream_approvals(home)
    if setting == "off":
        return "off"
    hermes = approval_mode(home)
    if setting == "ask":
        return "ask" if hermes == "off" else "manual"
    return hermes


def _yolo(home: Path, store: work_store.Store, ref: str) -> bool | None:
    """The approval bypass a workstream's session gets before its next
    turn: on when the user turned approvals off for workstreams of a bot
    whose chats still ask; off again once they turn it back, only for a
    session this set it on (a /yolo the user typed there stays theirs);
    None leaves it as it is. Its mark is cleared only once Hermes took the
    "off" (``_yolo_sent``), so a refused one is tried again next turn."""
    key = _YOLO_SET + ref
    work = store.get(ref)
    if work is not None and _from_call(work):
        return None  # a call's job asks as the call's chats do; the workstreams' setting isn't its
    if workstream_approvals(home) == "off" and approval_mode(home) != "off":
        store.set_meta(key, "1")
        return True
    return False if store.get_meta(key) else None


def _yolo_sent(store: work_store.Store, ref: str, yolo: bool | None) -> None:
    """After a start or send that set ``yolo``: an "off" Hermes took ends
    the mark that says this turned it on. Never raises: the send already
    happened, and a mark left behind only costs one more "off" next turn."""
    if yolo is not False:
        return
    try:
        store.set_meta(_YOLO_SET + ref, "")
    except Exception:
        logger.warning("conduit_push: couldn't clear a workstream's approvals mark", exc_info=True)


def end_bypasses(home: Path) -> int:
    """Once approvals in workstreams are back on: turns the bypass off now
    in every session this turned it on in (``_yolo``), so a turn the user
    starts there directly, not only the next one through Conduit, asks
    again. A live session is always reached; one that isn't is reopened
    for it only while the workstream is open, and only while
    END_BYPASS_BUDGET_S hasn't run out (checked before each reopen, so one
    that starts just before can run to its own timeout), so the user's save
    never waits on a pile of reopens. Best effort: a mark left (Hermes didn't take it, or it waits)
    is turned back first by that workstream's next send. Returns how many
    are left."""
    home = Path(home)
    store = work_store.Store(home)
    if workstream_approvals(home) == "off":
        return 0
    refs = [key[len(_YOLO_SET) :] for key in store.meta_keys(_YOLO_SET)]
    left = 0
    broker = None
    until = time.monotonic() + END_BYPASS_BUDGET_S
    for ref in refs:
        found = store.get(ref)
        if found is None or not found.session_id:
            _yolo_sent(store, ref, False)  # no session left to carry it
            continue
        try:
            broker = broker or work_broker.Broker(home)
            if broker.live(found.session_id) is None and (
                found.closed_at or time.monotonic() > until
            ):
                left += 1  # resolved, or out of time: its next send turns it back first
                continue
            broker.end_bypass(found.session_id)
        except Exception:
            logger.warning(
                "conduit_push: couldn't turn approvals back on in a workstream", exc_info=True
            )
            left += 1
            continue
        _yolo_sent(store, ref, False)
    return left
