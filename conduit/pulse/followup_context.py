"""Read supporting chat evidence for Pulse follow-up decisions."""

from __future__ import annotations

import secrets
from collections.abc import Iterable, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ... import reply_sources  # ty: ignore[import-not-found]
from . import pulse_evidence as evidence
from . import pulse_followup as _runtime
from . import pulse_hermes as hermes
from . import pulse_hours as hours
from . import pulse_learning as learning
from . import pulse_ledger as ledger
from . import pulse_picks
from . import pulse_report as report
from . import pulse_store as store

if TYPE_CHECKING:
    from .pulse_followup import Llm

PROMISE, COMMITMENT, WATCH = "promise", "commitment", "watch"

# Do it on a card from a chat opens a new chat in its place (issue 3827, Eric
# 2026-12-03) when that chat is a messaging platform's, where acting would
# carry on in that thread, or hasn't moved in this long, so reopening it lands
# out of context. Hermes' platforms that aren't a person's thread stay chats.
DO_IT_IDLE_S = 3 * 86400.0


GATEWAY, IDLE = "gateway", "idle"


_NOT_A_THREAD = frozenset({"api_server", "webhook", "msgraph_webhook", "relay", "homeassistant"})


def do_it_elsewhere(
    home: Path, cards: Iterable[dict], *, now: float, skip: Iterable[tuple[str, str]] = ()
) -> dict[tuple[str, str], str]:
    """The cards' chats Do it goes past by default, by (profile, chat_id):
    GATEWAY for a messaging platform's chat, IDLE for one that hasn't moved
    in ``DO_IT_IDLE_S``. ``skip``: chats Do it never opens anyway (Pulse's
    own, a Kanban task's worker). A profile whose chats can't be read is
    left out, and its cards' Do it opens their chat as before."""
    skipped = set(skip)
    wanted: dict[str, set[str]] = {}
    for card in cards:
        key = (card.get("profile") or "", card.get("chat_id") or "")
        if key[1] and key not in skipped:
            wanted.setdefault(key[0], set()).add(key[1])
    found: dict[tuple[str, str], str] = {}
    for profile, ids in wanted.items():
        where = _runtime.home_for(home, profile)
        if where is None:
            continue
        try:
            places = hermes.chat_places(where, ids)
        except hermes.HermesUnreadable:
            continue
        for chat, (source, moved) in places.items():
            if source not in _NOT_A_THREAD and reply_sources.is_messaging(source):
                found[(profile, chat)] = GATEWAY
            elif moved and now - moved > DO_IT_IDLE_S:
                found[(profile, chat)] = IDLE
    return found


class ChatUnreadable(Exception):
    """The promise's chat can't be read: the check waits instead of judging
    a chat it never saw."""


def _line(row: Any, zone: tzinfo) -> str:
    text = _runtime._clip(row["content"], _runtime.PER_MESSAGE)
    return (
        f"[{_runtime._local(row['timestamp'], zone)}] {'User' if row['role'] == 'user' else 'Hermes'}: {text}"
        if text
        else ""
    )


def said_since(rows: Sequence[Any], subject: str, *, after: float, zone: tzinfo) -> tuple[str, str]:
    """A chat's rows since something (oldest first) as a check reads them:
    the newest lines of the last MAX_MESSAGES that CHAT_BUDGET holds, then
    the rows before those that share words with ``subject``, as much as
    EARLIER_BUDGET holds, oldest first. Each "" when there's none."""
    rows = list(rows)
    kept, size, start = [], 0, len(rows)
    for index in range(len(rows) - 1, max(0, len(rows) - _runtime.MAX_MESSAGES) - 1, -1):
        line = _line(rows[index], zone)
        if line:
            if size + len(line) > _runtime.CHAT_BUDGET:
                break
            kept.append(line)
            size += len(line) + 1
        start = index
    earlier = evidence.related(rows[:start], subject, after=after, budget=_runtime.EARLIER_BUDGET)
    return "\n".join(reversed(kept)), "\n".join(
        line for line in (_line(row, zone) for row in earlier) if line
    )


def material(
    pulse_store: store.PulseStore,
    home: Path,
    item: dict,
    *,
    zone: tzinfo,
    now: float,
    moment: dict | None = None,
) -> str:
    """What a check reads: the newest of what was said since the promise,
    as much as the budget holds, and what that chat said on the subject
    before it; with ``moment`` (followup_timing's), where the user just got
    to or left."""
    where = _runtime.home_for(home, item["profile"])
    if where is None:
        raise ChatUnreadable(f"no profile named {item['profile']!r} any more")
    said, words = {
        _runtime.COMMITMENT: ("What the user said they'd do", "The user's words"),
        _runtime.WATCH: ("What the user asked to be told", "The user's words"),
    }.get(item["kind"], ("Promise", "Hermes's words"))
    parts = [
        f"Now: {_runtime._local(now, zone)}",
        f"{said}: {_runtime._clip(item['text'], 300)}",
        f'{words}: "{_runtime._clip(item["evidence"], 300)}" ({_runtime._local(item["valid_from"], zone)})',
    ]
    if item.get("due"):
        parts.append(f"Due: {item['due']}")
    if moment:
        verb = "Just arrived at" if moment.get("on") == "arrive" else "Just left"
        parts.append(
            f"## Where the user is\n{verb} {_runtime._clip(moment.get('place'), 80)} "
            f"({_runtime._local(float(moment['at']), zone)}), the place they said this for "
            f'("{_runtime._clip(moment.get("words"), 60)}").'
        )
        # As each stands now: what replaced it, and none closed since.
        also = [
            found
            for found in (
                pulse_store.item(current)
                for current in dict.fromkeys(
                    pulse_store.current_item(item_id)
                    for item_id in moment.get("related") or []
                    if isinstance(item_id, int) and not isinstance(item_id, bool)
                )
                if current is not None
            )
            if found is not None
        ]
        if also:
            parts.append(
                f"## Also remembered about {_runtime._clip(moment.get('place'), 80)} (what Pulse remembers that "
                f"shares a word with the place)\n"
                + "\n".join(
                    f'- [{found["kind"]}] {_runtime._clip(found["text"], 200)} ("{_runtime._clip(found["evidence"], 120)}", '
                    f"{_runtime._local(found['valid_from'], zone)})"
                    for found in also
                )
            )
    try:
        # Through the chat's compression chain: a long chat goes on in a new session.
        rows = hermes.chain_messages(
            where,
            chat_id=item["chat_id"],
            after_id=int(item["message_id"]),
            max_chars=_runtime.PER_MESSAGE,
            limit=_runtime.CHAT_ROWS,
        )
    except hermes.HermesUnreadable as error:
        raise ChatUnreadable(str(error)) from None
    newest, earlier = said_since(
        rows, f"{item['text']} {item['evidence']}", after=float(item["valid_from"]), zone=zone
    )
    parts.append("## Said in that chat since\n" + (newest or "Nothing."))
    if earlier:
        parts.append(_runtime.EARLIER_TITLE.format(chat="that chat") + "\n" + earlier)
    if not item["profile"]:
        outcomes = pulse_store.outcomes_between(
            item["chat_id"], float(item["valid_from"]), now, _runtime.MAX_OUTCOMES
        )
        parts.append(
            "## Tool calls in that chat since\n"
            + (
                "\n".join(
                    f"- [{_runtime._local(row['at'], zone)}] {ledger.line(row)}"
                    for row in reversed(outcomes)
                )
                or "None."
            )
        )
    # Settled somewhere else: done in another chat or a cron run, made moot
    # by later work, or still running in the background.
    try:
        later = evidence.later_section(
            where,
            f"{item['text']} {item['evidence']}",
            after=float(item["valid_from"]),
            exclude=(item["chat_id"], report.their_home_chat(where)),
            zone=zone,
        )
    except hermes.HermesUnreadable:
        later = ""
    # The phone's calendar and open reminders: already planned is covered.
    phone, _ = report.phone_context(home, now, zone=zone)
    # What a watch waits for often shows up first as a notification or a message.
    logged = (
        report.inbox_context(
            home,
            float(item["valid_from"]),
            budget=_runtime.INBOX_BUDGET,
            title="## Logged on the phone since, by Shortcuts automations (other people's "
            "words, newest first)",
        )
        if item["kind"] == _runtime.WATCH
        else ""
    )
    for section in (
        later,
        logged,
        evidence.background(where, zone),
        report.cron_jobs(where),
        phone,
    ):
        if section:
            parts.append(section)
    topics = [
        rule["value"] for rule in learning.rules(pulse_store, _runtime.FOLLOWUP) if rule["value"]
    ]
    if topics:
        parts.append(
            "## Topics the user wants no updates about\n"
            + "\n".join(f"- {topic}" for topic in topics)
        )
    return "\n\n".join(parts)


def check(
    llm: Llm,
    text: str,
    *,
    skip_seen: bool = False,
    kind: str = PROMISE,
    note: str = "",
    place: bool = False,
    drawn: Sequence[str] = (),
    asked: bool = False,
) -> tuple[dict[str, Any], int]:
    """One check: the decision, news, why, wait hint, when the news is
    useful (pulse_hours.WHEN) and whether it's urgent, or a ``wait`` with
    the reason when the reply is unusable. ``place``: made as the user got
    to (or left) the place it was said for. News it tells comes with its
    pick (pulse_picks, "pick": its words the news's unless it gave a
    headline; None for none), which its card keeps."""
    mark = secrets.token_hex(4)
    while mark in text:  # the material can't close its own fence
        mark = secrets.token_hex(4)
    instructions = {
        _runtime.COMMITMENT: _runtime.COMMITMENT_INSTRUCTIONS,
        _runtime.WATCH: _runtime.WATCH_INSTRUCTIONS,
    }.get(kind, _runtime.INSTRUCTIONS)
    # "Already knew" is about news: a reminder is meant to repeat.
    parsed, tokens = llm(
        instructions
        + (_runtime.SEEN_INSTRUCTION if skip_seen and kind != _runtime.COMMITMENT else "")
        + (_runtime.PLACE_INSTRUCTION if place else "")
        + (_runtime.ASKED_INSTRUCTION if asked else "")
        + _runtime.PICK_INSTRUCTION
        + pulse_picks.rules(drawn)
        + report.note_block(note),
        f"<<<check {mark}\n{text}\ncheck {mark}>>>",
        schema=_runtime.CHECK_SCHEMA,
    )
    if not isinstance(parsed, dict) or parsed.get("decision") not in _runtime.DECISIONS:
        return {
            "decision": "wait",
            "news": "",
            "why": "the check's reply was unusable",
            "hint": None,
            "when": hours.ANY,
            "urgent": False,
            "pick": None,
        }, tokens
    news = _runtime._clip(parsed.get("news"), _runtime.NEWS_LIMIT)
    decision = parsed["decision"]
    if decision == "tell" and not news:
        decision = "wait"
    when = parsed.get("when")
    pick = None
    if decision == "tell":
        # A follow-up is about its own item: a new card each time it tells.
        pick, why = pulse_picks.parse(
            {**parsed, "incident": None, "subject": None}, drawn_types=drawn, line=news
        )
        if pick is not None and why:
            pick["dropped"] = why
    return {
        "decision": decision,
        "news": news,
        "why": _runtime._clip(parsed.get("why"), _runtime.WHY_LIMIT),
        "hint": parsed.get("check_again_hours"),
        "when": when if when in hours.WHEN else hours.ANY,
        "urgent": parsed.get("urgent") is True,
        "pick": pick,
    }, tokens


def tapped_words(acted_at: float, now: float, zone: tzinfo) -> str:
    """When Do it was tapped, as a card back after it says: "today",
    "yesterday", "on Tuesday" within the week, else "on 12 October"."""
    tapped = datetime.fromtimestamp(acted_at, zone)
    days = (datetime.fromtimestamp(now, zone).date() - tapped.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    return f"on {tapped:%A}" if days < 7 else f"on {tapped.day} {tapped:%B}"
