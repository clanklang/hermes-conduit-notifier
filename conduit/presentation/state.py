"""Normalization of persisted presentation records."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .cards import _card
from .devices import normalize_devices
from .prompts import _prompt, _room, _trim_prompts
from .protocol import HOUR_S, MAX_CARDS, MAX_ROOM_BUDGETS, PER_HOUR, ROOM_ASKS_PER_HOUR, VERSION


def _normalized(
    raw: Any, now: float, schema_for_store: Callable[[], Any], cards_per_hour: int
) -> dict[str, Any]:
    """A well-formed state from whatever is on disk, with waiting prompts past
    their time expired and old entries dropped."""
    state: dict[str, Any] = {
        "version": VERSION,
        "devices": {},
        "prompts": [],
        "asked": [],
        "room_asked": {},
        "cards": [],
        "shown": [],
    }
    if not isinstance(raw, dict):
        return state
    state["devices"] = normalize_devices(raw.get("devices"), now)
    prompts = raw.get("prompts")
    seen_ids: set[str] = set()
    for item in prompts if isinstance(prompts, list) else []:
        prompt = _prompt(item, now)
        if prompt is not None and prompt["id"] not in seen_ids:
            seen_ids.add(prompt["id"])
            state["prompts"].append(prompt)
    _trim_prompts(state)
    asked = raw.get("asked")
    if isinstance(asked, list):
        state["asked"] = [
            at
            for at in asked
            if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < HOUR_S
        ][-PER_HOUR:]
    room_asked = raw.get("room_asked")
    budgets = {}
    for room_id, times in room_asked.items() if isinstance(room_asked, dict) else ():
        kept = (
            sorted(
                at
                for at in times
                if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < HOUR_S
            )[-ROOM_ASKS_PER_HOUR:]
            if isinstance(times, list)
            else []
        )
        if isinstance(room_id, str) and _room({"id": room_id}) is not None and kept:
            budgets[room_id] = kept
    # The rooms that asked most recently.
    for room_id in sorted(budgets, key=lambda room: budgets[room][-1])[-MAX_ROOM_BUDGETS:]:
        state["room_asked"][room_id] = budgets[room_id]
    cards = raw.get("cards")
    card_ids: set[str] = set()
    for item in cards if isinstance(cards, list) else []:
        card = _card(item, now, schema_for_store)
        if card is not None and card["id"] not in card_ids:
            card_ids.add(card["id"])
            state["cards"].append(card)
    state["cards"] = state["cards"][-MAX_CARDS:]
    shown = raw.get("shown")
    if isinstance(shown, list):
        state["shown"] = [
            at
            for at in shown
            if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < HOUR_S
        ][-cards_per_hour:]
    return state
