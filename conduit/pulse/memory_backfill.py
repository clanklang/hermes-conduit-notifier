"""Scope Pulse memory backfills and estimate their work."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import tzinfo
from pathlib import Path
from typing import Any

from . import pulse_dates
from . import pulse_hermes as hermes
from . import pulse_memory as _runtime
from . import pulse_store as store
from .memory_read import _local


def active_backfill(pulse_store: store.PulseStore) -> dict | None:
    """The backfill being read, if any: {"from", "to", ...} epoch seconds."""
    backfill = pulse_store.get("memory_backfill")
    if not isinstance(backfill, dict) or not backfill.get("active") or not has_window(backfill):
        return None
    return backfill


def covers_scope(pulse_store: store.PulseStore, backfill: dict) -> bool:
    """Whether a finished backfill read every profile memory reads now: one
    read under `pulse report this-profile` doesn't count for the others once
    the report reads every profile, nor for a profile it left out
    (`report_excluded`) that is read now, so their older chats are still to
    read."""
    if pulse_store.get("report_profiles") != "all":
        return True
    return backfill.get("scope") != "this" and set(skipped(backfill)) <= set(
        pulse_store.excluded_profiles()
    )


def scope(pulse_store: store.PulseStore, backfill: Any = None) -> str:
    """The profiles a backfill starting (or carrying on) now covers: "this"
    if it, or memory now, reads only this profile."""
    narrow = isinstance(backfill, dict) and backfill.get("scope") == "this"
    return "this" if narrow or pulse_store.get("report_profiles") != "all" else "all"


def skipped(backfill: Any) -> list[str]:
    """The profiles a backfill left out by name (its "left_out")."""
    kept = backfill.get("left_out") if isinstance(backfill, dict) else None
    return [name for name in kept if isinstance(name, str)] if isinstance(kept, list) else []


def leaves_out(pulse_store: store.PulseStore, backfill: Any = None) -> list[str]:
    """The profiles a backfill starting (or carrying on, then its own too)
    now leaves out by name, when it reads every other profile."""
    now = pulse_store.excluded_profiles() if pulse_store.get("report_profiles") == "all" else []
    return sorted({*skipped(backfill), *now})


def has_window(backfill: Any) -> bool:
    return (
        isinstance(backfill, dict)
        and all(
            isinstance(backfill.get(key), (int, float))
            and not isinstance(backfill.get(key), bool)
            and 0 <= backfill[key] <= _runtime.MAX_EPOCH
            for key in ("from", "to")
        )
        and backfill["from"] <= backfill["to"]
    )


def backfill_window(
    pulse_store: store.PulseStore, days: int, now: float
) -> tuple[float, float] | None:
    """What a backfill of ``days`` would read: from ``days`` ago to where
    memory has read back to already (where it started, or the start of a
    finished backfill). An unfinished backfill keeps its own window, so its
    marks stay true: going further back waits until it is done. None when
    that is nothing."""
    since = pulse_store.get("memory_since")
    to = since if isinstance(since, (int, float)) and not isinstance(since, bool) else now
    backfill = pulse_store.get("memory_backfill")
    if has_window(backfill):
        if not backfill.get("done"):
            return backfill["from"], backfill["to"]
        if covers_scope(pulse_store, backfill):
            to = backfill["from"]
    start = now - days * 86400.0
    return (start, to) if start < to else None


def estimate(
    sources: Sequence[tuple[str, Path, str]], window: tuple[float, float]
) -> dict[str, Any]:
    """Roughly what reading ``window`` costs: its chats, characters, chunks
    and tokens (the rows at about 4 characters a token, plus per chunk the
    instructions, the remembered items shown beside it, and the reply), and
    the profiles that couldn't be read."""
    chats = chars = chunks_ = 0
    unreadable = []
    for profile, home, exclude in sources:
        try:
            rows = hermes.chat_activity(
                home,
                exclude_chat=exclude,
                since=window[0],
                until=window[1],
                max_chars=_runtime.PER_MESSAGE,
            )
        except hermes.HermesUnreadable:
            if not profile:
                raise
            unreadable.append(profile)
            continue
        chats += len(rows)
        chars += sum(int(row["chars"] or 0) for row in rows)
        # A chunk never spans chats, and ends early at gaps and new days.
        chunks_ += sum(
            max(1, -(-int(row["chars"] or 0) // (_runtime.CHUNK_CHARS // 2))) for row in rows
        )
    tokens = chars // 4 + chunks_ * (
        len(_runtime.INSTRUCTIONS) // 4 + _runtime.MAX_CANDIDATES * 40 + _runtime.MAX_TOKENS
    )
    return {
        "chats": chats,
        "chars": chars,
        "chunks": chunks_,
        "tokens": tokens,
        "unreadable": unreadable,
    }


def describe(item: dict, zone: tzinfo) -> str:
    """One item for `pulse memory`: a deadline from the Shortcuts inbox
    with who its event is from and when it was logged, instead of when it
    was said."""
    where = f"[{item['profile']}] " if item["profile"] else ""
    due = f" (due {item['due']})" if item["due"] else ""
    yearly = pulse_dates.words(item.get("every_year"))
    due += f" (every year on {yearly})" if yearly else ""
    # The quote is from when the item was first said; a repeat moves only the last mention.
    first, latest = _local(item["valid_from"], zone), _local(item["mentioned_at"], zone)
    form = "%d %b" if latest.year == first.year else "%d %b %Y"
    said = first.strftime(form)
    if item.get("from_inbox"):
        sender = f"from {item['sender']}, " if item.get("sender") else ""
        again = f", again {latest.strftime(form)}" if latest.date() != first.date() else ""
        return f'#{item["id"]} {where}{item["text"]}{due}\n    "{item["evidence"]}" ({sender}logged {said}{again})'
    again = f", said again {latest.strftime(form)}" if latest.date() != first.date() else ""
    inferred = "" if item["explicit"] else ", inferred"
    asked = ", asked Pulse to bring it up" if item.get("asked") else ""
    return f'#{item["id"]} {where}{item["text"]}{due}\n    "{item["evidence"]}" ({said}{again}{inferred}{asked})'
