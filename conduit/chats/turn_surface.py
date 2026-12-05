"""Match Conduit message reports to the Hermes turns they describe."""

from __future__ import annotations

import hashlib
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from . import turn_browser
from .turn_browser import _CLOSED_STORE as _CLOSED_STORE
from .turn_browser import BROWSER_HINT as BROWSER_HINT
from .turn_browser import BROWSER_LOOKS as BROWSER_LOOKS
from .turn_browser import BROWSER_OUT_OF_REACH as BROWSER_OUT_OF_REACH
from .turn_browser import BROWSER_OUT_OF_REACH_LINE as BROWSER_OUT_OF_REACH_LINE
from .turn_browser import BROWSER_READY_LINE as BROWSER_READY_LINE
from .turn_browser import BROWSER_SHOWS as BROWSER_SHOWS
from .turn_browser import BROWSER_TOOLS as BROWSER_TOOLS
from .turn_browser import BROWSER_UNANSWERED as BROWSER_UNANSWERED
from .turn_browser import BROWSER_UNANSWERED_CHAT as BROWSER_UNANSWERED_CHAT
from .turn_browser import BROWSER_UNANSWERED_MARK as BROWSER_UNANSWERED_MARK
from .turn_browser import BROWSER_UNANSWERED_WORKSTREAM as BROWSER_UNANSWERED_WORKSTREAM
from .turn_browser import CLOSE_NONE_OPEN as CLOSE_NONE_OPEN
from .turn_browser import CLOSE_TABS as CLOSE_TABS
from .turn_browser import CLOSE_TOOL as CLOSE_TOOL
from .turn_browser import CLOSE_UNCONFIRMED as CLOSE_UNCONFIRMED
from .turn_browser import CLOSE_UNCONFIRMED_MARK as CLOSE_UNCONFIRMED_MARK
from .turn_browser import CLOSED_BEFORE_S as CLOSED_BEFORE_S
from .turn_browser import CLOSED_FRESH_S as CLOSED_FRESH_S
from .turn_browser import CLOSED_WAIT_S as CLOSED_WAIT_S
from .turn_browser import DESKTOP_PLATFORMS as DESKTOP_PLATFORMS
from .turn_browser import HERMES_CLOSED_ALL as HERMES_CLOSED_ALL
from .turn_browser import HERMES_PRESS_NO_TARGET as HERMES_PRESS_NO_TARGET
from .turn_browser import HERMES_UNANSWERED as HERMES_UNANSWERED
from .turn_browser import MARKS_HINT as MARKS_HINT
from .turn_browser import MARKS_NUMBERS as MARKS_NUMBERS
from .turn_browser import MAX_BROWSER_CHATS as MAX_BROWSER_CHATS
from .turn_browser import MAX_BROWSER_MARKS as MAX_BROWSER_MARKS
from .turn_browser import MAX_BROWSER_SELECTION_CHARS as MAX_BROWSER_SELECTION_CHARS
from .turn_browser import MAX_BROWSER_TITLE_CHARS as MAX_BROWSER_TITLE_CHARS
from .turn_browser import MAX_BROWSER_URL_CHARS as MAX_BROWSER_URL_CHARS
from .turn_browser import MAX_CLOSE_ASKED_CHARS as MAX_CLOSE_ASKED_CHARS
from .turn_browser import MAX_CLOSED_ADDRESSES as MAX_CLOSED_ADDRESSES
from .turn_browser import MAX_CLOSED_KEPT as MAX_CLOSED_KEPT
from .turn_browser import MAX_CLOSED_MATCHED as MAX_CLOSED_MATCHED
from .turn_browser import MAX_MARK_ADDRESS_CHARS as MAX_MARK_ADDRESS_CHARS
from .turn_browser import MAX_MARK_KIND_CHARS as MAX_MARK_KIND_CHARS
from .turn_browser import MAX_MARK_SELECTOR_CHARS as MAX_MARK_SELECTOR_CHARS
from .turn_browser import MAX_MARK_TEXT_CHARS as MAX_MARK_TEXT_CHARS
from .turn_browser import MAX_MARK_WHAT_CHARS as MAX_MARK_WHAT_CHARS
from .turn_browser import MAX_SESSION_ID_CHARS
from .turn_browser import PRESS_ON_PAGE as PRESS_ON_PAGE
from .turn_browser import PRESS_ON_PAGE_MARK as PRESS_ON_PAGE_MARK
from .turn_browser import browser_unanswered as browser_unanswered
from .turn_browser import close_outcome as close_outcome
from .turn_browser import desktop_chat as desktop_chat
from .turn_browser import has_browser as has_browser
from .turn_browser import marks_words as marks_words
from .turn_browser import note_browser_chat as note_browser_chat
from .turn_browser import parse_browser as parse_browser
from .turn_browser import parse_closed as parse_closed
from .turn_browser import parse_marks as parse_marks
from .turn_browser import press_on_page as press_on_page
from .turn_browser import record_closed as record_closed

KEY = "conduit_turn_surface"
# A message queued behind a long turn may wait this long before it runs.
FRESH_S = 900.0
AUTHORITY_FRESH_S = FRESH_S
MAX_KEPT = 8
# A send can fail before its corresponding report arrives (issue 610).
DISCARDED_KEY = "conduit_turn_surface_discarded"
# The shared browser's page that goes with a reported message, by the text's hash, beside KEY's reports;
# an empty one for a message whose chat has the browser and sent no page (``shared_browser``).
BROWSER_KEY = "conduit_turn_browser"
DISCARD_HOLD_S = 60.0
_SHA256 = re.compile(r"[0-9a-f]{64}")

SURFACES = {
    "iphone": "the user's iPhone",
    "ipad": "the user's iPad",
    "mac": "the user's Mac",
    # Conduit for desktop on Windows (hermes-conduit-desktop); on a Mac it says `mac`.
    "windows": "the user's Windows PC",
    # Conduit for desktop on Linux (capability `turn-surface-linux`).
    "linux": "the user's Linux PC",
    "vision": "the user's Apple Vision Pro",
    "watch": "the user's Apple Watch",
    "carplay": "CarPlay in the user's car",
    "siri": "Siri or a Shortcut",
    # A widget's button (the Pulse widget's Do it, hermes-conduit#888): the
    # user tapped it on the Home Screen and Conduit wrote the words.
    "widget": "a button the user tapped on a Conduit widget, in words Conduit wrote",
}
INPUTS = ("typed", "spoken")
HINTS = {
    "carplay": "They are likely driving: answer briefly, in plain sentences meant to be heard, "
    "with no tables, links or lists.",
    "watch": "Its screen is small: keep the answer short, with no tables.",
    "widget": "Conduit isn't open: the user reads the answer later, in this chat.",
}
# Spoken questions are read one at a time; only typed turns can use the form.
SCREENS = ("iphone", "ipad", "mac", "windows", "linux", "vision")
FORM_HINT = (
    "When you need several details only the user can give (like dates or a budget), ask them in one "
    "clarify call with open questions: Conduit shows it as a form, and they may leave some blank."
)
# A synthesized file would be read out as a path on Hermes versions without a spoken-reply note.
SPOKEN_HINT = (
    "The answer is heard: say it in words, never with text_to_speech or a sound file of your own. "
    "A file the user asks for is still fine."
)
# Read Replies Aloud already voices the answer; don't add a second voice.
HEARD_HINT = (
    "Conduit also reads the answer aloud: never say it with text_to_speech or a sound file of your own. "
    "A file the user asks for is still fine."
)


class Report:
    __slots__ = (
        "browser",
        "entry",
        "heard",
        "session_id",
        "shared_browser",
        "surface",
        "text_sha256",
    )

    def __init__(
        self,
        session_id: str,
        text_sha256: str,
        surface: str,
        entry: str | None,
        heard: bool = False,
        browser: dict | None = None,
        shared_browser: bool = False,
    ) -> None:
        self.session_id = session_id
        self.text_sha256 = text_sha256
        self.surface = surface
        self.entry = entry
        self.heard = heard
        self.browser = browser
        self.shared_browser = shared_browser


# Whether Hermes here has drive_preview's look. The plugin sets it to browser_look.installed when it loads;
# loaded on its own (the dashboard's copy, tests) this file says nothing of look.
def looks_installed() -> bool:
    return False


def browser_line(page: dict, in_reach: bool = True, looks: bool | None = None) -> str:
    if in_reach and looks is None:
        try:
            looks = bool(looks_installed())
        except Exception:
            looks = False
    return turn_browser.browser_line(page, in_reach, bool(looks))


def parse(body: Any) -> Report:
    """A route's body as a report. Raises ValueError, with what's wrong, for
    anything else."""
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    session_id = body.get("session_id")
    if (
        not isinstance(session_id, str)
        or not session_id.strip()
        or len(session_id) > MAX_SESSION_ID_CHARS
    ):
        raise ValueError("session_id must be a chat's runtime session id")
    digest = body.get("text_sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("text_sha256 must be the lowercase hex SHA-256 of the message's text")
    surface = body.get("surface")
    if not isinstance(surface, str) or surface not in SURFACES:
        raise ValueError(f"surface must be one of {', '.join(SURFACES)}")
    entry = body.get("input")
    if entry is not None and (not isinstance(entry, str) or entry not in INPUTS):
        raise ValueError(f"input must be one of {', '.join(INPUTS)}, or left out")
    heard = body.get("heard", False)
    if not isinstance(heard, bool):
        raise ValueError("heard must be true or false, or left out")
    shared = body.get("shared_browser", False)
    if not isinstance(shared, bool):
        raise ValueError("shared_browser must be true or false, or left out")
    return Report(
        session_id.strip(),
        digest,
        surface,
        entry,
        heard,
        parse_browser(body.get("browser")),
        shared,
    )


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record(session: dict, report: Report, clock: Callable[[], float] = time.monotonic) -> None:
    """Keeps ``report`` on ``session`` (Hermes' record) for the turn of its
    text, unless its send already failed (``discard``)."""
    now = clock()
    if report.text_sha256 in _discarded(session, now):
        return
    kept = session.get(KEY)
    kept = (
        {digest: value for digest, value in kept.items() if _fresh(value, now)}
        if isinstance(kept, dict)
        else {}
    )
    # A repeated text moves to the end, so eviction takes the oldest report.
    kept.pop(report.text_sha256, None)
    kept[report.text_sha256] = (report.surface, report.entry, now, bool(report.heard))
    while len(kept) > MAX_KEPT:
        kept.pop(next(iter(kept)))
    pages = session.get(BROWSER_KEY)
    # Only the pages of the reports still kept, and this report's own (none: a resend without the page drops it).
    pages = (
        {
            digest: page
            for digest, page in pages.items()
            if digest in kept and digest != report.text_sha256
        }
        if isinstance(pages, dict)
        else {}
    )
    if report.browser:
        pages[report.text_sha256] = dict(report.browser)
    elif report.shared_browser:
        pages[report.text_sha256] = {}
    if report.browser or report.shared_browser:
        note_browser_chat(report.session_id)
    # One assignment each, the reports first: a turn that reads between the two takes its report
    # without its page, never a page whose report it can't find (which would lose the report's line too).
    session[KEY] = kept
    session[BROWSER_KEY] = pages


def take(
    session: Any,
    message: Any,
    clock: Callable[[], float] = time.monotonic,
    fresh_s: float = FRESH_S,
    browser: list | None = None,
) -> tuple[str, str | None, bool] | None:
    """Removes the report for ``message`` kept on ``session`` and returns its
    surface, entry and whether its reply is heard, while fresh. The shared
    browser's page that went with it, when there is one, is added to
    ``browser`` (an empty one for a chat that has the browser and sent no page)."""
    if not isinstance(session, dict):
        return None
    kept = session.get(KEY)
    text = _message_text(message)
    if not isinstance(kept, dict) or text is None:
        return None
    digest = text_sha256(text)
    value = kept.pop(digest, None)
    pages = session.get(BROWSER_KEY)
    page = pages.pop(digest, None) if isinstance(pages, dict) else None
    if value is None or not _fresh(value, clock(), fresh_s):
        return None
    if browser is not None and isinstance(page, dict):
        browser.append(page)
    surface, entry, _at, heard = value
    return surface, entry if entry in INPUTS else None, heard is True


def _fresh(value: Any, now: float, fresh_s: float = FRESH_S) -> bool:
    if not (isinstance(value, tuple) and len(value) == 4 and value[0] in SURFACES):
        return False
    at = value[2]
    return isinstance(at, float) and 0 <= now - at <= fresh_s


def _message_text(message: Any) -> str | None:
    """The turn's text: a string, or a parts list's text parts (a message
    sent with images)."""
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        parts = [
            part.get("text")
            for part in message
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        texts = [part for part in parts if isinstance(part, str)]
        return "\n".join(texts) if texts else None
    return None


def line(surface: str, entry: str | None = None, heard: bool = False) -> str:
    where = SURFACES[surface] + (f", {entry}" if entry else "")
    hint = FORM_HINT if surface in SCREENS and entry == "typed" else HINTS.get(surface)
    sound = SPOKEN_HINT if entry == "spoken" else HEARD_HINT if heard else None
    hints = [text for text in (hint, sound) if text]
    return f"[Conduit: this message came from {where}.{''.join(' ' + text for text in hints)}]"


# The gateway's dashboard and plugin load separately but need the same reports.
_AUTHORITY_STORE = "_conduit_turn_surface_authority"
MAX_AUTHORITY_CHATS = 256


def _authority_store() -> tuple[Any, dict]:
    store = sys.__dict__.get(_AUTHORITY_STORE)
    if store is None:
        store = sys.__dict__.setdefault(_AUTHORITY_STORE, (threading.Lock(), {}))
    return store


def record_for_authority(report: Report, clock: Callable[[], float] = time.monotonic) -> None:
    """Keeps ``report`` for its chat's next turn of that text, for a chat the
    gateway's session authority runs."""
    lock, chats = _authority_store()
    with lock:
        session = chats.pop(report.session_id, None) or {}
        record(session, report, clock)
        chats[report.session_id] = session
        while len(chats) > MAX_AUTHORITY_CHATS:
            chats.pop(next(iter(chats)))


def discard_for_authority(session_id: str, text: str) -> bool:
    """Forgets the report kept for ``text``'s turn in ``session_id``, a turn
    the gateway's session authority refused."""
    return discard_digest_for_authority(session_id, text_sha256(text))


def discard_digest_for_authority(session_id: str, digest: str) -> bool:
    """Forgets the report kept for the turn of the text hashing to
    ``digest`` in ``session_id``; True when there was one."""
    lock, chats = _authority_store()
    with lock:
        session = chats.pop(session_id, None)
        if not isinstance(session, dict):
            session = {}
        discarded = discard(session, digest)
        if session.get(KEY) or session.get(DISCARDED_KEY):
            chats[session_id] = session
            while len(chats) > MAX_AUTHORITY_CHATS:
                chats.pop(next(iter(chats)))
        return discarded


def _discarded(session: Any, now: float) -> dict:
    """The hashes discarded on ``session`` within ``DISCARD_HOLD_S``."""
    held = session.get(DISCARDED_KEY) if isinstance(session, dict) else None
    if not isinstance(held, dict):
        return {}
    return {
        digest: at
        for digest, at in held.items()
        if isinstance(at, float) and 0 <= now - at <= DISCARD_HOLD_S
    }


def discard(session: dict, digest: str, clock: Callable[[], float] = time.monotonic) -> bool:
    """Forgets the report on ``session`` (Hermes' record) for the text hashing
    to ``digest``; True when there was one. Conduit's send that failed: no
    turn of that text is coming, so the report would wait for another. With
    none kept yet, a report of it still on its way is dropped when it lands."""
    kept = session.get(KEY)
    if not isinstance(kept, dict) or digest not in kept:
        now = clock()
        held = _discarded(session, now)
        held.pop(digest, None)
        held[digest] = now
        while len(held) > MAX_KEPT:
            held.pop(next(iter(held)))
        # One assignment, as ``record`` writes it.
        session[DISCARDED_KEY] = held
        return False
    kept = dict(kept)
    kept.pop(digest)
    pages = session.get(BROWSER_KEY)
    if isinstance(pages, dict) and digest in pages:
        session[BROWSER_KEY] = {key: page for key, page in pages.items() if key != digest}
    # One assignment, as ``record`` writes it.
    session[KEY] = kept
    return True


def parse_discard(body: Any) -> tuple[str, str]:
    """A discard route's body: ``(session id, text digest)``. Raises
    ValueError, with what's wrong, for anything else."""
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    session_id = body.get("session_id")
    if (
        not isinstance(session_id, str)
        or not session_id.strip()
        or len(session_id) > MAX_SESSION_ID_CHARS
    ):
        raise ValueError("session_id must be a chat's runtime session id")
    digest = body.get("text_sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("text_sha256 must be the lowercase hex SHA-256 of the message's text")
    return session_id.strip(), digest


def _take_for_authority(
    session_id: Any, message: Any, clock: Callable[[], float], browser: list | None = None
) -> tuple[str, str | None, bool] | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    lock, chats = _authority_store()
    with lock:
        session = chats.get(session_id)
        kept = (
            take(session, message, clock, AUTHORITY_FRESH_S, browser)
            if session is not None
            else None
        )
        if session is not None and not session.get(KEY) and not _discarded(session, clock()):
            chats.pop(session_id, None)
    return kept


# conduit_show puts a card on a call's screen only for a turn that wasn't typed.
_turn_entries: dict[str, str | None] = {}
_turn_entries_lock = threading.Lock()
MAX_TURN_ENTRIES = 256


# An authority turn has no bound client, so the report is the only evidence Conduit sent it.
_authority_turns: OrderedDict[str, bool] = OrderedDict()


def _mark_authority_turn(session_id: Any, from_conduit: bool) -> None:
    if not isinstance(session_id, str) or not session_id:
        return
    with _turn_entries_lock:
        _authority_turns.pop(session_id, None)
        if from_conduit:
            _authority_turns[session_id] = True
            while len(_authority_turns) > MAX_TURN_ENTRIES:
                _authority_turns.popitem(last=False)


def sent_from_conduit_on_authority(session_id: Any) -> bool:
    """Whether the running turn of ``session_id``, a chat the gateway's
    session authority runs, is one Conduit reported sending."""
    if not isinstance(session_id, str) or not session_id:
        return False
    with _turn_entries_lock:
        return _authority_turns.get(session_id, False)


# The plugin's own work updates into a Bot Chat (work_broker.Broker.wake),
# by their text, until their turn starts: Hermes binds such a turn to
# whichever client has the chat open, Hermes Desktop or a browser, though no
# client sent it. Only a turn whose message is one of them counts, never one
# that merely reads like one.
WAKE_TTL_S = 6 * 3600.0  # queued behind the chat's running turn, which may be long
_wakes: OrderedDict[str, list[float]] = OrderedDict()
_woken: OrderedDict[str, bool] = OrderedDict()


MAX_WAKE_SENDS = 32  # per text; past it the oldest sending's turn counts as any other


def expect_wake(text: Any, clock: Callable[[], float] = time.monotonic) -> float | None:
    """The plugin is about to send ``text`` as its own hidden turn. Returns
    the sending's mark, for discard_wake when the send doesn't go out."""
    if not isinstance(text, str) or not text.strip():
        return None
    key = text.strip()
    with _turn_entries_lock:
        # The same text may go to two chats (one question asked of two
        # bots): each sending waits for a turn of its own. A sending past
        # the window will never count, so it goes now.
        now = clock()
        sent = [at for at in _wakes.pop(key, []) if 0 <= now - at <= WAKE_TTL_S]
        _wakes[key] = [*sent, now][-MAX_WAKE_SENDS:]
        while len(_wakes) > MAX_TURN_ENTRIES:
            _wakes.popitem(last=False)
        return now


def discard_wake(text: Any, at: float | None) -> None:
    """A sending expect_wake recorded didn't go out (refused or failed): no
    turn will answer it, so a turn with that text later isn't the plugin's."""
    if not isinstance(text, str) or at is None:
        return
    key = text.strip()
    with _turn_entries_lock:
        sent = _wakes.get(key)
        if sent and at in sent:
            sent.remove(at)
            if not sent:
                del _wakes[key]


def start_turn(
    session_id: Any, user_message: Any = None, clock: Callable[[], float] = time.monotonic
) -> None:
    """A turn of ``session_id`` starts: what an earlier turn's message was
    sent as no longer counts. ``user_message`` says whether it's one of the
    plugin's own work updates (expect_wake)."""
    _keep_entry(session_id, None)
    if not isinstance(session_id, str) or not session_id:
        return
    with _turn_entries_lock:
        _woken.pop(session_id, None)
        # A turn that never reaches note() (Pulse's) mustn't keep the last
        # turn's mark that Conduit sent it.
        _authority_turns.pop(session_id, None)
        key = user_message.strip() if isinstance(user_message, str) else None
        now = clock()
        times = [at for at in _wakes.get(key, []) if 0 <= now - at <= WAKE_TTL_S] if key else []
        if key in _wakes:
            del _wakes[key]
        sent = times.pop(0) if times else None
        if key and times:
            _wakes[key] = times
        if sent is not None:
            _woken[session_id] = True
            while len(_woken) > MAX_TURN_ENTRIES:
                _woken.popitem(last=False)


def woken(session_id: Any) -> bool:
    """Whether ``session_id``'s running turn answers the plugin's own work
    update, which no client sent: the clients that have the chat open don't
    say where it came from (.52, 2026-11-09: Desktop alone had the Bot Chat
    open, and its review card was refused as not_conduit)."""
    if not isinstance(session_id, str) or not session_id:
        return False
    with _turn_entries_lock:
        return session_id in _woken


def turn_entry(session_id: Any) -> str | None:
    """How the message of ``session_id``'s running turn was entered, as
    Conduit reported it ("typed" or "spoken"); None when unknown."""
    if not isinstance(session_id, str) or not session_id:
        return None
    with _turn_entries_lock:
        return _turn_entries.get(session_id)


def _keep_entry(session_id: Any, entry: str | None) -> None:
    if not isinstance(session_id, str) or not session_id:
        return
    with _turn_entries_lock:
        _turn_entries.pop(session_id, None)
        if entry in INPUTS:
            _turn_entries[session_id] = entry
            while len(_turn_entries) > MAX_TURN_ENTRIES:
                _turn_entries.pop(next(iter(_turn_entries)))


def current_session() -> Any:
    """Hermes' record of the chat whose turn runs on this thread, if Hermes'
    app gateway runs in this process. Never imports it: a copy this plugin
    imported would be a private one no client uses."""
    record_var = getattr(
        sys.modules.get("tui_gateway.server"), "_current_runtime_session_record", None
    )
    try:
        get = getattr(record_var, "get", None)
        return get() if callable(get) else None
    except Exception:
        return None


def note(
    from_conduit: bool,
    message: Any,
    transport: Any = None,
    clock: Callable[[], float] = time.monotonic,
    session_id: Any = None,
    platform: Any = None,
) -> str | None:
    """The line for this turn, or None. Never raises: a hook calls this. *platform* is the one Hermes
    runs the turn on: what the turn hears of the shared browser depends on it (``desktop_chat``)."""
    try:
        # A chat the gateway's authority runs: its report is the evidence.
        browser: list = []
        kept = _take_for_authority(session_id, message, clock, browser)
        _mark_authority_turn(session_id, kept is not None)
        if kept is None and not from_conduit:
            return None
        if kept is None:
            kept = take(current_session(), message, clock, browser=browser)
        if kept is None:
            # The plugin's Watch jobs and call chats name their own surface.
            surface = getattr(transport, "conduit_surface", None)
            kept = (
                (surface, getattr(transport, "conduit_input", None), False)
                if surface in SURFACES
                else None
            )
        if kept is None:
            return None
        surface, entry, heard = kept
        _keep_entry(session_id, entry)
        said = line(surface, entry if entry in INPUTS else None, heard)
        return f"{said}\n{browser_line(browser[0], desktop_chat(platform))}" if browser else said
    except Exception:
        return None
