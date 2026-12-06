"""Fill saved card slots and expand repeat sections before normalization."""

from __future__ import annotations

import copy
import re
from typing import Any

from .values import _cell

MAX_REPEAT_ITEMS = 20
MAX_SECTIONS = 8  # a card's sections, as cards/card-schema.json caps them
MAX_FILL_CHARS = 2000

_SLOT = re.compile(r"\{\{\s*([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?)\s*\}\}")

# Fields a whole slot fills with a number.
_NUMBER_KEYS = ("progress", "min", "max")


def _slots(value: Any, found: set[str], numbers: set[str], key: str = "") -> None:
    if isinstance(value, str):
        found.update(match.group(1) for match in _SLOT.finditer(value))
        whole = _SLOT.fullmatch(value.strip())
        if whole and key in _NUMBER_KEYS:
            numbers.add(whole.group(1))
    elif isinstance(value, dict):
        for inner_key, inner in value.items():
            _slots(inner, found, numbers, inner_key)
    elif isinstance(value, list):
        for inner in value:
            _slots(inner, found, numbers, key)


def _sample_fill(card: dict[str, Any]) -> dict[str, Any]:
    found: set[str] = set()
    numbers: set[str] = set()
    _slots(card, found, numbers)
    fill: dict[str, Any] = {}
    for slot in sorted(found):
        head, _, key = slot.partition(".")
        sample = 0 if slot in numbers else "Sample"
        if key:
            items = fill.setdefault(head, [{}])
            if isinstance(items, list):
                items[0][key] = sample
        else:
            fill.setdefault(head, sample)
    return fill


def expand_template(
    card: dict[str, Any], fill: dict[str, Any], notes: list[str], path: str
) -> dict[str, Any] | None:
    """The template with its slots filled and its repeat sections drawn once
    per item; a slot the fill doesn't give becomes empty text."""
    card = copy.deepcopy(card)
    missing: dict[str, str] = {}
    sections = card.get("sections")
    if isinstance(sections, list):
        drawn = []
        for index, section in enumerate(sections):
            if isinstance(section, dict) and isinstance(section.get("repeat"), str):
                slot = section.pop("repeat")
                items = fill.get(slot)
                if not isinstance(items, list):
                    notes.append(f"{path}.fill.{slot}: not given, its section left out")
                    continue
                if not items:
                    notes.append(f"{path}.fill.{slot}: empty, its section left out")
                    continue
                # Each item draws a section, and the card keeps to MAX_SECTIONS:
                # the template's other sections keep their place.
                after = sum(
                    1
                    for later in sections[index + 1 :]
                    if not (isinstance(later, dict) and isinstance(later.get("repeat"), str))
                )
                room = max(0, min(MAX_REPEAT_ITEMS, MAX_SECTIONS - len(drawn) - after))
                if len(items) > room:
                    notes.append(
                        f"{path}.fill.{slot}: {room} of its {len(items)} items fit (each item is one of the "
                        f"card's {MAX_SECTIONS} sections), the rest were left out; split them over more cards"
                    )
                for number, item in enumerate(items[:room], start=1):
                    if not isinstance(item, dict):
                        notes.append(
                            f"{path}.fill.{slot}: item {number} is {_a_kind(item)}, not an object of "
                            "its section's slots, so it was left out"
                        )
                        continue
                    scope = {f"{slot}.{key}": value for key, value in item.items()}
                    drawn.append(_filled(section, scope, missing, prefix=f"{slot}."))
            else:
                drawn.append(section)
        card["sections"] = drawn
    card = _filled(card, fill, missing)
    for slot in sorted(missing):
        notes.append(
            f"{path}.fill.{slot}: {missing[slot]}, left empty (an element left with nothing is left out)"
        )
    return card


def _a_kind(value: Any) -> str:
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return "text" if isinstance(value, str) else "a value"


def _filled(
    value: Any, fill: dict[str, Any], missing: dict[str, str], prefix: str = "", key: str = ""
) -> Any:
    if isinstance(value, str):
        whole = _SLOT.fullmatch(value.strip())
        if whole and key in _NUMBER_KEYS and (not prefix or whole.group(1).startswith(prefix)):
            given = fill.get(whole.group(1))
            # A slot that is the whole value takes a number or true/false as
            # it is (a progress, a min), so it stays one.
            if isinstance(given, (int, float)) and not isinstance(given, bool):
                return given

        def put(match: re.Match[str]) -> str:
            slot = match.group(1)
            if prefix and not slot.startswith(prefix):
                return match.group(0)
            given = fill.get(slot)
            if isinstance(given, bool):
                return "on" if given else "off"
            if isinstance(given, (int, float)):
                return _cell(given)
            if isinstance(given, str):
                return given[:MAX_FILL_CHARS]
            # A list or object given for a text slot is the model's mistake, not a gap.
            missing[slot] = (
                "not given" if given is None else f"{_a_kind(given)}, which this slot can't take"
            )
            return ""

        return _SLOT.sub(put, value)
    if isinstance(value, dict):
        return {
            inner_key: _filled(inner, fill, missing, prefix, inner_key)
            for inner_key, inner in value.items()
        }
    if isinstance(value, list):
        return [_filled(inner, fill, missing, prefix, key) for inner in value]
    return value
