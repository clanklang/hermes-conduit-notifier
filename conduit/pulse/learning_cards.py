"""Create and render Pulse cards used for feedback."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ... import compaction_skip  # ty: ignore[import-not-found]
from . import pulse_dates as dates
from . import pulse_learning as _runtime
from . import pulse_picks as picks
from . import pulse_prefs as prefs
from . import pulse_store as store


def add_card(
    pulse_store: store.PulseStore,
    *,
    kind: str,
    item: dict,
    level_name: str,
    news: str,
    why: str,
    chat_title: str,
    now: float,
    learned: dict | None = None,
    place: str = "",
    band: str = "",
    looked: Sequence[str] = (),
    pick: dict | None = None,
) -> int:
    """The item's card for this news; the one already there when a crash
    came between making it and closing the item. ``learned``: the biggest
    part learning played in bringing it up (pulse_prefs' Learned.factor),
    for its Why?; ``place`` and ``band``: where it came from and how soon
    it was due as it came up, which its signals carry; ``looked``: what the
    turn that told it looked up (pulse_tools labels), for its Why? too.
    ``pick``: the news's pick (pulse_picks), which the card keeps for the
    app to draw; its subject is the item."""
    existing = pulse_store.card_for(kind, item["id"], news)
    if existing is not None:
        return existing
    return pulse_store.add_card(
        {
            "kind": kind,
            "item_id": item["id"],
            "level": level_name,
            "title": _runtime._clip(item["text"], 300),
            "quote": _runtime._clip(item["evidence"], 300),
            "news": news,
            "why": why,
            "profile": item["profile"],
            "chat_id": item["chat_id"],
            "chat_title": _runtime._clip(chat_title, 120),
            "message_id": item["message_id"],
            "created_at": now,
            "learned": factor_json(learned),
            "place": place,
            "band": band,
            "looked": looked_json(looked),
            "look": picks.dumps(pick),
            "subject": f"item:{item['id']}",
        }
    )


def looked_json(looked: Sequence[str]) -> str:
    """What a Pulse turn looked up, as a card keeps it: JSON, "" for nothing."""
    return json.dumps(list(dict.fromkeys(looked))) if looked else ""


def factor_json(factor: Any) -> str:
    """A factor (pulse_prefs' Learned.factor) as a card or candidate keeps
    it: JSON, "" for none."""
    if isinstance(factor, str):
        return factor
    return json.dumps(factor, sort_keys=True) if isinstance(factor, dict) and factor else ""


def factor_entry(factor: Any) -> dict | None:
    """A kept factor as the app reads it: {"scope", "value", "effect",
    "useful", "votes"}, or None."""
    try:
        found = json.loads(factor) if isinstance(factor, str) and factor else factor
    except ValueError:
        return None
    if not isinstance(found, dict) or found.get("scope") not in ("all", *prefs.FEATURES):
        return None
    return {key: found.get(key) for key in ("scope", "value", "effect", "useful", "votes")}


# A report or brief as it reached the Pulse chat, on the Pulse screen too.
TURN_KINDS = ("report", "brief")


TURN_NEWS_LIMIT = 6000


def add_turn_card(
    pulse_store: store.PulseStore,
    *,
    kind: str,
    chat_id: str,
    chat_title: str,
    turn: Any,
    level_name: str,
    why: str,
    now: float,
    brief: str = "",
    looked: Sequence[str] = (),
    look: dict | None = None,
) -> int | None:
    """The card for a delivered report or brief turn (``turn`` is its
    pulse_hermes.TurnRows), once: the one already there for that reply.
    ``brief``: a brief's attempt item id, which its held cards carry too.
    ``looked``: what the turn looked up (pulse_tools labels). ``look``: a
    brief's parts (pulse_brief.look) for apps that lay it out."""
    if (
        kind not in TURN_KINDS
        or not turn.reply
        or turn.reply_id is None
        or empty_turn(kind, turn.reply)
    ):
        return None
    existing = pulse_store.card_for_message(kind, turn.session_id, turn.reply_id)
    if existing is not None:
        return existing
    news = turn.reply.strip()  # its lines and lists kept, unlike a follow-up's one-line news
    if len(news) > TURN_NEWS_LIMIT:
        news = news[: TURN_NEWS_LIMIT - 1] + "…"
    return pulse_store.add_card(
        {
            "kind": kind,
            "item_id": None,
            "level": level_name,
            "news": news,
            "why": why,
            "chat_id": turn.session_id or chat_id,
            "chat_title": _runtime._clip(chat_title, 120),
            "message_id": turn.reply_id,
            "brief": brief,
            "created_at": now,
            "looked": looked_json(looked),
            "look": picks.dumps(look),
        }
    )


# A report item's line starts with its number ("1. [kind] ..."); a report
# that says it has nothing (pulse_report.REPORT_TEXT's words) and has no item
# brought nothing up.
_REPORT_ITEM = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?\d+[.)]", re.MULTILINE)


_REPORT_NOTHING = re.compile(r"nothing worth bringing up", re.IGNORECASE)


def empty_turn(kind: str, reply: str | None) -> bool:
    """A report that brought nothing up: no card, it would only crowd the
    ones that did. Nor does Hermes' status line for a turn its compaction
    ended before the model ran, a report's or a brief's (compaction_skip)."""
    if compaction_skip.notice((reply or "").strip()):
        return True
    return (
        kind == "report"
        and bool(_REPORT_NOTHING.search(reply or ""))
        and not _REPORT_ITEM.search(reply or "")
    )


def drop_empty_turns(pulse_store: store.PulseStore) -> int:
    """Takes away the cards of reports that brought nothing up, and any card
    whose words were only Hermes' status line for a turn its compaction
    ended (a report's, a brief's, a held pick's moment; made before those
    stopped getting one)."""
    return pulse_store.drop_cards(
        [card["id"] for card in pulse_store.turn_cards() if empty_turn(card["kind"], card["news"])]
    )


# One item of a report, as its own card (the report's lines, split).
NOTICED = store.NOTICED


NOTICED_NEWS_LIMIT = 1200


def add_noticed_cards(
    pulse_store: store.PulseStore,
    *,
    turn: Any,
    lines: list[tuple[str, str, int | None]],
    chat_id: str,
    chat_title: str,
    shown: Mapping[int, str],
    kinds: tuple[str, ...],
    item_chat_title: Callable[[dict], str],
    now: float,
    attempt: str = "",
    marks: tuple[str, ...] = (),
    keep: int = 50,
    links: Sequence[int] = (),
    found_in: Sequence[tuple[str, str]] = (),
    whys: Sequence[str] = (),
    levels: Sequence[str] = (),
    factors: Sequence[str] = (),
    attrs: Sequence[tuple[str, str]] = (),
    looked: Sequence[str] = (),
    looks: Sequence[str] = (),
    subjects: Sequence[str] = (),
    closing: Sequence[int] = (),
) -> list[int]:
    """A delivered report's items (its candidate list's picks, as
    pulse_candidates.lines gives them) as cards, one each, all
    at once, marked as ``add_cards`` marks them. An item drawn from a
    remembered thing (its "#n", shown in the report; what replaced it since,
    if anything) points at the chat that thing came from; one the report
    found in a chat (``found_in``: each line's profile and chat, "" for none)
    points at that chat; the rest point at the report in the Pulse chat.
    Done and Do it work on all of them (``action_card``). ``whys``: each
    line's reason (why now, where it came from), the card's Why?; a report
    written without a candidate list has none. ``levels``: how loudly each
    came up (pulse_candidates.levels: push, screen or brief); "screen" for
    one without. ``factors``: the biggest part learning played in each
    (pulse_candidates.factors), for its Why?; ``attrs``: each one's place
    and band as it came up (pulse_candidates.card_attrs), which its signals
    carry. ``shown``: the remembered items the report showed, each with
    the kind it showed. A line's kind, if one of ``kinds``, is its card's
    topic, but deadline only for a line naming a deadline the report showed,
    as for a rating typed after it (pulse_report.ratings_after): a line the
    report found, or one naming something else Pulse remembers, gets "other"
    (pulse_dates.DEADLINE: a model's finds never make one). ``looked``: what
    the turn looked up first (pulse_tools labels), on every card, for Why?.
    ``item_chat_title`` gives a chat's title from its profile and chat_id.
    ``looks``: each line's pick (pulse_picks, JSON; "" for none) and
    ``subjects`` its subject: the card keeps both, its news is the pick's
    words, and a pick that updates or closes an open card by its id does
    that instead of adding one (in the same write). ``closing``: cards the
    report's list closes besides, by picks that didn't come up."""
    rows, row_links, updates, counted = [], [], [], []
    # Every close first: a new incident about a card this report closes isn't
    # held by it, whichever comes first in the report.
    closes = picks.closed_in(
        pulse_store,
        [
            (
                picks.loads(looks[n]) if n < len(looks) else None,
                subjects[n] if n < len(subjects) else "",
            )
            for n in range(len(lines))
        ],
        now,
    )
    closes += [target for target in closing if target not in closes]
    for n, (kind, text, ref) in enumerate(lines):
        current = pulse_store.current_item(ref) if ref is not None and ref in shown else None
        item = pulse_store.item(current) if current is not None else None
        profile, found = found_in[n] if n < len(found_in) else ("", "")
        level_name = (
            levels[n] if n < len(levels) and levels[n] in ("push", "screen", "brief") else "screen"
        )
        topic = kind if kind in kinds else "other"
        if topic == dates.DEADLINE and (ref is None or shown.get(ref) != dates.DEADLINE):
            topic = "other"
        row: dict[str, Any] = {
            "kind": NOTICED,
            "level": level_name,
            "topic": topic,
            "news": _runtime._clip(text, NOTICED_NEWS_LIMIT),
            "why": whys[n] if n < len(whys) else "",
            "created_at": now,
            "learned": factor_json(factors[n]) if n < len(factors) else "",
            "looked": looked_json(looked),
        }
        if n < len(attrs):
            row["place"], row["band"] = attrs[n]
        if item is not None:
            row.update(
                item_id=item["id"],
                title=_runtime._clip(item["text"], 300),
                quote=_runtime._clip(item["evidence"], 300),
                profile=item["profile"],
                chat_id=item["chat_id"],
                message_id=item["message_id"],
                chat_title=_runtime._clip(item_chat_title(item), 120),
            )
        elif found:
            row.update(
                item_id=None,
                title=_runtime._clip(text, 300),
                profile=profile,
                chat_id=found,
                chat_title=_runtime._clip(
                    item_chat_title({"profile": profile, "chat_id": found}), 120
                ),
            )
        else:
            row.update(
                item_id=None,
                title=_runtime._clip(text, 300),
                chat_id=turn.session_id or chat_id,
                message_id=turn.reply_id,
                chat_title=_runtime._clip(chat_title, 120),
            )
        pick = picks.loads(looks[n]) if n < len(looks) else None
        subject = subjects[n] if n < len(subjects) else ""
        link = links[n] if n < len(links) else None
        if pick is None and looks:
            counted.append("plain:no_pick")  # it came up with no pick behind it
        if pick is not None:
            row.update(
                look=picks.dumps(pick),
                subject=subject,
                news=_runtime._clip(picks.news(pick), NOTICED_NEWS_LIMIT),
            )
            action, target, why = picks.resolve(pulse_store, pick, subject, now, closes)
            counted += [f"shape:{pick.get('shape')}"] + (
                [f"plain:{pick['dropped']}"] if pick.get("dropped") else []
            )
            if why:
                # Named as decide counts them (pulse_candidates.decide).
                counted.append(
                    "held_open_subject"
                    if why == picks.HOLD
                    else f"dropped:{why}"
                    if action == picks.DROP
                    else f"{action}:{why}"
                )
            if action == picks.CLOSE and target is not None:
                counted.append("close")
                continue
            if action == picks.DROP:
                continue
            if action == picks.UPDATE and target is not None:
                card = pulse_store.card(target)
                if card is not None:
                    # A second update to the same card in this report builds
                    # on the first (its run history kept), in its place.
                    earlier = next((n for n, (t, _) in enumerate(updates) if t == target), None)
                    if earlier is not None:
                        card = {
                            **card,
                            "look": updates[earlier][1]["look"],
                            "subject": updates[earlier][1].get("subject")
                            or card.get("subject")
                            or "",
                        }
                    update = (
                        target,
                        {**picks.updated_card(card, pick, subject), "fallback": row, "link": link},
                    )
                    if (
                        earlier is not None
                        and "subject" in updates[earlier][1]
                        and "subject" not in update[1]
                    ):
                        update[1]["subject"] = updates[earlier][1]["subject"]
                    if earlier is not None:
                        updates[earlier] = update
                    else:
                        updates.append(update)
                    counted.append("update")
                    continue
        rows.append(row)
        row_links.append(link)
    ids = pulse_store.add_cards(
        rows,
        attempt=attempt,
        marks=marks,
        keep=keep,
        links=row_links if links else (),
        updates=updates,
        closes=closes,
        now=now,
    )
    # Counted once: a tick that finds the attempt already landed (another
    # process's) adds nothing and counts nothing; one whose picks all
    # dropped had nothing to add and still counts them.
    if ids or closes or not (rows or updates):
        picks.count(pulse_store, now, counted)
    return ids


def left_out_card(
    pulse_store: store.PulseStore,
    found: dict,
    *,
    kinds: tuple[str, ...],
    now: float,
    item_chat_title: Callable[[dict], str],
) -> dict[str, Any]:
    """The card for something a report left out that the user brought up
    (pulse_control.bring_up): a report card shown without a push, as
    ``add_noticed_cards`` makes one from ``found``, its journaled
    candidate, keeping its reason, the part learning played and how it came
    up. One from no chat points at none, so Do it starts a new chat."""
    kind = found["kind"]
    row: dict[str, Any] = {
        "kind": NOTICED,
        "level": "screen",
        "topic": kind if kind in kinds else "other",
        "news": _runtime._clip(found["text"], NOTICED_NEWS_LIMIT),
        "why": found["why"] or "",
        "created_at": now,
        "learned": found["factor"] or "",
        "place": found["place"] or "",
        "band": found["band"] or "",
    }
    current = pulse_store.current_item(found["item_id"]) if found["item_id"] is not None else None
    item = pulse_store.item(current) if current is not None else None
    if item is not None:
        row.update(
            item_id=item["id"],
            title=_runtime._clip(item["text"], 300),
            quote=_runtime._clip(item["evidence"], 300),
            profile=item["profile"],
            chat_id=item["chat_id"],
            message_id=item["message_id"],
            chat_title=_runtime._clip(item_chat_title(item), 120),
        )
    elif found["chat_id"]:
        row.update(
            item_id=None,
            title=_runtime._clip(found["text"], 300),
            profile=found["profile"],
            chat_id=found["chat_id"],
            chat_title=_runtime._clip(
                item_chat_title({"profile": found["profile"], "chat_id": found["chat_id"]}), 120
            ),
        )
    else:
        row.update(item_id=None, title=_runtime._clip(found["text"], 300))
    # Its subject, so the next report's hold sees it, and its pick, as the
    # report would have carded it (a new card: the incident it named may
    # have moved on since).
    row["subject"] = str(found.get("subject") or "")
    pick = picks.loads(found.get("pick"))
    if pick is not None:
        row.update(
            look=picks.dumps({**pick, "incident": {"card": "new"}}),
            news=_runtime._clip(picks.news(pick), NOTICED_NEWS_LIMIT),
        )
    return row


def card_entry(
    card: dict, done: dict | None = None, acted_at: float | None = None
) -> dict[str, Any]:
    """``done``: its done mark, as ``done_marks`` gives it. ``acted_at``:
    when Do it was last tapped on it, as ``acted_at`` gives it, or None: the
    app keeps a card tapped Do it on up, in progress, until it's done, put
    away or back (notifier issue 1234). ``learned``: the
    biggest part learning played in bringing it up (``factor_entry``), or
    None. ``back``: why it came back after a Do it that stalled
    (pulse_followup.UNSENT, NOT_DONE, or ""), and ``back_acted_at`` when
    that Do it was tapped, so the app can say so in its own language."""
    entry = {
        key: card[key]
        for key in (
            "id",
            "kind",
            "item_id",
            "level",
            "title",
            "quote",
            "news",
            "why",
            "profile",
            "chat_id",
            "chat_title",
            "message_id",
            "topic",
            "created_at",
            "seen_at",
            "briefed_at",
            "brief",
            "dismissed_at",
            "rest_until",
            "rating",
            "reason",
            "rated_at",
            "back",
            "back_acted_at",
        )
    }
    return {
        **entry,
        "done_at": done["done_at"] if done else None,
        "done_by": done["done_by"] if done else "",
        "acted_at": acted_at,
        "learned": factor_entry(card.get("learned")),
        "looked": store.looked_labels(card.get("looked")),
    }
