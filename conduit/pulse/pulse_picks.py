"""Pulse's picks: what each card says, as structured data the app draws.

Every model call that makes a Pulse card (the report's candidate list, the
look ahead, a follow-up's check, the morning brief) gives each thing it
brings up as one pick:

    {"line": "...", "detail": "...", "subject": "#41",
     "incident": {"card": "new"},
     "shape": "runs", "facts": {...}, "actions": [...]}

``line`` and ``detail`` are words for the user; the card's ``news`` is them
both, so an app from before looks (and every check on a card's words) reads
what it always did. ``shape`` and ``facts`` say how the app draws it: one of
SHAPES, its facts checked here, and a pick whose facts don't hold up draws
as "plain" (its words are never parsed for them). ``actions`` are the
card's buttons, from ACTIONS: nothing a button does runs before the user
sees the words (an "ask" leaves them in the chat's composer to edit).

A pick's subject is the thing it's about (a remembered item, a reminder, a
calendar entry, a scheduled job); its incident is this particular finding
about it: a new card, an update to an open card, or the close of one (Eric,
2026-11-09: the audit cron failing twice, recovering, then failing again
three days later is one card updated, then closed, then a new card).
Cards are named by their permanent id, "pc_<id>", never by where they sit
in a list.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, cast

from ... import card_schema  # ty: ignore[import-not-found]
from .pick_facts import _CALENDAR_SUBJECT as _CALENDAR_SUBJECT
from .pick_facts import _KEEPS_STEP as _KEEPS_STEP
from .pick_facts import _MEETING_LINK as _MEETING_LINK
from .pick_facts import _ONTO_CALENDAR as _ONTO_CALENDAR
from .pick_facts import _PLAIN_NUMBER as _PLAIN_NUMBER
from .pick_facts import _REMINDER as _REMINDER
from .pick_facts import CALENDAR_CARD_SUBJECT as CALENDAR_CARD_SUBJECT
from .pick_facts import FAILING_STATES as FAILING_STATES
from .pick_facts import JOB_SUBJECT as JOB_SUBJECT
from .pick_facts import JOIN as JOIN
from .pick_facts import REPEAT_SHARE as REPEAT_SHARE
from .pick_facts import SHORT_DETAIL as SHORT_DETAIL
from .pick_facts import _facts as _facts
from .pick_facts import _number as _number
from .pick_facts import _onto_calendar as _onto_calendar
from .pick_facts import _url as _url
from .pick_facts import calendar_event_id as calendar_event_id
from .pick_facts import calendar_look as calendar_look
from .pick_facts import from_calendar as from_calendar
from .pick_facts import meeting_link as meeting_link
from .pick_facts import off_calendar as off_calendar
from .pick_facts import unbacked_failing as unbacked_failing
from .pick_resolution import CARD_KINDS as CARD_KINDS
from .pick_resolution import DATE_SUBJECTS as DATE_SUBJECTS
from .pick_resolution import DROP as DROP
from .pick_resolution import DUE_AGAIN as DUE_AGAIN
from .pick_resolution import HOLD as HOLD
from .pick_resolution import HOLD_S as HOLD_S
from .pick_resolution import ITEM_SUBJECT as ITEM_SUBJECT
from .pick_resolution import OPEN_SUBJECT as OPEN_SUBJECT
from .pick_resolution import closed_in as closed_in
from .pick_resolution import resolve as resolve
from .pick_resolution import same_subject as same_subject
from .pick_resolution import updated_card as updated_card

PLAIN = "plain"
DRAWN = "drawn"
NUMBER = "number"
WAITING = "waiting"
FOUND = "found"
# Shapes a pick may take only once every Conduit that draws cards draws
# them (MORE_SHAPES_FEATURE, through drawn_types): an older app would
# show them as plain words, which is what Pulse leaves out (Eric,
# 2026-11-11: a number that changed, someone the user is waiting on, and
# what a watch found, for what fit no card type; three more at most).
GATED_SHAPES = (NUMBER, WAITING, FOUND)
SHAPES = ("date", "due", "runs", "promise", "status", "steps", NUMBER, WAITING, FOUND, DRAWN, PLAIN)
# The morning brief's own look (pulse_brief.look): made in code from its
# reply, never a shape the model picks.
BRIEF = "brief"
ASK, OPEN, DRAFT, DONE, LATER = "ask", "open", "draft", "done", "later"
ACTIONS = (ASK, OPEN, DRAFT, DONE, LATER)
MAX_ACTIONS = 2
LINE_LIMIT = 200
DETAIL_LIMIT = 400
LABEL_LIMIT = 24
SAY_LIMIT = 400
FACT_LIMIT = 120
MAX_RUNS = 10
MAX_STEPS = 6
STATES = ("ok", "warn", "fail")
UNIT_LIMIT = 12
BETTER = ("up", "down")
RUN_RESULTS = ("ok", "fail")
# What a drawn body may be: the chat's cards that show something, never a
# question, a form or a live card (a Pulse card's buttons are its actions).
DRAWN_TYPES = (
    card_schema.INFO_TYPES
    + card_schema.MEDIA_TYPES
    + card_schema.PLACE_TYPES
    + ("table", "timeline", "checklist", "list", "progress", "callout")
    + card_schema.COMPOSED_TYPES
)

CARD_PREFIX = "pc_"
NEW = "new"
UPDATE = "update"
CLOSE = "close"

# The rules every pick-making prompt carries, so a pick reads alike from
# the report, the look ahead, a follow-up and the brief.
PICK_RULES = """Each thing you bring up is a pick:
{{"line": "...", "detail": "...", "subject": "#41", "incident": {{"card": "new"}}, "shape": "plain", "facts": {{}}, "actions": [{{"label": "...", "does": "ask", "say": "..."}}]}}
- "line": the headline, written to the user, at most one sentence, short (under 15 words), saying the thing itself, never a reason or advice the context doesn't give ("so you can plan around it"). "detail": one more sentence that adds what the line doesn't say (what to do, a number, a name), or "", never the line said again. The card draws the shape's facts under them, so neither needs to repeat them.
- "subject": the key of what it's about, as the context gives it: a remembered thing (#41), a reminder (r2), a calendar entry (v1), a scheduled job (j3); "" when it has none. The key is for "subject" alone: in the line, detail and button words, name the thing by its own name ("the PR watcher"), never by its key.
- "incident": {{"card": "new"}} for something new. When a card under "What Pulse brought up lately" is still open and this is more about that same occurrence (another failed run, a new step), {{"card": "pc_1834"}} with that card's id updates it. When that occurrence is over (the job recovered, it arrived), {{"close": "pc_1834"}} closes it. Something that happened again after it was over is new, not an update.
- "shape" and its "facts", only what the context states, else "plain" with {{}}:
  "date" {{"day": "YYYY-MM-DD", "what": "birthday", "whose": "Kwan"}} ("whose": a person's name, or "" for the user's own); "due" {{"due": "YYYY-MM-DD", "noticed": "YYYY-MM-DD"}} (something to get done by a day; "noticed": the earlier day it first came up, left out when that's the due day); "runs" {{"job": "name", "results": ["ok", "fail"]}} (a scheduled job's recent runs, oldest first, at most 10: use it rather than "status" when the context shows its runs); "promise" {{"person": "Mara", "said": "their words, quoted", "where": "chat title", "when": "Fri"}}; "status" {{"label": "what", "state": "ok" | "warn" | "fail"}} ("label": the thing in two to four words, like "Nightly backup"); "steps" {{"names": ["Ordered", "Shipped", "Out today", "Delivered"], "at": 2}} (at = the current step, counted from 0). Pick the shape the facts support: a next step after something done is "steps" (what's done, then what's next); something the user or Hermes said they'd do, or the user asked to be reminded of, with no day, is "promise" in the words they said; something that went wrong is "status" or "runs". Never make up a fact to fit a shape. Something is missing or failing only when the context's own record says so (a job list that marks it failing, a check that came back absent, the failed tool calls it lists), never because a tool call failed inside a chat: a read at a wrong path fails while the file sits there.
- "actions": at most 2 buttons, each with a short "label" (a few words, like "Restart it") and "does": "ask" with "say" (words for the user to send Hermes in that thing's chat; they can edit them first), "open" with "url" (an https link the context gives), "draft" with "text" (a message for the user to send someone), "done" or "later". Give the one most useful step first, named for what it does ("Verify ID", "Plan the day"), never a bare "Do it". For something that went wrong (a failing job, an error, a "warn" or "fail" status), that first step is an "ask" whose "say" has Hermes find out what's wrong and fix it, never only ask how it stands. A calendar entry is already on the user's calendar, with its own alerts: never offer to add it, block time for it, remind about it or check it again; give a step only for preparation the context names, else just "done". An entry on a holiday calendar for another country ("Holidays in Japan") isn't a day off the user keeps. Every step is one Hermes can actually take: it can't change the Conduit app or what its cards can show. [] when there's nothing to do."""


def card_id_text(card_id: int) -> str:
    return f"{CARD_PREFIX}{int(card_id)}"


def card_id(value: Any) -> int | None:
    """The card a "pc_<id>" names; None for anything else."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*pc_(\d{1,12})\s*", value)
    return int(match.group(1)) if match else None


def clip(value: Any, limit: int) -> str:
    """``value`` as one line of words, cut to ``limit`` with an ellipsis."""
    return _text(value, limit)


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(card_schema.clean_text(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _day(value: Any, clock: bool = False) -> str:
    """An ISO day ("2026-11-20"), or with ``clock`` a day and time too; ""
    for anything else."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
            return value
        if clock and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
            datetime.fromisoformat(value)
            return value
    except ValueError:
        return ""
    return ""


# Words in a date's "whose" that name nobody (the user themselves).
NOBODY = frozenset(
    {
        "",
        "your",
        "you",
        "yours",
        "my",
        "me",
        "mine",
        "our",
        "ours",
        "we",
        "user",
        "the user",
        "their",
        "theirs",
        "his",
        "her",
        "hers",
    }
)
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "both",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "you",
        "your",
    ]
)


def _stems(text: str) -> list[str]:
    return [word[:5] for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in _STOP]


def repeats(detail: str, line: str) -> bool:
    """Whether ``detail`` mostly says ``line`` again: at least
    REPEAT_SHARE of its words (stop words aside, compared by their first
    five letters) are in the line. One with fewer than SHORT_DETAIL words
    repeats only when every one of them is in the line, so a short detail
    that adds a word ("today", a name) is kept."""
    words, said = _stems(detail), set(_stems(line))
    if not words:
        return False
    # A short detail that adds one word ("today", a name) still says something.
    if len(words) < SHORT_DETAIL:
        return all(word in said for word in words)
    return sum(word in said for word in words) / len(words) >= REPEAT_SHARE


def _actions(value: Any) -> list[dict]:
    """The buttons that hold up, at most MAX_ACTIONS, one each of what they do."""
    out: list[dict] = []
    if not isinstance(value, list):
        return out
    for raw in value:
        if len(out) == MAX_ACTIONS:
            break
        if not isinstance(raw, dict) or raw.get("does") not in ACTIONS:
            continue
        does = raw["does"]
        label = _text(raw.get("label"), LABEL_LIMIT)
        if not label or any(action["does"] == does for action in out):
            continue
        action: dict[str, Any] = {"label": label, "does": does}
        if does == ASK:
            action["say"] = _text(raw.get("say"), SAY_LIMIT)
        elif does == OPEN:
            action["url"] = _url(raw.get("url"))
        elif does == DRAFT:
            action["text"] = _text(raw.get("text"), SAY_LIMIT)
        if any(value == "" for value in action.values()):
            continue
        out.append(action)
    return out


def incident(value: Any) -> tuple[str, int | None]:
    """What a pick does with a card: (NEW, None), (UPDATE, id) or (CLOSE, id)."""
    if isinstance(value, dict):
        closed = card_id(value.get("close"))
        if closed is not None:
            return CLOSE, closed
        updated = card_id(value.get("card"))
        if updated is not None:
            return UPDATE, updated
    return NEW, None


def parse(
    entry: Any, *, drawn_types: Sequence[str] = (), line: str = ""
) -> tuple[dict | None, str]:
    """One pick from a model's entry: (the pick, "") with every part checked,
    shape "plain" and the reason when its facts don't hold up; (None, why)
    when it has no words. ``line``: the words the caller already has for it
    (the candidate list's own "line"), used when the entry has none."""
    if not isinstance(entry, dict):
        return None, "not_an_object"
    words = _text(entry.get("line"), LINE_LIMIT) or _text(line, LINE_LIMIT)
    if not words:
        return None, "no_line"
    shape = entry.get("shape") if entry.get("shape") in SHAPES else PLAIN
    facts, why = _facts(shape, entry.get("facts"), drawn_types)
    if facts is None:
        shape, facts = PLAIN, {}
    elif entry.get("shape") not in (None, "") and entry.get("shape") not in SHAPES:
        why = "unknown_shape"
    kind, card = incident(entry.get("incident"))
    pick: dict[str, Any] = {
        "line": words,
        "detail": ""
        if repeats(detail := _text(entry.get("detail"), DETAIL_LIMIT), words)
        else detail,
        "shape": shape,
        "facts": facts,
        # A calendar entry's buttons lose the calendar ones before the cap, so
        # a step after them still fits.
        "actions": _actions(
            off_calendar(entry.get("actions"))
            if from_calendar(entry.get("subject"), entry.get("event"))
            else entry.get("actions")
        ),
        "incident": {"card": NEW}
        if kind == NEW
        else (
            {"card": card_id_text(cast(int, card))}
            if kind == UPDATE
            else {"close": card_id_text(cast(int, card))}
        ),
    }
    subject = entry.get("subject")
    if isinstance(subject, str) and subject.strip():
        pick["subject"] = subject.strip()[:40]
    return pick, why


def news(pick: Mapping[str, Any]) -> str:
    """A pick's words as one card text: its line, then its detail."""
    line, detail = str(pick.get("line") or ""), str(pick.get("detail") or "")
    if not detail:
        return line
    return f"{line}{'' if line[-1:] in '.!?…' else '.'} {detail}"


def merged_facts(shape: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> dict:
    """An update's facts on top of the card's: a run history grows (the
    newer results after what the card had, at most MAX_RUNS), anything else
    takes the newer facts. A number's "was" goes with the value it was
    given for: a newer value that says nothing of what it was before
    doesn't keep the older card's, and it keeps the card's unit when it
    names none."""
    if (
        shape == "runs"
        and isinstance(old.get("results"), list)
        and isinstance(new.get("results"), list)
    ):
        mine, theirs = list(old["results"]), list(new["results"])
        # The model sees the whole recent history each time: what it gives
        # that the card's history already ends with isn't new.
        overlap = 0
        for size in range(min(len(mine), len(theirs)), 0, -1):
            if mine[-size:] == theirs[:size]:
                overlap = size
                break
        return {**old, **new, "results": (mine + theirs[overlap:])[-MAX_RUNS:]}
    if shape == NUMBER:
        if "value" in new and "was" not in new:
            old = {key: value for key, value in old.items() if key != "was"}
        # The same thing keeps its unit when the newer facts name none.
        if not new.get("unit") and old.get("unit"):
            new = {key: value for key, value in new.items() if key != "unit"}
    return {**old, **new}


def dumps(pick: Mapping[str, Any] | None) -> str:
    return (
        json.dumps(pick, ensure_ascii=False, separators=(",", ":"), sort_keys=True) if pick else ""
    )


def loads(text: Any) -> dict | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def look(card: Mapping[str, Any]) -> dict:
    """What the app draws for a card: its stored pick's shape, facts and
    actions, or "plain" for a card from before picks (or a pick that
    didn't keep)."""
    pick = loads(card.get("look"))
    if pick is None:
        return {"shape": PLAIN, "facts": {}, "actions": []}
    actions = pick.get("actions") if isinstance(pick.get("actions"), list) else []
    return {
        "shape": pick.get("shape") if pick.get("shape") in (*SHAPES, BRIEF) else PLAIN,
        "facts": pick.get("facts") if isinstance(pick.get("facts"), dict) else {},
        # A card kept from before calendar entries lost the button loses it too.
        "actions": off_calendar(actions)
        if from_calendar(card.get("subject"), pick.get("subject"))
        else actions,
        "line": str(pick.get("line") or ""),
        "detail": str(pick.get("detail") or ""),
    }


PICK_COUNTS = "pick_counts"
COUNTS_KEPT_DAYS = 14


def count(pulse_store: Any, now: float, keys: Sequence[str]) -> None:
    """Adds one to each of ``keys`` for the UTC day of ``now``, keeping the
    last COUNTS_KEPT_DAYS days; best effort."""
    if not keys:
        return
    try:
        day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        pulse_store.bump_counts(PICK_COUNTS, day, list(keys), keep_days=COUNTS_KEPT_DAYS)
    except Exception:
        pass


# What a Conduit that draws Pulse cards from their picks says it can do.
LOOKS_FEATURE = "pulse-looks"


# What a Conduit that draws GATED_SHAPES says (2.4.x).
MORE_SHAPES_FEATURE = "pulse-more-shapes"


def drawn_types(home: Any) -> tuple[str, ...]:
    """What every Conduit that draws cards can draw beyond the first shapes:
    the chat card types a "drawn" pick may use, then GATED_SHAPES. None
    until every one draws Pulse looks; then the card types whose feature
    every one of them has (as conduit_show leaves out what one can't draw),
    and the gated shapes once every one says MORE_SHAPES_FEATURE."""
    try:
        from ...present_store import PresentStore  # ty: ignore[import-not-found]

        present = PresentStore(home)
        if not present.has_feature_everywhere(LOOKS_FEATURE):
            return ()
        hidden = {
            kind
            for feature, kinds in card_schema.FEATURE_TYPES.items()
            if not present.has_feature_everywhere(feature)
            for kind in kinds
        }
        shapes = GATED_SHAPES if present.has_feature_everywhere(MORE_SHAPES_FEATURE) else ()
    except Exception:
        return ()
    return tuple(kind for kind in DRAWN_TYPES if kind not in hidden) + shapes


def rules(drawn: Sequence[str]) -> str:
    """PICK_RULES for a prompt, with the "drawn" shape when there are card
    types to draw it with."""
    text = PICK_RULES.replace("{{", "{").replace("}}", "}")
    if NUMBER in drawn:
        text += (
            '\n- "number" {"label": "Disk on nas-01", "value": 91, "unit": "%", "was": 78, "limit": 90, '
            '"better": "down"}: a measured value the context states, when the news is the number itself (a price, '
            'a balance, how full something is); "was": the earlier value it gives, "limit": a threshold it names, '
            '"better": "up" or "down" when which way is good is plain; leave out what it doesn\'t give. Use it '
            'rather than "status" when there\'s a number to show.'
        )
    if WAITING in drawn:
        text += (
            '\n- "waiting" {"person": "Dana", "what": "the signed lease", "since": "YYYY-MM-DD"}: someone '
            "owes the user a reply or a thing (who, what, and the day they were asked or said they'd send it, "
            "left out when the context doesn't give it). It's the other side of \"promise\", which is what the user "
            "or Hermes said they'd do."
        )
    if FOUND in drawn:
        text += (
            '\n- "found" {"asked": "tickets for the Phoebe Bridgers show", "answer": "On sale Friday at 10am", '
            '"where": "Ticketmaster"}: the answer to something the user asked Hermes to watch for or find out (what '
            "they asked for, what was found, and where it was found, each as the context gives it). Use it for a "
            "watch's or a question's answer that no other shape shows."
        )
    cards = [kind for kind in drawn if kind not in GATED_SHAPES]
    if cards:
        text += (
            '\n- "drawn" {"body": a card} when none of those shapes fits and a chart, weather, steps, stats, '
            "a table or another card shows it better than words: the body is one conduit_show card of type "
            + ", ".join(cards)
            + ", with no buttons."
        )
    return text
