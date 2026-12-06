"""PresentStore shared by the Hermes tools and dashboard route."""

from __future__ import annotations

import importlib.util
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cards import _open_fence as _open_fence
from .cards import _shows_cards, clip_markdown, show_card
from .devices import exchange, has_feature_everywhere
from .prompts import (
    RoomPrompt,
    _elsewhere,
    _find,
    _link,
    _pc,
    _pc_status,
    _room,
    _shown,
    keep_prompt,
)
from .protocol import _INSTALLATION as _INSTALLATION
from .protocol import _PROMPT_ID as _PROMPT_ID
from .protocol import (
    CARD_DEVICE_RECENT_S,
    CARD_TTL_S,
    CARDS_PER_HOUR,
    CHAT_CARDS_FEATURE,
    DEFAULT_TTL_MINUTES,
    DEVICE_TTL_S,
    FEATURE_DEVICE_RECENT_S,
    FILE_NAME,
    FINISHED_TTL_S,
    HOUR_S,
    LINK_ASK_FEATURE,
    MAPS_MODES,
    MAX_ACTION_LABEL_CHARS,
    MAX_CARD_MARKDOWN_CHARS,
    MAX_CARD_TITLE_CHARS,
    MAX_CARDS,
    MAX_DEVICE_NAME_CHARS,
    MAX_DEVICES,
    MAX_EDIT_TEXT_CHARS,
    MAX_FEATURES,
    MAX_LINK_ID_CHARS,
    MAX_MAPS_TO_CHARS,
    MAX_PC_ID_CHARS,
    MAX_PREVIEW_CHARS,
    MAX_PROMPTS,
    MAX_RESULTS,
    MAX_ROOM_ANSWERS_KEPT,
    MAX_ROOM_ANSWERS_KEPT_ALL,
    MAX_ROOM_ASKS_SHOWN,
    MAX_ROOM_ASKS_WAITING,
    MAX_ROOM_BUDGETS,
    MAX_ROOM_ID_CHARS,
    MAX_ROOM_NAME_CHARS,
    MAX_SPOKEN_YES,
    MAX_SPOKEN_YES_CHARS,
    MAX_TITLE_CHARS,
    MAX_TTL_MINUTES,
    MAX_WAITING,
    NAVIGATE_FEATURE,
    OUTCOMES,
    PC_ASK_FEATURE,
    PC_ASK_TTL_MINUTES,
    PC_VIA,
    PER_HOUR,
    ROOM_ASK_FEATURE,
    ROOM_ASK_TTL_MINUTES,
    ROOM_ASKS_ALL_PER_HOUR,
    ROOM_ASKS_PER_HOUR,
    ROOM_WORK_FEATURE,
    SEEN_REFRESH_S,
    SESSION_KEY_MAX_BYTES,
    SHOW_DEVICE_RECENT_S,
    SHOW_FEATURE,
    STATES,
    VERSION,
    VIAS,
    PresentError,
    first_line,
)
from .protocol import _line as _line
from .protocol import _session_key as _session_key
from .protocol import _text as _text
from .state import _normalized
from .storage import JsonStateFile

__all__ = [
    "CARDS_PER_HOUR",
    "CARD_DEVICE_RECENT_S",
    "CARD_TTL_S",
    "CHAT_CARDS_FEATURE",
    "DEFAULT_TTL_MINUTES",
    "DEVICE_TTL_S",
    "FEATURE_DEVICE_RECENT_S",
    "FILE_NAME",
    "FINISHED_TTL_S",
    "HOUR_S",
    "LINK_ASK_FEATURE",
    "MAPS_MODES",
    "MAX_ACTION_LABEL_CHARS",
    "MAX_CARDS",
    "MAX_CARD_MARKDOWN_CHARS",
    "MAX_CARD_TITLE_CHARS",
    "MAX_DEVICES",
    "MAX_DEVICE_NAME_CHARS",
    "MAX_EDIT_TEXT_CHARS",
    "MAX_FEATURES",
    "MAX_LINK_ID_CHARS",
    "MAX_MAPS_TO_CHARS",
    "MAX_PC_ID_CHARS",
    "MAX_PREVIEW_CHARS",
    "MAX_PROMPTS",
    "MAX_RESULTS",
    "MAX_ROOM_ANSWERS_KEPT",
    "MAX_ROOM_ANSWERS_KEPT_ALL",
    "MAX_ROOM_ASKS_SHOWN",
    "MAX_ROOM_ASKS_WAITING",
    "MAX_ROOM_BUDGETS",
    "MAX_ROOM_ID_CHARS",
    "MAX_ROOM_NAME_CHARS",
    "MAX_SPOKEN_YES",
    "MAX_SPOKEN_YES_CHARS",
    "MAX_TITLE_CHARS",
    "MAX_TTL_MINUTES",
    "MAX_WAITING",
    "NAVIGATE_FEATURE",
    "OUTCOMES",
    "PC_ASK_FEATURE",
    "PC_ASK_TTL_MINUTES",
    "PC_VIA",
    "PER_HOUR",
    "ROOM_ASKS_ALL_PER_HOUR",
    "ROOM_ASKS_PER_HOUR",
    "ROOM_ASK_FEATURE",
    "ROOM_ASK_TTL_MINUTES",
    "ROOM_WORK_FEATURE",
    "SEEN_REFRESH_S",
    "SESSION_KEY_MAX_BYTES",
    "SHOW_DEVICE_RECENT_S",
    "SHOW_FEATURE",
    "STATES",
    "VERSION",
    "VIAS",
    "PresentError",
    "PresentStore",
    "clip_markdown",
    "first_line",
]


class PresentStore(JsonStateFile):
    """A profile's confirm prompts and short-lived call cards."""

    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        super().__init__(Path(home) / FILE_NAME, clock, _normalize_state)

    def exchange(self, body: Any) -> dict[str, Any]:
        """Apply phone answers and return the prompts and cards it can show."""
        return exchange(self._locked, self.clock, _card_schema, body)

    def has_device(self) -> bool:
        """Whether a Conduit that shows prompts has exchanged with this
        profile."""
        return bool(self._load()["devices"])

    def can_show(self) -> bool:
        """Whether a Conduit that shows cards exchanged with this profile
        recently."""
        return _shows_cards(self._load(), self.clock())

    def has_feature(self, feature: str) -> bool:
        """Whether a Conduit that exchanged with this profile recently says
        it can do ``feature`` (like "maps-navigate")."""
        now = self.clock()
        return any(
            feature in device.get("features", []) and now - device["seen_at"] < CARD_DEVICE_RECENT_S
            for device in self._load()["devices"].values()
        )

    def has_feature_everywhere(self, feature: str) -> bool:
        """Whether every recently active card-capable device on the newest build supports a feature."""
        now = self.clock()
        return has_feature_everywhere(self._load()["devices"], now, feature)

    def confirm(
        self,
        title: Any,
        preview: Any,
        action_label: Any = None,
        *,
        spoken_yes: Any = None,
        session_id: Any = None,
        ttl_minutes: Any = None,
        maps: Any = None,
    ) -> dict[str, Any]:
        """Keeps a confirm prompt for the phone. Raises PresentError when it
        won't."""
        return self._keep(
            title,
            preview,
            action_label,
            spoken_yes=spoken_yes,
            session_id=session_id,
            ttl_minutes=ttl_minutes,
            maps=maps,
        )[0]

    def _keep(
        self,
        title: Any,
        preview: Any,
        action_label: Any = None,
        *,
        spoken_yes: Any = None,
        session_id: Any = None,
        ttl_minutes: Any = None,
        maps: Any = None,
        room: RoomPrompt | None = None,
        link: dict[str, Any] | None = None,
        pc: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], bool]:

        return keep_prompt(
            self._locked,
            self.clock,
            title,
            preview,
            action_label,
            spoken_yes=spoken_yes,
            session_id=session_id,
            ttl_minutes=ttl_minutes,
            maps=maps,
            room=room,
            link=link,
            pc=pc,
        )

    def ask_room(
        self, question: Any, share: Any, *, room_id: Any, room_name: Any, session_id: Any
    ) -> tuple[dict[str, Any], bool]:
        """Keeps a room's ask (room_asks) for a Conduit that shows them: the
        question as its title, what would be shared as its preview. Asks are
        the room's (one profile has one agent in a room), so the same
        question still waiting in the room, whichever of its sessions asked,
        is returned instead of a new one; the bool says whether it's new.
        Raises PresentError when it won't."""
        room = _room({"id": room_id, "name": room_name})
        if room is None or not _session_key(session_id):
            # A room's ask without a session it can keep would be dropped on the next read.
            raise PresentError("invalid", "A room's ask needs the room and its session.")
        return self._keep(
            question,
            share,
            "Share",
            spoken_yes=["share it"],
            session_id=session_id,
            ttl_minutes=ROOM_ASK_TTL_MINUTES,
            room=room,
        )

    def ask_room_work(
        self,
        title: Any,
        instructions: Any,
        *,
        room_id: Any,
        room_name: Any,
        session_id: Any,
        send: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Keeps a room's work ask (work_tool) for a Conduit that shows them:
        what would start (or, with send, what running work is sent) as its
        title, the instructions as its preview. The same one still waiting in
        the room is returned instead; the bool says whether it's new. Raises
        PresentError when it won't."""
        room = _room({"id": room_id, "name": room_name, "work": True})
        if room is None or not _session_key(session_id):
            raise PresentError("invalid", "A room's work ask needs the room and its session.")
        label, spoken = ("Send", ["send it"]) if send else ("Start", ["start it"])
        return self._keep(
            title,
            instructions,
            label,
            spoken_yes=spoken,
            session_id=session_id,
            ttl_minutes=ROOM_ASK_TTL_MINUTES,
            room=room,
        )

    def withdraw_room_work(self, prompt_id: Any) -> None:
        """Takes back a room's work ask still waiting (work_tool couldn't keep
        what a yes would do), so the phone never offers it."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if (
                prompt is not None
                and prompt.get("room", {}).get("work")
                and prompt["status"] == "waiting"
            ):
                prompt.update(status="cancelled", finished_at=int(self.clock()), reported=True)

    def ask_link(
        self, title: Any, preview: Any, *, link: Any, ttl_minutes: Any = ROOM_ASK_TTL_MINUTES
    ) -> dict[str, Any]:
        """Keeps a Link's ask (link_asks) for a Conduit that shows them: what's asked as its title, what would be
        shared (or the question) as its preview. Raises PresentError when it won't. Its Share answers only when
        ``link.share``: Conduit shows it only then, and a question's is refused (_take_result)."""
        kept = _link(link)
        if kept is None:
            raise PresentError("invalid", "A Link's ask needs the Link.")
        spoken = ["share it"] if kept["share"] else None
        return self._keep(
            title, preview, "Share", spoken_yes=spoken, ttl_minutes=ttl_minutes, link=kept
        )[0]

    def link_ask(self, prompt_id: Any) -> dict[str, Any] | None:
        """One of the Links' asks as it stands, with what the owner wrote (``edit_text``)."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or not prompt.get("link"):
                return None
            return {**_shown(prompt), "preview": prompt["preview"], "link": prompt["link"]}

    def settle_link(self, prompt_id: Any, outcome: str, edit_text: str = "") -> bool:
        """The owner answered a Link's ask elsewhere (the CLI): its prompt leaves the phone, answered that way.
        False only when it was answered already (on the phone)."""
        if outcome not in OUTCOMES:
            raise PresentError("invalid", "outcome is confirmed, declined or edit")
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or not prompt.get("link"):
                return True
            if prompt["status"] != "waiting":
                return False
            prompt.update(status=outcome, via="tap", finished_at=int(self.clock()), reported=True)
            if outcome == "edit" and edit_text:
                prompt["edit_text"] = _text(edit_text, MAX_EDIT_TEXT_CHARS)
            return True

    def ask_pc(self, title: Any, preview: Any, *, pc: Any) -> dict[str, Any]:
        """Keeps a computer's ask (pc_control_tool) for a Conduit that shows them: whether the chat may control the
        computer as its title, which chat and what it can do as its preview. Raises PresentError when it won't (no
        such Conduit connected recently)."""
        kept = _pc(pc)
        if kept is None:
            raise PresentError("invalid", "A computer's ask needs the computer and the request.")
        return self._keep(
            title,
            preview,
            "Allow",
            spoken_yes=["allow it"],
            ttl_minutes=PC_ASK_TTL_MINUTES,
            pc=kept,
        )[0]

    def pc_ask(self, prompt_id: Any) -> dict[str, Any] | None:
        """A computer's ask as it stands, with its computer and request (``pc``). Only reads, and one that can't be
        read raises rather than reading as no ask (as room_ask), so the computer's dialog keeps following it."""
        prompt = _find(self._load(for_write=True), prompt_id)
        if prompt is None or not prompt.get("pc"):
            return None
        return {**_shown(prompt), "pc": prompt["pc"]}

    def settle_pc(self, prompt_id: Any, allowed: bool, computer: str = "") -> str:
        """The computer answered its own ask (its dialog): the first answer counts. The status after:
        ``confirmed`` or ``declined`` (whoever answered first), ``expired`` or ``cancelled``, or ``gone``. With
        ``computer``, only that computer's ask."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if (
                prompt is None
                or not prompt.get("pc")
                or (computer and prompt["pc"]["computer"] != computer)
            ):
                return "gone"
            if prompt["status"] == "waiting":
                # Answered on the computer, not tapped on a phone (hermes-conduit#3424).
                prompt.update(
                    status="confirmed" if allowed else "declined",
                    via=PC_VIA,
                    finished_at=int(self.clock()),
                    reported=True,
                )
            return _pc_status(prompt)

    def withdraw_pc(self, prompt_id: Any) -> str:
        """The chat's action was answered or given up on: its ask leaves every Conduit. The status after."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or not prompt.get("pc"):
                return "gone"
            if prompt["status"] == "waiting":
                prompt.update(status="cancelled", finished_at=int(self.clock()))
            prompt["reported"] = True
            return _pc_status(prompt)

    def room_answers(self, room_id: Any, work: bool = False) -> list[dict[str, Any]]:
        """The answered (or expired) asks of a room its agent hasn't heard
        yet (``mark_heard``), oldest first, each with its question (``title``)
        and what it would share (``preview``). By room, not session: a
        compacted room session's continuation hears them too."""
        if not isinstance(room_id, str) or not room_id:
            return []
        with self._locked() as state:
            found = [
                prompt
                for prompt in state["prompts"]
                if prompt.get("room", {}).get("id") == room_id
                and bool(prompt["room"].get("work")) == work
                and prompt["status"] != "waiting"
                and not prompt["reported"]
            ]
            return [{**_shown(prompt), "preview": prompt["preview"]} for prompt in found]

    def mark_heard(self, prompt_ids: Any) -> None:
        """Marks a room's answered asks heard (its turn read them), or a Link's sent back."""
        ids = (
            {prompt_id for prompt_id in prompt_ids if isinstance(prompt_id, str)}
            if isinstance(prompt_ids, (list, tuple, set))
            else set()
        )
        if not ids:
            return
        with self._locked() as state:
            for prompt in state["prompts"]:
                if prompt["id"] in ids and _elsewhere(prompt) and prompt["status"] != "waiting":
                    prompt["reported"] = True

    def room_ask(self, prompt_id: Any) -> dict[str, Any] | None:
        """One of a room's asks as it stands. An answer stays unheard until
        the turn the tool gave it to replies (``mark_heard``). Only reads:
        no lock, since a save replaces the file whole (issue 608), and one
        that can't be read raises rather than reading as no ask."""
        prompt = _find(self._load(for_write=True), prompt_id)
        if prompt is None or not prompt.get("room"):
            return None
        return {**_shown(prompt), "preview": prompt["preview"]}

    def show(
        self,
        title: Any,
        markdown: Any,
        *,
        session_id: Any = None,
        cards: Any = None,
        markdown_is_fallback: bool = False,
        layout: str | None = None,
    ) -> dict[str, Any]:
        """Keeps a card for the screen of the user's voice call. ``cards``
        are rich cards, already normalized; ``markdown`` is what shows where
        they can't be drawn (``markdown_is_fallback``: only there, it's the
        cards' own text). ``layout`` "tabs" shows the cards one at a time.
        Raises PresentError when it won't."""

        return show_card(
            self._locked,
            self.clock,
            _card_schema,
            CARDS_PER_HOUR,
            title,
            markdown,
            session_id=session_id,
            cards=cards,
            markdown_is_fallback=markdown_is_fallback,
            layout=layout,
        )

    def get(self, prompt_id: Any) -> dict[str, Any] | None:
        """One prompt as it stands, without marking it reported (for polling)."""
        prompt = _find(self._load(), prompt_id)
        return _shown(prompt) if prompt else None

    def status(self, prompt_id: Any = None) -> list[dict[str, Any]]:
        """One prompt (any state) or, without an id, the waiting prompts and
        every outcome the agent hasn't seen. Outcomes returned are marked
        reported."""
        with self._locked() as state:
            # A room's asks are its agent's (room_asks), a Link's its owner's (link_asks), never a private chat's.
            if prompt_id is not None:
                prompt = _find(state, prompt_id)
                found = [prompt] if prompt and not _elsewhere(prompt) else []
            else:
                found = [
                    prompt
                    for prompt in state["prompts"]
                    if not _elsewhere(prompt)
                    and (prompt["status"] == "waiting" or not prompt["reported"])
                ]
            shown = [_shown(prompt) for prompt in found]
            for prompt in found:
                if prompt["status"] != "waiting":
                    prompt["reported"] = True
            return shown

    def unreported_outcomes(self) -> list[dict[str, Any]]:
        """Outcomes the agent hasn't seen yet, oldest first, marked seen."""
        with self._locked() as state:
            found = [
                prompt
                for prompt in state["prompts"]
                if prompt["status"] != "waiting"
                and not prompt["reported"]
                and not _elsewhere(prompt)
            ]
            for prompt in found:
                prompt["reported"] = True
            return [_shown(prompt) for prompt in found]

    def cancel(self, prompt_id: Any) -> dict[str, Any] | None:
        """Takes back a waiting prompt; the prompt as it stands after (an
        answered one keeps its answer), or None when there's no such prompt."""
        with self._locked() as state:
            prompt = _find(state, prompt_id)
            if prompt is None or _elsewhere(prompt):
                return None
            if prompt["status"] == "waiting":
                prompt.update(status="cancelled", finished_at=int(self.clock()))
            prompt["reported"] = True
            return _shown(prompt)


def _normalize_state(raw: Any, now: float) -> dict[str, Any]:
    return _normalized(raw, now, _card_schema, CARDS_PER_HOUR)


_card_schema_module: Any = None
_card_schema_lock = threading.Lock()


_CARD_SCHEMA_MISSING = object()


def _card_schema() -> Any:
    """Load the schema from this install; a missing schema leaves Markdown usable."""
    global _card_schema_module
    with _card_schema_lock:
        if _card_schema_module is None:
            path = Path(__file__).resolve().parents[2] / "card_schema.py"
            spec = importlib.util.spec_from_file_location("conduit_push_present_card_schema", path)
            try:
                if spec is None or spec.loader is None:
                    raise ImportError("card_schema.py is missing")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:
                module = _CARD_SCHEMA_MISSING
            _card_schema_module = module
        return None if _card_schema_module is _CARD_SCHEMA_MISSING else _card_schema_module
