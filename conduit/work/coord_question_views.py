"""Render questions in conversation notes and the Work panel."""

from __future__ import annotations

import json
import time
from collections.abc import Callable

from . import work_store
from .coord_board import BOARD_AGE_S
from .coord_proposals import free_answer
from .coord_questions import open_questions
from .coord_text import PROPOSAL_CHARS, PROPOSALS_SHOWN, _short

# A chat's own questions in its turns, so it records an answer the user gives
# there, typed or said on a call in it (the Bot Chat has its on its board).
ASKED_HERE_HEAD = "Your questions in this chat that still wait on the user (work_propose), on their Needs you list:"
ASKED_HERE_RULE = (
    "When the user answers one here, typed or said on a call, or tells you what to do about it, "
    'record it in this turn with work_propose {"id": "P1", "answer": ...}: one of its choices, '
    "approved or declined for a yes or no, or their own words for one with neither. Then act on "
    "it. Until it's recorded or withdrawn it stays on their list. Don't ask one again unless "
    "something new came up, and withdraw one that no longer needs an answer."
)


# Every open question in a spoken turn's note (a call's, CarPlay's, the
# Watch's, a call's job), whichever chat asked: the user hears them and
# answers by voice, and the answer goes to the chat that asked.
ASKED_SPOKEN_HEAD = "Questions you asked the user that still wait on their answer (work_propose), on their Needs you list:"
ASKED_SPOKEN_RULE = (
    "Say them when the user asks what waits on them, or when one bears on what they ask; read the "
    "choices out. When they answer one, record it with work_propose "
    '{"id": "P1", "answer": ...}: one of its choices, approved or declined for a yes or no, or their '
    "own words for one with neither. One another chat asked goes to that chat, which acts on it. "
    "When they say one doesn't matter any more, withdraw it rather than record an answer."
)


# The asked notes' size: they ride with the Bot Chat's digest (NOTE_CHARS)
# under Hermes' 10,000-character hook context, past which it keeps a preview.
ASKED_CHARS = 2400
ASKED_BOT_CHAT_CHARS = 1200
CHAT_TITLE_CHARS = 80
ASKED_MORE = "- And {count} more waiting: say so when the user asks."
# A first question too long to keep its choices: its shortest wording kept,
# else a cut line that says where the rest is.
ASKED_MIN_TEXT = 40
ASKED_MIN_TITLE = 24
ASKED_CUT = " (cut to fit: the whole question and its choices are on the user's Needs you list)"


def asked_spoken_note(
    rows: list[dict],
    ago: Callable[[float], str],
    chat_titles: dict[str, str],
    budget: int = ASKED_CHARS,
) -> str:
    """The note listing every open question (``rows``) for a spoken turn,
    each with the chat that asked when it isn't the Bot Chat, in at most
    ``budget`` characters: past that, how many more wait."""
    return _asked_lines(rows, ago, chat_titles, ASKED_SPOKEN_HEAD, ASKED_SPOKEN_RULE, budget)


def asked_here_note(rows: list[dict], ago: Callable[[float], str]) -> str:
    """The note listing a chat's open questions (``rows``, its own)."""
    return _asked_lines(rows, ago, None, ASKED_HERE_HEAD, ASKED_HERE_RULE, ASKED_CHARS)


def _asked_lines(
    rows: list[dict],
    ago: Callable[[float], str],
    chat_titles: dict[str, str] | None,
    head: str,
    rule: str,
    budget: int,
) -> str:
    lines: list[str] = []
    room = budget - len(head) - len(rule) - len(ASKED_MORE) - 8
    for index, row in enumerate(rows):
        choices = work_store.proposal_choices(row)
        tail = ("» Choices: «" + "», «".join(choices)) if choices else ""
        ahead = (
            f" You're going ahead with «{row.get('recommended') or 'it'}» meanwhile."
            if row.get("going_ahead")
            else f" You recommended «{row['recommended']}»."
            if row.get("recommended")
            else ""
        )

        def line_of(text_chars: int, title_chars: int, row=row, tail=tail, ahead=ahead) -> str:
            where = ""
            if chat_titles is not None:
                where = (
                    f" in the chat «{_short(chat_titles.get(row['chat']), title_chars) or 'untitled'}»"
                    if row.get("chat")
                    else " in your Bot Chat"
                )
            return (
                f"- {row['id']}, asked {ago(row['created_at'])}{where}: "
                f"«{_short(row['text'], text_chars)}{tail}».{ahead}"
            )

        line = line_of(PROPOSAL_CHARS, CHAT_TITLE_CHARS)
        if not lines and len(line) + 1 > room:
            # The first is heard, cut to the room: the question's words and
            # the chat's title give way first, so its choices and closing
            # quote stay (#980); past that, the line says where the rest is.
            for text_chars, title_chars in (
                (PROPOSAL_CHARS, CHAT_TITLE_CHARS),
                (ASKED_MIN_TEXT, ASKED_MIN_TITLE),
            ):
                keep = len(_short(row["text"], text_chars)) - (
                    len(line_of(text_chars, title_chars)) + 1 - room
                )
                if keep >= ASKED_MIN_TEXT:
                    line = line_of(keep, title_chars)
                    break
            else:
                line = (
                    _short(
                        line_of(ASKED_MIN_TEXT, ASKED_MIN_TITLE), max(room - 1 - len(ASKED_CUT), 1)
                    )
                    + ASKED_CUT
                )
        if len(line) + 1 > room:
            lines.append(ASKED_MORE.format(count=len(rows) - index))
            break
        room -= len(line) + 1
        lines.append(line)
    return "\n".join([head, *lines, rule])


APP_ITEMS = 30
APP_ANSWERS = {"approve": "approved", "decline": "declined"}
APP_PICK = "answer"
# Any open question can be dismissed: taken off the list with no answer
# (issue 3105). Older apps read only the actions they know.
APP_DISMISS = "dismiss"
APP_WHY_ITEMS = 5
APP_WHY_BEFORE_S = 1800.0
_FAILED = ("lost", "refused", "expired", "dropped")


def question_card(row: dict, titles: dict[str, str] | None = None) -> dict:
    """A question as Conduit draws its card, on the Work panel and in the
    Needs you list: ``actions`` are how the user answers an open one
    (Approve and Decline, or ``answer`` with one of its ``choices``), and
    ``chat`` the chat that asked when it isn't the Bot Chat."""
    refs = work_store.proposal_refs(row)
    titles = titles or {}
    choices = work_store.proposal_choices(row)
    actions = (
        ([APP_PICK] if choices or free_answer(row) else list(APP_ANSWERS)) + [APP_DISMISS]
        if row["status"] == "open"
        else []
    )
    # Older apps read ref and title: the first workstream, and every title.
    return {
        "id": row["id"],
        "kind": "proposal",
        "ref": row["ref"],
        "refs": refs,
        "title": " · ".join(title for title in (titles.get(ref, "") for ref in refs) if title),
        "at": row["created_at"],
        "text": row["text"],
        "status": row["status"],
        "answer": row["answer"],
        "answered_at": row["answered_at"],
        "why": [],
        "actions": actions,
        "choices": choices,
        "recommended": row.get("recommended") or "",
        "going_ahead": bool(row.get("going_ahead")),
        "chat": row.get("chat") or "",
        "source": row.get("source") or "",
    }


def app_items(
    store: work_store.Store, titles: dict[str, str] | None = None, asked: list[dict] | None = None
) -> list[dict]:
    """What the Bot Chat did to keep the work in step over the last day,
    newest first, for the Work panel: what the watch flagged, what the Bot
    Chat sent from turns it started itself (with how far each got) and what
    it asked the user. Each has its ``why``: the ledger lines behind it,
    with who said each. A flag's are the lines the watch read; a send's are
    what the board had in the half hour before it, which is what the Bot
    Chat could see, not a record of what it weighed. ``asked`` is
    ``open_questions(store)`` when the caller has read it already.
    ``titles`` defaults to the titles of the work the items cite, read
    for those refs only (notifier issue 822)."""
    now = time.time()
    since = now - BOARD_AGE_S
    known = store.ledger(
        since=since - APP_WHY_BEFORE_S,
        kinds=("found", "assumes", "changed", "user", "ended", "flag"),
        limit=400,
    )
    by_id = {event["id"]: event for event in known}
    listed = store.ledger(since=since, kinds=("flag", "sent"), limit=200)
    # Every open question is listed, past both limits: each is counted as
    # needing the user (counts.questions), so each has its card to answer on.
    if asked is None:
        asked = open_questions(store)  # one about resolved work is off the list
    # The answered ones have their own dozen, the latest answered: one asked
    # long ago and answered just now is among them.
    answered = store.proposals_answered(since=since, limit=PROPOSALS_SHOWN)
    if titles is None:
        titles = store.titles(
            [event["ref"] for event in known + listed]
            + [ref for row in asked + answered for ref in work_store.proposal_refs(row)]
        )

    def line(event: dict) -> dict:
        return {
            "ref": event["ref"],
            "title": titles.get(event["ref"], ""),
            "kind": event["kind"],
            "text": event["text"],
            "at": event["at"],
        }

    items: list[dict] = []
    states = store.outbox_states_of(
        [
            event["source"].split(":")[1]
            for event in listed
            if event["kind"] == "sent" and event["source"].count(":") >= 2
        ]
    )
    for event in listed:
        item = {
            "id": f"E{event['id']}",
            "kind": event["kind"],
            "ref": event["ref"],
            "title": titles.get(event["ref"], ""),
            "at": event["at"],
            "text": event["text"],
        }
        if event["kind"] == "flag":
            try:
                detail = json.loads(event["detail"] or "{}")
            except ValueError:
                detail = {}
            read = [
                int(part)
                for part in event["source"].partition("events:")[2].split(",")
                if part.isdigit()
            ]
            item.update(
                {
                    "with": [str(ref) for ref in detail.get("with") or []],
                    "woke": bool(detail.get("woke")),
                    "why": [line(by_id[number]) for number in read if number in by_id],
                }
            )
        else:
            parts = event["source"].split(":")
            if len(parts) < 3 or parts[0] != "outbox" or parts[2] != "own":
                continue  # sent in a turn the user started: theirs, not coordination
            state = states.get(parts[1]) or {}
            before = [
                known_event
                for known_event in known
                if event["at"] - APP_WHY_BEFORE_S <= known_event["at"] <= event["at"]
            ]
            item.update(
                {
                    "how": event["detail"],
                    "state": (
                        "delivered"
                        if state.get("delivered_at")
                        else "not_arrived"
                        if state.get("outcome") in _FAILED
                        else "waiting"
                    ),
                    "why": [line(known_event) for known_event in before[-APP_WHY_ITEMS:]],
                }
            )
        items.append(item)
    cards = []
    for row in asked + answered:
        cards.append(question_card(row, titles))
    # The questions keep their places whatever else the day brought: one the
    # user just answered is older than the flags and sends since it was asked.
    items = sorted(items, key=lambda item: -item["at"])[
        : max(PROPOSALS_SHOWN, APP_ITEMS - len(cards))
    ]
    return sorted(cards + items, key=lambda item: -item["at"])
