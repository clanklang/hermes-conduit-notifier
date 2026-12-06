"""Normalize model replies into Pulse memory records."""

from __future__ import annotations

import re
import secrets
from collections.abc import Collection, Sequence
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any

from . import memory_read as _memory_read
from . import pulse_claims
from . import pulse_memory as _runtime

if TYPE_CHECKING:
    from .pulse_memory import Llm


def _reminded(item: dict) -> bool:
    """A commitment whose reminder went out: memory can only close it."""
    return item.get("status") == "reminded" and isinstance(item.get("closed_at"), (int, float))


def _parts(evidence: str) -> list[str]:
    """A quote's parts (it may skip words with an ellipsis), normalized; []
    when there's too little to tell where it came from."""
    parts = [
        part for part in (_memory_read._norm(p) for p in _runtime._ELLIPSIS.split(evidence)) if part
    ]
    return [] if not parts or sum(map(len, parts)) < 8 or min(map(len, parts)) < 3 else parts


def _row_with(
    evidence: str, chunk: Sequence[Any], hint: Any, role: str | None = None
) -> Any | None:
    """The row whose text holds every part of ``evidence`` (a quote may skip
    words with an ellipsis), trying the line the model named first; only
    one of ``role``'s, when given."""
    parts = _parts(evidence)
    if not parts:
        return None  # too little to tell where it came from
    order = list(chunk)
    if (
        isinstance(hint, (int, float))
        and not isinstance(hint, bool)
        and 1 <= hint <= len(chunk)
        and float(hint).is_integer()
    ):
        order.insert(0, order.pop(int(hint) - 1))
    for row in order:
        if role is not None and row["role"] != role:
            continue
        text = _memory_read._norm(_memory_read._text(row["content"]))
        if all(part in text for part in parts):
            return row
    return None


def _due(
    value: Any, words: Any, chunk: Sequence[Any], row: Any, zone: tzinfo
) -> tuple[str, float | None]:
    """The due date as said and its time, only when the words that gave it
    are on the item's own line or the one either side ("Friday?" "Yes"),
    it isn't before the day they were said, and a weekday they name is the
    date's."""
    if not isinstance(value, str) or not value.strip() or not _said_near(words, chunk, row):
        return "", None
    return _dated(value, words, _memory_read._local(row["timestamp"], zone), zone)


def _dated(
    value: str, words: Any, said_at: datetime, zone: tzinfo, within: float | None = None
) -> tuple[str, float | None]:
    """``value`` as a due date ("YYYY-MM-DD", or with "THH:MM") and its
    time in ``zone``, when it isn't before ``said_at`` (local), a weekday
    the words that gave it (``words``) name is its, and it's no further out
    than ``within`` seconds, when given."""
    said = _memory_read._norm(words)
    value = value.strip().replace(" ", "T")
    if not _runtime._DUE.fullmatch(value):
        return "", None
    form = "%Y-%m-%dT%H:%M" if "T" in value else "%Y-%m-%d"
    try:
        when = datetime.strptime(value, form)
    except ValueError:
        return "", None
    if when.date() < said_at.date() or ("T" in value and when < said_at.replace(tzinfo=None)):
        return "", None  # already past when it was said
    if within is not None and (when - said_at.replace(tzinfo=None)).total_seconds() > within:
        return "", None
    named = [day for day in _runtime._WEEKDAYS if re.search(rf"\b(?:{day}|{day[:3]})\b", said)]
    if named and _weekday(when) not in named:
        return "", None
    return value, when.replace(tzinfo=zone).timestamp()


def _said_near(words: Any, chunk: Sequence[Any], row: Any) -> bool:
    """Whether the words that gave a date are on ``row`` or the row either
    side of it."""
    said = _memory_read._norm(words)
    at = next((n for n, other in enumerate(chunk) if other is row), None)
    return (
        at is not None
        and bool(said)
        and any(
            said in _memory_read._norm(_memory_read._text(other["content"]))
            for other in chunk[max(0, at - 1) : at + 2]
        )
    )


def _yearly(
    value: Any, occasion: Any, words: Any, chunk: Sequence[Any], row: Any, zone: tzinfo
) -> tuple[str, str]:
    """A fact's yearly date as said, "MM-DD" or "YYYY-MM-DD" with the year it
    began, and what it is (OCCASIONS, "other" when the model named none),
    only when the words that gave it are on its line or the one either side,
    as for a due date. A year before MIN_YEAR or after the one it was said
    in is left out, and so is one that makes 29 February no real date."""
    found = _runtime._YEARLY.fullmatch(value.strip()) if isinstance(value, str) else None
    if found is None or not _said_near(words, chunk, row):
        return "", ""
    year, month, day = (int(found[1]) if found[1] else None), int(found[2]), int(found[3])
    if not _real(2000, month, day):  # a leap year: 29 February is a real date
        return "", ""
    if year is not None and not (
        _runtime.MIN_YEAR <= year <= _memory_read._local(row["timestamp"], zone).year
        and _real(year, month, day)
    ):
        year = None
    what = str(occasion or "").strip().lower()
    return (
        f"{year:04d}-" if year is not None else ""
    ) + f"{month:02d}-{day:02d}", what if what in _runtime.OCCASIONS else "other"


def _place(value: Any, on: Any, row: Any) -> tuple[str, str]:
    """A commitment's or promise's place words, only when they're on its own
    line, and whether it's for arriving there or leaving ("arrive" unless
    the model said "leave")."""
    words = _memory_read._clip(value, _runtime.PLACE_LIMIT).strip(" \"'“”\u2018\u2019.,!?")
    if not words or _memory_read._norm(words) not in _memory_read._norm(
        _memory_read._text(row["content"])
    ):
        return "", ""
    return words, "leave" if str(on or "").strip().lower() == "leave" else "arrive"


def _real(year: int, month: int, day: int) -> bool:
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return True


def _weekday(when: datetime) -> str:
    return _runtime._WEEKDAYS[when.weekday()]


def _number(value: Any, allowed: set[int]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, float):
        value = int(value) if value.is_integer() else str(value)
    try:
        number = int(str(value).strip().lstrip("#"))
    except ValueError:
        return None
    return number if number in allowed else None


def _item(
    raw: Any,
    chunk: Sequence[Any],
    zone: tzinfo,
    remembered: Sequence[dict] = (),
    handoffs: Collection[int] = (),
    now: float | None = None,
    repeats: Sequence[dict] = (),
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    text = _memory_read._clip(raw.get("text"), 300)
    # The prompt asks for 200; the rest is room for quotes and ellipses.
    evidence = _memory_read._clip(raw.get("evidence"), 300).strip(" \"'“”\u2018\u2019")
    if kind not in _runtime.KINDS or not text or not evidence:
        return None
    row = _row_with(evidence, chunk, raw.get("line"))
    if row is None:
        return None  # not something that was said
    if row["id"] in handoffs:
        return None  # Pulse's own reminder, or Hermes's answer to it
    if _runtime.SPEAKERS.get(kind, row["role"]) != row["role"]:
        return None  # the user's commitment in Hermes's words, or Hermes's promise in the user's
    due, due_at = _due(raw.get("due"), raw.get("due_words"), chunk, row, zone)
    every_year, occasion = (
        _yearly(raw.get("every_year"), raw.get("occasion"), raw.get("due_words"), chunk, row, zone)
        if kind == "fact"
        else ("", "")
    )
    if every_year:
        due, due_at = "", None  # it comes round every year: never due once, so never expired
    place_words, place_on = (
        _place(raw.get("place"), raw.get("place_on"), row)
        if kind in _runtime.PLACE_KINDS
        else ("", "")
    )
    # A date without a time lasts to the end of its day.
    late = (
        kind == "commitment"
        and due_at is not None
        and now is not None
        and now - (due_at if "T" in due else due_at + 86400.0) > _runtime.LATE_S
    )
    # Said again, a commitment Pulse already reminded of is a new item.
    kin = _runtime.KIN.get(kind, (kind,))
    allowed = {item["id"] for item in remembered if item["kind"] in kin and not _reminded(item)}
    replaces = _number(
        raw.get("replaces"), allowed
    )  # a change wins over a repeat when both are named
    same_as = None if replaces else _number(raw.get("same_as"), allowed)
    if same_as is None and replaces is None:
        # The model missed a plain repeat: the same words, or the same sentence.
        # Among everything standing (``repeats``) when given, not just what the
        # model was shown: the shortlist (candidates) can miss a repeat said in
        # another chat in other words around it (notifier #550: "midterm
        # elections dashboard" shared one word with "election dashboard").
        said, summary = _memory_read._norm(evidence), _memory_read._norm(text)
        same_as = next(
            (
                item["id"]
                for item in (repeats or remembered)
                if item["kind"] == kind
                and not _reminded(item)
                and (
                    _memory_read._norm(item["evidence"]) == said
                    or _memory_read._norm(item["text"]) == summary
                )
            ),
            None,
        )
    return {
        "kind": kind,
        "text": text,
        "evidence": evidence,
        "explicit": int(raw.get("explicit") is True),
        "due": due,
        "due_at": due_at,
        "message_id": row["id"],
        "mentioned_at": row["timestamp"],
        "same_as": same_as,
        "replaces": replaces,
        "late": late,
        "every_year": every_year,
        "occasion": occasion,
        "place_words": place_words,
        "place_on": place_on,
    }


CLOSABLE = ("commitment", "promise", "intention", "watch", "deadline")


def _closed(raw: Any, chunk: Sequence[Any], remembered: Sequence[dict]) -> dict[str, Any] | None:
    """A remembered item the chunk shows done or called off, with the words
    that show it."""
    if not isinstance(raw, dict):
        return None
    number = _number(
        raw.get("number"), {item["id"] for item in remembered if item["kind"] in CLOSABLE}
    )
    status = str(raw.get("status") or "").strip().lower()
    evidence = _memory_read._clip(raw.get("evidence"), 300).strip(" \"'“”\u2018\u2019")
    if number is None or status not in ("done", "cancelled") or not evidence:
        return None
    row = _row_with(evidence, chunk, raw.get("line"))
    if row is None:
        return None
    return {"id": number, "status": status, "evidence": evidence, "message_id": row["id"]}


def _claim(raw: Any, chunk: Sequence[Any]) -> dict[str, Any] | None:
    """Something Hermes said it had just done (pulse_claims), in the words
    of one of its lines."""
    if not isinstance(raw, dict):
        return None
    action = str(raw.get("action") or "").strip().lower()
    text = _memory_read._clip(raw.get("text"), 300)
    evidence = _memory_read._clip(raw.get("evidence"), 300).strip(" \"'“”\u2018\u2019")
    if action not in pulse_claims.ACTIONS or not text or not evidence:
        return None
    row = _row_with(evidence, chunk, raw.get("line"), role="assistant")
    if row is None:
        return None  # not something Hermes said
    return {
        "action": action,
        "text": text,
        "evidence": evidence,
        "message_id": row["id"],
        "said_at": row["timestamp"],
    }


def extract(
    llm: Llm,
    chunk: Sequence[Any],
    zone: tzinfo,
    outcomes: Sequence[dict] = (),
    remembered: Sequence[dict] = (),
    handoffs: Collection[int] = (),
    now: float | None = None,
    claims: list[dict] | None = None,
    repeats: Sequence[dict] = (),
) -> tuple[list[dict], list[dict], int]:
    """The chunk's items, the remembered items it closes, and the tokens the
    call used; what Hermes said it had just done goes into ``claims`` when
    given (_claim). Rows in ``handoffs`` (handoff_rows) can close an item
    but never add one; a commitment read ``now`` (run passes it for a
    backfill's reads), over LATE_S after its time, is marked ``late``. A
    plain repeat (the same words or sentence) the model didn't name is
    looked for in ``repeats`` (everything standing) when given, else in
    ``remembered`` (_item)."""
    remembered_text = _memory_read.render_remembered(remembered, zone) or "(nothing yet)"
    chat_text = _memory_read.render(chunk, zone, outcomes, handoffs)
    mark = secrets.token_hex(6)
    while mark in remembered_text or mark in chat_text:
        mark = secrets.token_hex(6)
    instructions = _runtime.INSTRUCTIONS.replace("MARK", mark)
    text = (
        f"<<<remembered {mark}\n{remembered_text}\nremembered {mark}>>>\n\n"
        f"<<<chat {mark}\n{chat_text}\nchat {mark}>>>"
    )
    # What the call sent, when the model doesn't report usage: a failed call
    # is charged its input, not output it never produced.
    estimate = (len(instructions) + len(text)) // 4
    try:
        parsed, tokens = llm(instructions, text, schema=_runtime.SCHEMA)
    except Exception as error:
        raise _runtime.ChunkFailed(type(error).__name__, estimate) from error
    tokens = tokens if isinstance(tokens, int) and tokens > 0 else estimate + _runtime.MAX_TOKENS
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        raise _runtime.BadReply("BadReply: not a JSON object with an items list", tokens)
    try:
        items, closed, found = _parse(parsed, chunk, zone, remembered, handoffs, now, repeats)
    except Exception as error:
        raise _runtime.BadReply(f"BadReply: {type(error).__name__}", tokens) from error
    if claims is not None:
        claims.extend(found)
    return items, closed, tokens


def _parse(
    parsed: dict,
    chunk: Sequence[Any],
    zone: tzinfo,
    remembered: Sequence[dict],
    handoffs: Collection[int] = (),
    now: float | None = None,
    repeats: Sequence[dict] = (),
) -> tuple[list[dict], list[dict], list[dict]]:
    if len(parsed["items"]) > _runtime.MAX_ITEMS:
        _runtime.logger.info(
            "conduit_push: Pulse memory kept the first %d of %d items from a chunk",
            _runtime.MAX_ITEMS,
            len(parsed["items"]),
        )
    items, seen = [], set()
    for item in (
        _item(raw, chunk, zone, remembered, handoffs, now, repeats)
        for raw in parsed["items"][: _runtime.MAX_ITEMS]
    ):
        # Once per chunk; the same words as an intention and an interest are one plan (KIN).
        key = item and (
            min(_runtime.KIN.get(item["kind"], (item["kind"],))),
            _memory_read._norm(item["evidence"]),
        )
        if item and key not in seen:
            seen.add(key)
            items.append(item)
    closed_raw = parsed.get("closed")
    closed_raw = closed_raw if isinstance(closed_raw, list) else []
    closed = [
        entry
        for entry in (_closed(raw, chunk, remembered) for raw in closed_raw[: _runtime.MAX_ITEMS])
        if entry
    ]
    claims_raw = parsed.get("claims")
    claims_raw = claims_raw if isinstance(claims_raw, list) else []
    claims, said = [], set()
    for claim in (_claim(raw, chunk) for raw in claims_raw[: pulse_claims.MAX_CLAIMS]):
        if claim and (claim["message_id"], claim["action"]) not in said:  # once per line and action
            said.add((claim["message_id"], claim["action"]))
            claims.append(claim)
    return items, closed, claims


# Closed once per profile (0.153.8): items an older build kept from a subagent's run,
# whose "user" was the parent agent's brief (hermes._subagent).
SUBAGENT_SWEPT = "subagent_items_swept"


SUBAGENT_CLOSED_BY = "pulse: read from a subagent's run, not the user"
