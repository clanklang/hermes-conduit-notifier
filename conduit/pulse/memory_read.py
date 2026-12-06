"""Read quiet chats and assemble bounded transcript context."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from . import memory_items as _memory_items
from . import pulse_hermes as hermes
from . import pulse_ledger as ledger
from . import pulse_memory as _runtime
from . import pulse_store as store


@dataclass(frozen=True)
class Chat:
    profile: str  # "" for this profile, else the other profile's name
    home: Path
    chat_id: str
    after_id: int  # read rows after this one...
    since: float  # ...written after this time
    read_to: float  # when the last row already read was written (``since`` when none)
    until: float | None = None  # a backfill reads only rows written up to this time
    marks: str = "watermarks"  # where this read is recorded (pulse_store.MARKS)
    window: float = 0.0  # a backfill's window start, which its marks carry


def _text(content: Any) -> str:
    text = content if isinstance(content, str) else ""
    text = _runtime._CODE.sub(
        lambda m: (
            m.group(0)
            if len(m.group(0)) <= _runtime.CODE_LIMIT
            else f"[code, {m.group(0).count(chr(10)) + 1} lines]"
        ),
        text,
    )
    return re.sub(r"\s+", " ", text).strip()


def _norm(text: Any) -> str:
    return (
        re.sub(r"\s+", " ", (text if isinstance(text, str) else "").translate(_runtime._QUOTES))
        .strip()
        .casefold()
    )


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _local(epoch: float, zone: tzinfo) -> datetime:
    return datetime.fromtimestamp(epoch, zone)


def due_chats(
    pulse_store: store.PulseStore,
    sources: Sequence[tuple[str, Path, str]],
    *,
    now: float,
    window: tuple[float, float] | None = None,
    unreadable: list[str] | None = None,
) -> Iterator[Chat]:
    """Chats with rows not read yet that have been quiet for ``IDLE_S``, in
    each source (profile, home, home chat to leave out). A chat Hermes
    continued from another (compression) starts where its parent stopped,
    so it waits while its parent still has rows to read: compression copies
    some of them into it. With ``window`` (from, to), a backfill: only rows
    written in it, recorded in their own marks. Another profile's home that
    can't be read is skipped, and named in ``unreadable``."""
    if window:
        (since, until), table = window, "backfill_marks"
    else:
        since, until, table = pulse_store.get("memory_since"), None, "watermarks"
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        return
    marks: dict[tuple[str, str], dict] = {
        (m["profile"], m["chat_id"]): m
        for m in pulse_store.watermarks(table, since if window else None)
    }
    for profile, home, exclude in sources:
        try:
            rows = hermes.chat_activity(home, exclude_chat=exclude, since=since, until=until)
        except hermes.HermesUnreadable:
            if not profile:
                raise
            if unreadable is not None:
                unreadable.append(profile)
            continue  # another profile's chats are a bonus, not a reason to fail
        behind = {
            row["chat_id"]
            for row in rows
            if (marks.get((profile, row["chat_id"])) or {"message_id": 0})["message_id"]
            < row["last_id"]
        }
        for row in rows:
            if (
                row["last_at"] > now - _runtime.IDLE_S and not window
            ):  # a backfill's rows end where live reading starts
                continue
            mark = marks.get((profile, row["chat_id"]))
            if mark and (mark["retry_at"] > now or mark["message_id"] >= row["last_id"]):
                continue
            if mark and mark["message_id"] > 0:
                yield Chat(
                    profile,
                    home,
                    row["chat_id"],
                    mark["message_id"],
                    since,
                    mark["at"],
                    until,
                    table,
                    since if window else 0.0,
                )
                continue
            if row["parent"] in behind:
                continue
            parent = marks.get((profile, row["parent"])) if row["parent"] else None
            start = max(since, parent["at"]) if parent and parent["message_id"] > 0 else since
            yield Chat(
                profile,
                home,
                row["chat_id"],
                0,
                start,
                start,
                until,
                table,
                since if window else 0.0,
            )


def chunks(rows: Sequence[Any], zone: tzinfo, now: float) -> list[list[Any]]:
    """Rows split where the local date changes, after a gap over ``GAP_S``,
    or at ``CHUNK_CHARS``. Unanswered messages at the end are left for a
    later run while they are younger than ``HOLD_S``."""
    rows = list(rows)
    while rows and rows[-1]["role"] == "user" and now - rows[-1]["timestamp"] < _runtime.HOLD_S:
        rows.pop()
    out: list[list[Any]] = []
    current: list[Any] = []
    size = 0
    for row in rows:
        length = len(_text(row["content"])) + 40
        if current and (
            _local(row["timestamp"], zone).date() != _local(current[-1]["timestamp"], zone).date()
            or row["timestamp"] - current[-1]["timestamp"] > _runtime.GAP_S
            or size + length > _runtime.CHUNK_CHARS
        ):
            out.append(current)
            current, size = [], 0
        current.append(row)
        size += length
    if current:
        out.append(current)
    return out


def render(
    chunk: Sequence[Any],
    zone: tzinfo,
    outcomes: Sequence[dict] = (),
    handoffs: Collection[int] = (),
) -> str:
    """The chunk as numbered lines, with this chat's tool outcomes as
    unnumbered lines where they happened, and Pulse's hand-offs
    (``handoff_rows``) marked."""
    pending = sorted(outcomes, key=lambda o: o["at"])
    lines = []
    for number, row in enumerate(chunk, 1):
        while pending and pending[0]["at"] < row["timestamp"]:
            lines.append(f"    (tool) {ledger.line(pending.pop(0))}")
        who = "User" if row["role"] == "user" else "Hermes"
        if row["id"] in handoffs:
            who += (
                " (Pulse's reminder)" if row["role"] == "user" else " (answering Pulse's reminder)"
            )
        cut = (
            " …[cut]"
            if isinstance(row["content"], str) and len(row["content"]) >= _runtime.PER_MESSAGE
            else ""
        )
        lines.append(
            f"[{number}] {_local(row['timestamp'], zone):%a %Y-%m-%d %H:%M} {who}: "
            f"{_text(row['content'])}{cut}"
        )
    lines.extend(f"    (tool) {ledger.line(outcome)}" for outcome in pending)
    return "\n".join(lines)


def handoff_texts(pulse_store: store.PulseStore) -> list[tuple[float, str]]:
    """The reminders Do it can hand on, as (when the card was made, the
    reminder as handoff_rows compares it), from the newest cards Do it is on:
    the text Do it leaves in the composer, its news or else its title (the
    app's PulseCard.actionMessage), and nothing else on the card."""
    texts = []
    for card in pulse_store.cards(_runtime.HANDOFF_CARDS):
        if card["kind"] not in _runtime.HANDOFF_KINDS:
            continue
        text = _norm(_text(card["news"] or card["title"]))
        if len(text) >= _runtime.HANDOFF_MIN:
            texts.append((float(card["created_at"]), text))
    return texts


def handoff_rows(rows: Sequence[Any], texts: Sequence[tuple[float, str]]) -> set[int]:
    """The rows of ``rows`` (oldest first) that hand on a Pulse card's
    reminder: a user row holding one, written after its card, and Hermes's
    rows after it up to the next user row."""
    ids: set[int] = set()
    answering = False
    for row in rows:
        if row["role"] == "user":
            text = _norm(_text(row["content"]))
            answering = bool(text) and any(
                made <= row["timestamp"] and reminder in text for made, reminder in texts
            )
        if answering:
            ids.add(row["id"])
    return ids


def handoffs_in(
    home: Path, chat_id: str, rows: Sequence[Any], texts: Sequence[tuple[float, str]]
) -> set[int]:
    """handoff_rows over one chat's ``rows``, from the user row the first of
    them answers when that was read before them (an earlier run, or before a
    report's window), so a reminder read once still marks an answer read
    later."""
    if not texts or not rows:
        return set()
    asked = (
        hermes.user_row_before(
            home, chat_id=chat_id, before_id=rows[0]["id"], max_chars=_runtime.PER_MESSAGE
        )
        if rows[0]["role"] == "assistant"
        else None
    )
    return handoff_rows(([asked] if asked else []) + list(rows), texts)


_WORD = re.compile(r"[a-z0-9][a-z0-9'-]{3,}")


_ENDINGS = ("ing", "ed", "es", "s")


def _words(text: Any) -> set[str]:
    """The words of 4 letters or more, each as stem gives it, so a close
    said in other words meets its item."""
    return {stem(word) for word in _WORD.findall(_norm(text))}


def stem(word: str) -> str:
    """A word without a common ending, spelled so its forms meet: "called"
    and "call" are "call", "flights" and "flight" "flight", "closed" and
    "close" "clos", "planned" and "plan" "plan", "replied" and "reply"
    "repli"."""
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 4 and not word.endswith("ss"):
            word = word[: -len(ending)]
            break
    if (len(word) > 4 and word.endswith("e")) or (
        len(word) > 4 and word[-1] == word[-2] and word[-1] not in "aeiou"
    ):
        word = word[:-1]
    return word[:-1] + "i" if word.endswith("y") else word


def candidates(
    remembered: Sequence[dict], chunk: Sequence[Any], chat_id: str, profile: str = ""
) -> list[dict]:
    """The remembered items (open, or reminded lately) the model should see
    beside a chunk: this chat's newest (``profile``'s chat: another
    profile's may share its id), then the ones sharing the most words with
    the chunk, any profile's."""
    words = set().union(*(_words(_text(row["content"])) for row in chunk)) if chunk else set()
    same = [
        item
        for item in remembered
        if item["chat_id"] == chat_id and item.get("profile", "") == profile
    ][: _runtime.MAX_CANDIDATES // 2]
    taken = {item["id"] for item in same}
    scored = sorted(
        (
            (len(words & _words(item["text"] + " " + item["evidence"])), item)
            for item in remembered
            if item["id"] not in taken
        ),
        key=lambda pair: (-pair[0], -pair[1]["mentioned_at"]),
    )
    return (
        same + [item for score, item in scored if score >= 2][: _runtime.MAX_CANDIDATES - len(same)]
    )


def render_remembered(remembered: Sequence[dict], zone: tzinfo) -> str:
    return "\n".join(
        f"#{item['id']} {item['kind']}: {item['text']}"
        + (f" (due {item['due']})" if item["due"] else "")
        + (f" (every year on {item['every_year']})" if item.get("every_year") else "")
        + (
            f" (when {'leaving' if item.get('place_on') == 'leave' else 'at'} {item['place_words']})"
            if item.get("place_words")
            else ""
        )
        + f" ({said_where(item)} {_local(item['mentioned_at'], zone):%Y-%m-%d}: "
        f'"{_clip(item["evidence"], 120)}")'
        + (
            f" (reminded {_local(item['closed_at'], zone):%Y-%m-%d})"
            if _memory_items._reminded(item)
            else ""
        )
        for item in remembered
    )


def said_where(item: dict) -> str:
    """How an item came to be remembered, before its date: "said" in a
    chat, or logged on the phone (a deadline from the Shortcuts inbox)."""
    if not item.get("from_inbox"):
        return "said"
    return (
        f"logged on the phone from {item['sender']}"
        if item.get("sender")
        else "logged on the phone"
    )
