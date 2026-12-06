"""Public card schema and normalization for the agent and dashboard."""

from __future__ import annotations

import json
from typing import Any

from ..integration.paths import card_schema_path
from . import diff
from .diff import (
    DIFF_ID,
    DiffError,
    diff_lines,
)
from .diff import (
    _unquoted as _unquoted,
)
from .markdown import (
    _INFO_MARKDOWN as _INFO_MARKDOWN,
)
from .markdown import (
    MARKDOWN_DIFF_CHARS,
    MARKDOWN_DIFF_FILES,
    MARKDOWN_DIFF_LINES,
    fallback_markdown,
    open_fence,
)
from .rules import (
    _OPEN_BANNED as _OPEN_BANNED,
)
from .rules import (
    _TYPE_FIELDS as _TYPE_FIELDS,
)
from .rules import (
    BOARD_FEATURE,
    BOARD_TYPES,
    COMPOSED_FEATURE,
    COMPOSED_TYPES,
    DIFF_FEATURE,
    DIFF_TYPES,
    FEATURE_TYPES,
    INFO_TYPES,
    LEGACY_MAX_CARDS,
    LIVE_TYPES,
    MAX_FIELDS,
    MEDIA_TYPES,
    OPEN_SCHEMES,
    PLACE_TYPES,
    REVIEW_FEATURE,
    REVIEW_ID,
    REVIEW_TYPES,
    WORK_REF,
    _apply_rules,
    has_actions,
    names_secret,
    plain_message,
    without_actions,
)
from .rules import (
    _field_value as _field_value,
)
from .values import (
    _INVALID,
    _normalize,
    _note,
    clean_text,
)
from .values import (
    _cell as _cell,
)
from .values import (
    _clean_line as _clean_line,
)

__all__ = [
    "ANSWER_DIFF_FILES",
    "BOARD_FEATURE",
    "BOARD_TYPES",
    "CARD_SCHEMA",
    "COMPOSED_FEATURE",
    "COMPOSED_TYPES",
    "DEFINITION",
    "DIFF_FEATURE",
    "DIFF_ID",
    "DIFF_TYPES",
    "FEATURE_TYPES",
    "INFO_TYPES",
    "INLINE_DIFF_FILES",
    "INLINE_DIFF_LINES",
    "LAYOUT_SCHEMA",
    "LEGACY_MAX_CARDS",
    "LIVE_TYPES",
    "MARKDOWN_DIFF_CHARS",
    "MARKDOWN_DIFF_FILES",
    "MARKDOWN_DIFF_LINES",
    "MAX_CARDS",
    "MAX_COMPARED_TEXT",
    "MAX_DIFF_INPUT",
    "MAX_DIFF_LINES",
    "MAX_DIFF_LINE_CHARS",
    "MAX_FIELDS",
    "MEDIA_TYPES",
    "NEXT_SCHEMA",
    "OPEN_SCHEMES",
    "PLACE_TYPES",
    "REVIEW_FEATURE",
    "REVIEW_ID",
    "REVIEW_TYPES",
    "SCHEMA_PATH",
    "VERSION",
    "WORK_REF",
    "DiffError",
    "answer_diff",
    "carries_whole",
    "clean_text",
    "diff_lines",
    "fallback_markdown",
    "has_actions",
    "names_secret",
    "normalize_card",
    "normalize_cards",
    "normalize_layout",
    "normalize_next",
    "open_fence",
    "parse_patch",
    "plain_message",
    "read_diff",
    "read_patch_file",
    "tool_parameter",
    "without_actions",
]

SCHEMA_PATH = card_schema_path()


def _load() -> dict[str, Any]:
    with open(SCHEMA_PATH, encoding="utf-8") as handle:
        return json.load(handle)


DEFINITION: dict[str, Any] = _load()
CARD_SCHEMA: dict[str, Any] = DEFINITION["card"]
MAX_CARDS: int = DEFINITION["max_cards"]
VERSION: int = DEFINITION["version"]


def tool_parameter(description: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``cards`` parameter of a tool: a short list of cards. A diff card
    takes its changes as ``inputs.diff`` (a patch, a patch file or two
    texts), which normalizing reads into the card's diff, and a review card
    its options as ``inputs.review`` (pages and pictures), which the tool
    keeps on the host before normalizing (show_tool). ``extra`` adds
    card types the tool fills in itself before normalizing (conduit_show's
    saved templates), each named by its field."""
    properties = {
        **CARD_SCHEMA["properties"],
        "diff": DEFINITION["inputs"]["diff"],
        "review": DEFINITION["inputs"]["review"],
        **(extra or {}),
    }
    if extra:
        kind = properties["type"]
        properties["type"] = {**kind, "enum": [*kind["enum"], *extra]}
    return {
        "type": "array",
        "maxItems": MAX_CARDS,
        "description": description,
        "items": {**CARD_SCHEMA, "properties": properties},
    }


def normalize_cards(value: Any, notes: list[str] | None = None) -> list[dict[str, Any]]:
    """The valid cards in ``value``, normalized; invalid ones are dropped.

    With ``notes``, each thing dropped or cut is added to it as a line the
    model can act on, like ``cards[1].table.rows[3]: 4 cells for 3 columns,
    dropped``. Normalizing is the same with or without it."""
    if not isinstance(value, list):
        if notes is not None and value is not None:
            notes.append("cards: not a list, nothing shown")
        return []
    cards = []
    live = set()
    for index, raw in enumerate(value):
        if len(cards) == MAX_CARDS:
            if notes is not None:
                notes.append(
                    f"cards: only {MAX_CARDS} can be shown at once, the rest were left out"
                )
            break
        card = normalize_card(raw, notes, f"cards[{index}]")
        if card is None:
            continue
        if "live" in card:
            if card["live"] in live:
                del card["live"]
                if notes is not None:
                    notes.append(f"cards[{index}].live: another card has that name, left out")
            else:
                live.add(card["live"])
        cards.append(card)
    return cards


def normalize_card(
    raw: Any, notes: list[str] | None = None, path: str = "card"
) -> dict[str, Any] | None:
    raw = _prepared(raw, notes, path)
    card = _normalize(CARD_SCHEMA, raw, path, notes)
    if card is _INVALID:
        _note(notes, f"{path}: dropped")
        return None
    result = _apply_rules(card, raw, notes, path)
    if result is None:
        _note(notes, f"{path}: dropped")
    return result


def _prepared(raw: Any, notes: list[str] | None = None, path: str = "card") -> Any:
    """A table's cells and column names as text, so a number, a blank or a
    null keeps its place in the row: a string stays as it is (an empty one
    is \u2013), a number becomes its digits, anything else is \u2013. A diff
    card's changes (inputs.diff) read into its files and hunks
    (``read_diff``)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        return raw
    # The kind as _normalize will match it, cleaned, so a hidden character
    # or a space can't make the two disagree.
    kind = clean_text(raw["type"]).lower()
    if kind == "diff":
        return _prepared_diff(raw, notes, path)
    if kind != "table":
        return raw
    table = raw.get("table")
    if not isinstance(table, dict):
        return raw
    table = dict(table)
    if isinstance(table.get("columns"), list):
        table["columns"] = [_cell(cell) for cell in table["columns"]]
    if isinstance(table.get("rows"), list):
        table["rows"] = [
            [_cell(cell) for cell in row] if isinstance(row, list) else row for row in table["rows"]
        ]
    return {**raw, "table": table}


NEXT_SCHEMA: dict[str, Any] = DEFINITION["board"]["next"]
LAYOUT_SCHEMA: dict[str, Any] = DEFINITION["board"]["layout"]


def normalize_next(value: Any, notes: list[str] | None = None) -> list[str]:
    """The follow-ups worth offering under a set of cards (the board's
    rules): each item checked as the schema's text, the ones that aren't a
    plain message and repeats dropped, then the first maxItems kept."""
    if not isinstance(value, list):
        if value is not None:
            _note(notes, "next: not a list of messages, left out")
        return []
    limit = NEXT_SCHEMA["maxItems"]
    kept: list[str] = []
    for index, raw in enumerate(value):
        text = _normalize(NEXT_SCHEMA["items"], raw, f"next[{index}]", notes)
        if text is _INVALID:
            continue
        if not plain_message(text):
            _note(notes, f'next[{index}]: "{text}" isn\'t a plain message, left out')
            continue
        if text.lower() in (other.lower() for other in kept):
            _note(notes, f'next[{index}]: "{text}" is there twice, kept once')
            continue
        if len(kept) == limit:
            _note(notes, f"next: at most {limit}, the rest were left out")
            break
        kept.append(text)
    return kept


def normalize_layout(value: Any, notes: list[str] | None = None) -> str | None:
    """tabs, or None for the default stack."""
    layout = _normalize(LAYOUT_SCHEMA, value, "layout", notes) if value is not None else _INVALID
    return "tabs" if layout == "tabs" else None


# The most a diff may hold, whatever it came in: a patch file's bytes or a
# patch's (or a text's) characters.
MAX_DIFF_INPUT = 2_000_000
# The longest before or after compared on the host, as the schema says.
MAX_COMPARED_TEXT = 20_000
# What a diff keeps: the files the schema lists, then the lines over all of
# them; past either, the card says how many more and the model hears why.
MAX_DIFF_LINES = 20_000
MAX_DIFF_LINE_CHARS = 1000
# A diff short enough for the card to carry whole (the chat's history, and
# so the model's context, holds it); a longer one is kept on the host and
# the card lists its files (``answer_diff``).
INLINE_DIFF_LINES = 150
INLINE_DIFF_FILES = 20
ANSWER_DIFF_FILES = 100

_DIFF_INPUTS = ("patch", "patch_file", "before", "after")


def _prepared_diff(raw: dict[str, Any], notes: list[str] | None, path: str) -> dict[str, Any]:
    """A diff card's input read into the files and hunks the card keeps; a
    card already read (one an answer holds) stays as it is."""
    given = raw.get("diff")
    if not isinstance(given, dict) or (
        "files" in given and not any(key in given for key in _DIFF_INPUTS)
    ):
        return raw
    try:
        files = read_diff(given)
    except DiffError as error:
        _note(notes, f"{path}.diff{error.where}: {error}")
        return {**raw, "diff": None}
    limit = CARD_SCHEMA["properties"]["diff"]["properties"]["files"]["maxItems"]
    kept, problems = diff._kept(
        files, limit=limit, max_lines=MAX_DIFF_LINES, max_line_chars=MAX_DIFF_LINE_CHARS
    )
    for problem in problems:
        _note(notes, f"{path}.diff: {problem}")
    return {**raw, "diff": kept}


def read_diff(given: dict[str, Any]) -> list[dict[str, Any]]:
    """Read a diff from a patch, a patch file, or a pair of texts."""
    return diff.read_diff(
        given,
        max_input=MAX_DIFF_INPUT,
        max_compared_text=MAX_COMPARED_TEXT,
        max_line_chars=MAX_DIFF_LINE_CHARS,
    )


def read_patch_file(path: Any) -> str:
    """Read a bounded patch file from the host."""
    return diff.read_patch_file(path, max_input=MAX_DIFF_INPUT)


def parse_patch(text: str, name: Any = None) -> list[dict[str, Any]]:
    """Read a unified diff into files and hunks."""
    return diff.parse_patch(text, name, max_line_chars=MAX_DIFF_LINE_CHARS)


def carries_whole(diff: dict[str, Any]) -> bool:
    """Whether a card can carry this diff whole."""
    return diff_lines(diff) <= INLINE_DIFF_LINES and len(diff["files"]) <= INLINE_DIFF_FILES


def answer_diff(diff: dict[str, Any], diff_id: str | None) -> dict[str, Any]:
    """What a card carries of a diff too long to carry whole: its files
    (the first ANSWER_DIFF_FILES) without their hunks, the totals, and the
    id the host keeps the whole diff under (none when it couldn't)."""
    files = [
        {key: value for key, value in file.items() if key != "hunks"}
        for file in diff["files"][:ANSWER_DIFF_FILES]
    ]
    answer: dict[str, Any] = {"files": files, "added": diff["added"], "removed": diff["removed"]}
    more = diff.get("more_files", 0) + max(0, len(diff["files"]) - ANSWER_DIFF_FILES)
    if more:
        answer["more_files"] = more
    if diff_id:
        answer["id"] = diff_id
    return answer
