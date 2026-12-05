"""Owner rules for turns in rooms with other people's agents (designs/cross-owner-agents).

A Linked Room seats agents of different owners, each running on its owner's
own Hermes. Whatever limits an agent there runs on that host, through the
plugin's hooks: the tools its owner allows in the room, no memory or skill
writes, no search of the owner's past chats unless chosen, a line telling the
agent who's asking, and credential-shaped text kept out of its replies.

The rules apply only to a room with a member from another installation.
Rooms with only this host's own agents (the ones people had before Linked
Rooms) keep working as they did.

A room turn is told apart by its session. A member whose room lives on
another installation runs in ``room_<digest>`` (gateway/session_api); a local
member's session has an ordinary id, source ``bot_room`` and the title
``Group: <room id>``, and the room's roster, in the room store, says whether
anyone in it is from another installation. A compaction's continuation and a
delegated child carry their session's room on; Hermes moves a compacted
session's title to its continuation.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

from .room_choices import NEVER as NEVER
from .room_choices import RoomChoices as RoomChoices
from .rules_framing import FRAMING_HEAD as FRAMING_HEAD
from .rules_framing import FREE_BUSY_LINES as FREE_BUSY_LINES
from .rules_framing import OWN_FRAMING as OWN_FRAMING
from .rules_framing import POSTS_GUEST as POSTS_GUEST
from .rules_framing import ROOM_PICTURES_LINE as ROOM_PICTURES_LINE
from .rules_framing import TALK_ASK_LINE as TALK_ASK_LINE
from .rules_framing import TALK_SEARCH_ASK_LINE as TALK_SEARCH_ASK_LINE
from .rules_framing import TOOL_LINES as TOOL_LINES
from .rules_framing import TURN_PICTURES_LINE as TURN_PICTURES_LINE
from .rules_framing import UNREAD_POSTERS_LINE as UNREAD_POSTERS_LINE
from .rules_framing import WORK_LINE as WORK_LINE
from .rules_framing import framing as framing
from .rules_framing import turn_pictures_line as turn_pictures_line
from .rules_ownership import _HANDLE as _HANDLE
from .rules_ownership import _just_me_in as _just_me_in
from .rules_ownership import _just_me_links, _others, _own_guest_room, _own_inputs, _peer_ids
from .rules_ownership import own_guest_room as own_guest_room
from .rules_prompt import LEAD_ROUTING_MARK as LEAD_ROUTING_MARK
from .rules_prompt import claimed as claimed
from .rules_prompt import forged as forged
from .rules_prompt import forged_keys as forged_keys
from .rules_prompt import is_lead_routing_prompt as is_lead_routing_prompt
from .rules_prompt import is_room_prompt as is_room_prompt
from .rules_prompt import scrub as scrub
from .rules_search import SEARCH_FAILED as SEARCH_FAILED
from .rules_search import filter_search as _filter_search
from .rules_search import mentions_rooms as mentions_rooms
from .rules_store import LEGACY_ROOMS_DB as LEGACY_ROOMS_DB
from .rules_store import READ_TIMEOUT as READ_TIMEOUT
from .rules_store import ROOM_SESSION_ID as ROOM_SESSION_ID
from .rules_store import ROOM_SOURCE as ROOM_SOURCE
from .rules_store import ROOM_TITLE as ROOM_TITLE
from .rules_store import STATE_DB as STATE_DB
from .rules_store import RoomStoreError as RoomStoreError
from .rules_store import RoomTurn as RoomTurn
from .rules_store import SessionStoreError as SessionStoreError
from .rules_store import _hermes_home, _lineage, _read, _room_id, _room_members
from .rules_store import room_name as room_name
from .rules_store import room_stores as room_stores
from .rules_tools import ASK_BLOCK as ASK_BLOCK
from .rules_tools import ASK_TOOL as ASK_TOOL
from .rules_tools import BRIDGE_CALL as BRIDGE_CALL
from .rules_tools import FREE_BUSY_TOOL as FREE_BUSY_TOOL
from .rules_tools import LEARNING_BLOCK as LEARNING_BLOCK
from .rules_tools import LOOK_TOOLS as LOOK_TOOLS
from .rules_tools import NEVER_BLOCK as NEVER_BLOCK
from .rules_tools import SEARCH_TOOL as SEARCH_TOOL
from .rules_tools import SESSION_UNREAD_BLOCK as SESSION_UNREAD_BLOCK
from .rules_tools import TALK_ONLY_BLOCK as TALK_ONLY_BLOCK
from .rules_tools import TALK_SEARCH_BLOCK as TALK_SEARCH_BLOCK
from .rules_tools import TOOL_BLOCK as TOOL_BLOCK
from .rules_tools import UNKNOWN_ROOM_BLOCK as UNKNOWN_ROOM_BLOCK
from .rules_tools import UNREADABLE_CHOICES_BLOCK as UNREADABLE_CHOICES_BLOCK
from .rules_tools import WORK_BLOCK as WORK_BLOCK
from .rules_tools import WORK_TOOL as WORK_TOOL
from .rules_tools import allowed_tools as allowed_tools
from .rules_tools import choices_for as choices_for
from .rules_tools import looks_at_room_file as looks_at_room_file
from .rules_tools import tool_block as tool_block

logger = logging.getLogger(__name__)

MAX_REMEMBERED = 4096

_lock = threading.Lock()

_remembered: OrderedDict[tuple[str, str], RoomTurn | None] = OrderedDict()

# What ``_lifted`` found for a room with other people's agents, by home, room
# and side: (until, links.json's and rooms.json's size and time, lifted, the
# roster's handles when the home read them). Kept while both files are
# unchanged, so marking or unmarking a Link, or a Just me change, holds from
# the next call, and for at most OWN_VERDICT_TTL_S, so someone joining the
# room's store counts within it (notifier issue 821: every tool call in a
# group room read them all again).
OWN_VERDICT_TTL_S = 2.0

MAX_OWN_VERDICTS = 1024

_own_verdicts: OrderedDict[
    tuple[str, str, str], tuple[float, tuple, bool, tuple[str, ...] | None]
] = OrderedDict()

_MISSING = object()

_warned: dict[str, int] = {}

# A room ``_find`` reads again each time (one without other people's agents,
# one the room settings leave out, one no store has), kept by home and session
# while links.json and rooms.json are unchanged, the room settings say the
# same, and for OWN_VERDICT_TTL_S at most, as ``_own_verdicts`` is: someone
# joining counts within seconds, rather than every tool, model call and reply
# of the turn reading the session store, the room stores and rooms.json
# again (notifier issue 961). A read that fails is never kept.
_BRIEF = "brief"

_brief: OrderedDict[tuple[str, str], tuple[float, tuple, RoomTurn | None, bool]] = OrderedDict()


def room_turn(session_id: Any, home: Any = None) -> RoomTurn | None:
    """The room this session's turns are in, or None for any other session.
    A session store that can't be read raises SessionStoreError (logged), and
    a room store that can't be read, or a room session not titled with its
    room yet, RoomStoreError. A room with other people's agents is remembered
    per session; a room without them is read again once links.json or
    rooms.json changes, or after OWN_VERDICT_TTL_S (an agent from elsewhere
    may join it), as is one no store has (logged). A room Conduit
    didn't make on a host that keeps the plugin to Conduit's rooms
    (room_settings.conduit_rooms_only) runs as Hermes alone would: None."""
    home_path = Path(home) if home is not None else _hermes_home()
    return _lifted(_in_scope(_lookup(str(session_id or ""), home_path), home_path), home_path)


def in_a_room(session_id: Any, home: Any = None) -> bool:
    """Whether this session's turns are in a group room, whoever hosts it,
    including a room the room settings keep the plugin's rules out of
    (room_settings.conduit_rooms_only), which room_turn leaves out. Raises
    as room_turn does."""
    home_path = Path(home) if home is not None else _hermes_home()
    return _lookup(str(session_id or ""), home_path) is not None


def _lookup(value: str, home_path: Path | None, *, fresh: bool = False) -> RoomTurn | None:
    """room_turn before the room settings: a room they leave out comes back
    unread (with_others False), never remembered. ``fresh`` reads a room the
    brief cache holds again, for a caller where a stale "no one else" would
    leak (past-chat search)."""
    if not value:
        return None
    key = (str(home_path), value)
    with _lock:
        known = _remembered.get(key, _MISSING)
        if known is not _MISSING:
            _remembered.move_to_end(key)
            return cast(RoomTurn | None, known)
        brief = _brief.get(key)
    inputs = _own_inputs(home_path) if home_path is not None else ()
    now = time.monotonic()
    if (
        not fresh
        and brief is not None
        and brief[0] > now
        and brief[1] == inputs
        and brief[3] == _brief_scope(brief[2], home_path)
    ):
        return brief[2]
    turn, settled = _find(value, home_path)
    if settled is True:
        with _lock:
            _brief.pop(key, None)
            _remembered[key] = turn
            while len(_remembered) > MAX_REMEMBERED:
                _remembered.popitem(last=False)
    elif settled == _BRIEF and home_path is not None:
        with _lock:
            _brief[key] = (now + OWN_VERDICT_TTL_S, inputs, turn, _brief_scope(turn, home_path))
            _brief.move_to_end(key)
            while len(_brief) > MAX_OWN_VERDICTS:
                _brief.popitem(last=False)
    return turn


def _brief_scope(turn: RoomTurn | None, home: Path | None) -> bool:
    """Whether the room settings reach the room a brief answer is about, so a
    change to them holds from the next call."""
    return bool(turn and turn.room_id) and _applies(turn.room_id, home)


def _in_scope(turn: RoomTurn | None, home: Path | None) -> RoomTurn | None:
    """The turn, unless the host keeps the plugin to Conduit's rooms and
    this room isn't one (read each time, so a change to the setting holds
    from the next call)."""
    if turn is None or not turn.room_id:
        return turn
    return turn if _applies(turn.room_id, home) else None


def _applies(room_id: str, home: Path | None) -> bool:
    try:
        from . import room_settings
    except ImportError:  # loaded on its own (tests): every room is in scope
        return True
    return room_settings.applies(room_id, home)


def _hidden_from_search(session_ids: tuple[str, ...], source: Any, home: Path | None) -> bool:
    """Whether a search hit belongs to a room with other people's agents; a
    room session that can't be checked is hidden too. Each hit is looked up,
    whatever source it gives (a helper the room's session delegated to is a
    subagent's)."""
    for session_id in session_ids:
        if not session_id:
            continue
        try:
            # Read afresh: an agent from elsewhere who joined a moment ago
            # withholds the room from search at once (#964's review).
            turn = _lookup(session_id, home, fresh=True)
        except RoomStoreError:
            return True
        if turn is not None:
            # A room the settings leave out is searched as Hermes alone would
            # search it, its compactions' continuations and all.
            return cast(RoomTurn, _lifted(turn, home, fresh=True)).with_others and (
                not turn.room_id or _applies(turn.room_id, home)
            )
    # No row here: hidden when it says it's a room's.
    return str(source or "").strip().lower() == ROOM_SOURCE or any(
        ROOM_SESSION_ID.fullmatch(session_id) for session_id in session_ids
    )


def filter_search(result: Any, home: Any, profile: Any = None) -> str | None:
    return _filter_search(result, home, profile, hidden=_hidden_from_search, warn=warn_often)


def forget() -> None:
    """Drops what room_turn remembers (tests, the plugin unloading)."""
    with _lock:
        _remembered.clear()
        _own_verdicts.clear()
        _brief.clear()
        _warned.clear()


def warn_often(kind: str, message: str, *args: Any, exc_info: bool = True) -> None:
    """Logs ``message`` as a warning the first time for ``kind`` and every
    100th time after, at debug otherwise: a store that stays unreadable shows
    in the log without filling it."""
    with _lock:
        count = _warned[kind] = _warned.get(kind, 0) + 1
    text = message % args if args else message
    if count % 100 == 1:
        logger.warning("%s (%d times so far)", text, count, exc_info=exc_info)
    else:
        logger.debug("%s", text, exc_info=exc_info)


def _find(session_id: str, home: Path | None) -> tuple[RoomTurn | None, bool | Literal["brief"]]:
    """``(turn, settled)``: an answer that isn't settled is read again next
    time; one that's ``_BRIEF`` is kept for a moment (``_brief``)."""
    remote = bool(ROOM_SESSION_ID.fullmatch(session_id))
    unnamed_member = RoomTurn(room_id="", side="member", with_others=True, session_id=session_id)
    if home is None:
        if not remote:
            warn_often(
                "no home",
                "conduit_push: couldn't find this Hermes home to tell whether session %s is a "
                "group room's; if it is, its turns run without the owner's room rules",
                session_id,
                exc_info=False,
            )
        return (unnamed_member if remote else None), False
    try:
        lineage, title = _read(lambda: _lineage(home / STATE_DB, session_id))
    except Exception as error:
        if remote:
            return unnamed_member, False
        _store_unread(session_id)
        raise SessionStoreError(f"couldn't read session {session_id}") from error
    if not lineage:
        # No row: a session Hermes doesn't keep, never a room's (a room's row
        # is written when it's admitted, before its first turn).
        return (unnamed_member, False) if remote else (None, True)
    if not any(source == ROOM_SOURCE or ROOM_SESSION_ID.fullmatch(hop) for hop, source in lineage):
        return None, True
    room_id = _room_id(title)
    titled = bool(title.strip())
    if any(ROOM_SESSION_ID.fullmatch(hop) for hop, _ in lineage):
        return RoomTurn(
            room_id=room_id, side="member", with_others=True, session_id=session_id
        ), titled
    if not titled:
        # Hermes titles a local member's session in a second write, before
        # its first turn: until then its room is unknown.
        raise RoomStoreError(f"session {session_id} isn't titled with its room yet")
    if not room_id:
        # A legacy Desktop group's title (its display name): only this host's agents.
        return RoomTurn(room_id="", side="home", with_others=False, session_id=session_id), True
    if not _applies(room_id, home):
        # Left out by the room settings: its store isn't read, and the answer
        # isn't remembered, so a change to the setting holds from the next call.
        return RoomTurn(
            room_id=room_id, side="home", with_others=False, session_id=session_id
        ), _BRIEF
    members = _room_members(room_id, home)
    if members is None:
        # Kept where this plugin doesn't look: as Hermes alone would run it,
        # read again next time. (A disbanded room is still found: its
        # sessions keep what other people's agents said.)
        warn_often(
            "room not found",
            "conduit_push: couldn't find room %s in any room store, so its turns run "
            "without the owner's room rules",
            room_id,
            exc_info=False,
        )
        return RoomTurn(
            room_id=room_id, side="home", with_others=False, session_id=session_id
        ), _BRIEF
    others = _others(members)
    # Someone in it with none of their agents ("Just me", room_invites.PERSON) posts in it too: the owner's
    # room rules hold for them as for another person's agent.
    just_me = _just_me_links(room_id, home)
    with_others = bool(others) or just_me is None or bool(just_me)
    # A room without other people is read again within seconds, so one who joins counts.
    return RoomTurn(
        room_id=room_id,
        side="home",
        with_others=with_others,
        session_id=session_id,
        others=others,
        peers=_peer_ids(members),
        just_me=just_me,
    ), (True if with_others else _BRIEF)


def _lifted(turn: RoomTurn | None, home: Path | None, fresh: bool = False) -> RoomTurn | None:
    """The turn as a room without other people's agents when everyone in it
    from another installation came over a Link both sides marked as the
    owner's own Hermes (room_links.own_links; the multi-instance plan's Rooms
    1, Eric 2026-11-13): its far bots get what they have at home. Read after
    what's remembered, and kept only while links.json and rooms.json are
    unchanged and for OWN_VERDICT_TTL_S at most (``_own_verdicts``), so
    unmarking a Link brings the rules back from the next call and someone
    joining within seconds. On the home, the same read names the room's
    others as they are now, not as the first read found them (notifier
    issue 788). Anything that can't be read keeps the rules. ``fresh`` reads
    the room now whatever was kept (past-chat search: notifier #969)."""
    if turn is None or not turn.with_others or not turn.room_id or home is None:
        return turn
    key = (str(home), turn.room_id, turn.side)
    inputs = _own_inputs(home)
    now = time.monotonic()
    with _lock:
        known = _own_verdicts.get(key)
        if known is not None:
            # Least recently used goes first at the cap, not first written.
            _own_verdicts.move_to_end(key)
    if not fresh and known is not None and known[0] > now and known[1] == inputs:
        lifted, others = known[2], known[3]
    else:
        lifted, others = _own_verdict(turn, home)
        with _lock:
            _own_verdicts[key] = (now + OWN_VERDICT_TTL_S, inputs, lifted, others)
            _own_verdicts.move_to_end(key)
            while len(_own_verdicts) > MAX_OWN_VERDICTS:
                _own_verdicts.popitem(last=False)
    if lifted:
        return replace(turn, with_others=False, others=(), own=True)
    if others and others != turn.others:
        return replace(turn, others=others)
    return turn


def _own_verdict(turn: RoomTurn, home: Path) -> tuple[bool, tuple[str, ...] | None]:
    """Whether the room is only the owner's own Hermes, and on the home the
    roster's handles as read now (None when they weren't read)."""
    members: Any = _UNREAD
    others: tuple[str, ...] | None = None
    try:
        if turn.side == "home":
            members = _room_members(turn.room_id, home)
            others = _others(members) if members is not None else None
        return _own_only(turn, home, members), others
    except Exception:
        logger.debug(
            "conduit_push: couldn't tell whether room %s is only the owner's own Hermes",
            turn.room_id,
            exc_info=True,
        )
        return False, others


_UNREAD = object()


def _own_only(turn: RoomTurn, home: Path, members: Any = _UNREAD) -> bool:
    from . import (  # room_invites imports far more than the rules need
        room_identity,
        room_invites,
        room_links,
    )

    root = room_identity.root_home(home)
    own = room_links.own_links(root)
    if not own:
        return False
    if turn.side == "home":
        # Read again, not taken from the remembered turn: someone else's agent or person joining later brings
        # the rules back (``_lifted`` keeps this for seconds at most).
        if members is _UNREAD:
            members = _room_members(turn.room_id, home)
        just_me = _just_me_links(turn.room_id, home)
        if members is None or just_me is None or not set(just_me) <= own:
            return False
        own_peers = {room_invites.peer_id(link_id) for link_id in own}
        return all(peer in own_peers for peer in _peer_ids(members))
    return _own_guest_room(root, turn.room_id, own)


def _store_unread(session_id: str) -> None:
    """Every call of the session's turn then gets the careful answer (no
    tools), so an operator should see why."""
    warn_often(
        "session store",
        "conduit_push: couldn't read the session store to tell whether session %s is a "
        "group room's; its tool calls are blocked until it can be read",
        session_id,
    )
