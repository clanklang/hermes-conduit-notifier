"""Choose remembered items and learn from report ratings."""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from datetime import tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import pulse_dates, pulse_memory
from . import pulse_evidence as evidence
from . import pulse_hermes as hermes
from . import pulse_report as _runtime
from . import pulse_store as store

if TYPE_CHECKING:
    from .pulse_report import Rating
from .report_context import profile_homes, their_home_chat

KIND_ORDER = ("promise", "commitment", "watch", "intention", "interest", "fact")


def _typed_ratings(pulse_store: store.PulseStore) -> list[dict]:
    """Ratings typed in the Pulse chat, but not of a report split into cards:
    its cards are where it's rated, so an item counts once."""
    split = pulse_store.get(store.SPLIT_REPORTS)
    split = {str(attempt) for attempt in split} if isinstance(split, list) else set()
    return [row for row in pulse_store.all_ratings() if str(row["attempt_id"]) not in split]


def rating_counts(pulse_store: store.PulseStore) -> dict[str, tuple[int, int]]:
    """Report kind -> (rated useful, rated not), over every rated report."""
    counts: dict[str, list[int]] = {}
    for row in _typed_ratings(pulse_store):
        for rating in ratings_from_json(row["ratings_json"]):
            pair = counts.setdefault(rating.kind, [0, 0])
            pair[0 if rating.useful else 1] += 1
    for card in pulse_store.rated_cards(store.NOTICED):  # a report item rated on its own card
        pair = counts.setdefault(card["topic"] or "other", [0, 0])
        pair[0 if card["rating"] == "up" else 1] += 1
    return {kind: (yes, no) for kind, (yes, no) in sorted(counts.items())}


def rated_not_useful(pulse_store: store.PulseStore) -> dict[int, float]:
    """Remembered items whose latest rating in a report was "no", and when
    that rating was read."""
    latest: dict[int, tuple[float, bool]] = {}
    for row in _typed_ratings(pulse_store):
        for rating in ratings_from_json(row["ratings_json"]):
            if (
                rating.memory is not None
                and row["updated_at"] >= latest.get(rating.memory, (-1.0, True))[0]
            ):
                latest[rating.memory] = (row["updated_at"], rating.useful)
    for card in pulse_store.rated_cards(store.NOTICED):
        at = card["rated_at"] or 0.0
        if card["item_id"] is not None and at >= latest.get(card["item_id"], (-1.0, True))[0]:
            latest[card["item_id"]] = (at, card["rating"] == "up")
    return {memory: at for memory, (at, useful) in latest.items() if not useful}


# How long a remembered thing whose card was swiped away ("Not now") with no
# time stays out of the report, unless it comes up in a chat again. With a
# time (later today, tomorrow, next week) it rests until then.
DISMISS_REST_S = 7 * 86400.0


# Why a remembered item rests out of the report (remembered_items).
RATED = "rated"


PUT_AWAY = "put away"


def remembered_items(
    pulse_store: store.PulseStore, now: float, leave_out: Collection[int] = ()
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Pulse memory's open items, dated ones soonest first, then by kind
    and how recently they came up, none of ``leave_out`` (the brief's, on
    cards already); and the ones resting, with why: rated "no" (RATED), or
    swiped away with Not now and resting still (PUT_AWAY), until the user
    brings one up again."""
    rated = rated_not_useful(pulse_store)
    # Swiped away lately: it rests a while, like a "no" that wears off.
    put_away = pulse_store.resting_items(now, DISMISS_REST_S)
    items, resting, leave_out = [], [], set(leave_out)
    # Not what memory's next run expires either.
    for item in pulse_store.open_items(
        limit=_runtime.MAX_REPORT_ITEMS * 3 + len(rated) + len(put_away) + len(leave_out),
        soonest=True,
        stale_before=now - pulse_memory.EXPIRE_S,
    ):
        why = (
            RATED
            if item["mentioned_at"] <= rated.get(item["id"], -1.0)
            else PUT_AWAY
            if item["mentioned_at"] <= put_away.get(item["id"], -1.0)
            else ""
        )
        if why:
            resting.append((item, why))
        elif item["id"] not in leave_out:
            items.append(item)
    order = {kind: n for n, kind in enumerate(KIND_ORDER)}
    items.sort(
        key=lambda item: (
            item["due_at"] is None,
            item["due_at"] or 0.0,
            order.get(item["kind"], len(order)),
            -item["mentioned_at"],
        )
    )
    return items[: _runtime.MAX_REPORT_ITEMS], resting[: _runtime.MAX_REPORT_ITEMS]


def remembered(pulse_store: store.PulseStore, zone: tzinfo, now: float) -> str:
    """The report's "What Pulse remembers" section (remembered_items)."""
    return remembered_lines(remembered_items(pulse_store, now)[0], zone)[0]


def remembered_lines(items: Sequence[dict], zone: tzinfo) -> tuple[str, list[dict]]:
    """The "What Pulse remembers" section for ``items``, and the items that fit in it."""
    lines, used, shown = [], 0, []
    for item in items:
        said = _runtime._local(item["valid_from"], zone)
        last = (
            f", last {_runtime._local(item['mentioned_at'], zone)}"
            if item["mentioned_at"] - item["valid_from"] > 3600
            else ""
        )
        where = f", profile {item['profile']}" if item["profile"] else ""
        due = f" (due {item['due']})" if item["due"] else ""
        yearly = pulse_dates.words(item.get("every_year"))
        due += f" (every year on {yearly})" if yearly else ""
        line = (
            f"#{item['id']} [{item['kind']}] {_runtime._clip(item['text'], 200)}{due} "
            f'({pulse_memory.said_where(item)} {said}{last}{where}): "{_runtime._clip(item["evidence"], 120)}"'
        )
        if used + len(line) > _runtime.ITEMS_BUDGET:
            break
        lines.append(line)
        shown.append(item)
        used += len(line) + 1
    if not lines:
        return "", []
    logged = " and what the phone logged" if any(item.get("from_inbox") for item in shown) else ""
    return (
        _runtime.REMEMBERED_TITLE
        + f" (open items it kept from the chats it has read{logged})\n"
        + "\n".join(lines),
        shown,
    )


def later_lines(home: Path, items: Sequence[dict], *, home_chat_id: str, zone: tzinfo) -> str:
    """For each promise, commitment, watch or intention in ``items``, the
    closest later row on the same subject in another chat or cron run of its
    profile, so the report can tell one done or moved past from one still
    open; "" when none has one. An item kept from a profile that is left out
    now is still followed there (`profile_homes`, not `read_homes`), as the
    follow-up checks follow it: leaving a profile out stops Pulse reading new
    things from it, and what it already holds stays (issue 3241)."""
    followed = [item for item in items if item["kind"] in _runtime.LATER_KINDS]
    if not followed:
        return ""
    homes = {"": (Path(home), home_chat_id)}
    if any(item["profile"] for item in followed):
        homes.update({name: (path, their_home_chat(path)) for name, path in profile_homes(home)})
    found_for: dict[int, Any] = {}
    for profile in dict.fromkeys(item["profile"] for item in followed):
        if profile not in homes:
            continue
        where, home_chat = homes[profile]
        theirs_items = [item for item in followed if item["profile"] == profile]
        try:
            rows = evidence.later_rows(
                where,
                after=min(float(item["valid_from"]) for item in theirs_items),
                exclude=(home_chat,),
            )
        except hermes.HermesUnreadable:
            continue
        for item in theirs_items:
            try:
                own = hermes.chain_ids(where, item["chat_id"]) if item["chat_id"] else set()
            except hermes.HermesUnreadable:
                continue
            found = evidence.closest(
                [row for row in rows if row["chat_id"] not in own],
                f"{item['text']} {item['evidence']}",
                after=float(item["valid_from"]),
            )
            if found is not None:
                found_for[item["id"]] = found
    out, used = [], 0
    for item in followed:  # in the remembered list's order
        if item["id"] not in found_for:
            continue
        line = f"#{item['id']}: " + _runtime._clip(
            evidence.lines([found_for[item["id"]]], zone)[0], _runtime.LATER_PER_ITEM
        )
        if used + len(line) > _runtime.LATER_BUDGET:
            continue
        out.append(line)
        used += len(line) + 1
    if not out:
        return ""
    return (
        "## Later on the same subject (the closest row in another chat or cron run after the item came up, "
        "matched by shared words)\n" + "\n".join(out)
    )


def ratings_section(pulse_store: store.PulseStore) -> str:
    counts = rating_counts(pulse_store)
    if not counts:
        return ""
    return "## How the user rated earlier reports\n" + "\n".join(
        f"- {kind}: {yes} useful, {no} not" for kind, (yes, no) in counts.items()
    )


def parse_ratings(
    text: str, items: dict[int, str], sources: dict[int, int] | None = None
) -> list[Rating]:
    """``1 yes, 2 no`` style ratings for items the report has. A number
    rated twice keeps its last rating."""
    found: dict[int, bool] = {}
    for number, verdict in _runtime._RATING.findall(text or ""):
        number = int(number)
        if number in items:
            found[number] = verdict.lower() in ("yes", "y", "👍")
    return [
        _runtime.Rating(n, items[n], useful, (sources or {}).get(n))
        for n, useful in sorted(found.items())
    ]


def ratings_after(
    home: Path, *, chat_id: str, tag: str, since: float, shown: dict[int, str] | None = None
) -> tuple[dict[int, str], list[Rating]]:
    """The delivered report's items, and the user's ratings in what they
    wrote after it in the home chat (up to the next Pulse turn). A rating
    names a remembered item only if the report showed that item: ``shown``
    (each one's kind) when given (a report made from a candidate list, its
    picks), else what the report message, as Hermes keeps it, listed (Pulse
    trims its own copy once delivered). Its kind is deadline only when the
    report showed the item it names as one, as for its card
    (pulse_learning.add_noticed_cards)."""
    turn = hermes.find_turn(home, chat_id=chat_id, tag=tag, since=since)
    if turn is None or not turn.reply:
        return {}, []
    kinds = _runtime.shown_kinds(turn.prompt) if shown is None else shown
    sources = _runtime.report_sources(turn.reply, set(kinds))
    items = _runtime.report_items(
        turn.reply, {n for n, item in sources.items() if kinds.get(item) == pulse_memory.DEADLINE}
    )
    if not items:
        return {}, []
    replies = hermes.user_text_after(home, session_id=turn.session_id, tag=tag)
    return items, parse_ratings("\n".join(replies), items, sources)


def ratings_json(ratings: list[Rating]) -> str:
    return json.dumps(
        [[r.item, r.kind, r.useful] + ([r.memory] if r.memory is not None else []) for r in ratings]
    )


def ratings_from_json(value: Any) -> list[Rating]:
    try:
        rows = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    ratings = []
    for row in rows if isinstance(rows, list) else []:
        try:  # a rating stored before reports named remembered items has three parts
            if 3 <= len(row) <= 4:
                ratings.append(
                    _runtime.Rating(
                        int(row[0]),
                        str(row[1]),
                        bool(row[2]),
                        int(row[3]) if len(row) > 3 else None,
                    )
                )
        except (TypeError, ValueError):
            continue  # one bad row drops only itself
    return ratings
