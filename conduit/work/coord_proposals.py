"""Validate questions and record their answers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import work_store
from .coord_question_policy import _asked_before, _refused
from .coord_questions import open_questions
from .coord_text import PROPOSAL_CHARS, PROPOSALS_SHOWN, _listed, _short
from .coord_turns import mode, user_wrote

ANSWER_HEAD = (
    "Work update from Conduit: the user answered what you asked them, with a tap on the question's card "
    "or in another of your chats (a call's, said aloud). "
    "This is their own answer, already recorded (no work_propose call is needed):\n{lines}\n"
)
ANSWER_TAIL = (
    "Act on it now: do what they said yes to or picked, and undo what you went ahead with that they "
    "didn't pick or said no to. Then tell them in a line what you did, with its link when it has one."
)
ANSWER_LINE = "- {id}{about}, approved by the user just now: «{text}»"
ANSWER_PICKED = "- {id}{about}: the user picked «{choice}» just now. You asked: «{text}»"
ANSWER_SAID = "- {id}{about}: the user answered «{choice}» just now. You asked: «{text}»"
ANSWER_DECLINED = "- {id}{about}, declined by the user just now: «{text}»"
# What the user added with an answer given by voice or in another chat.
ANSWER_WORDS = ". They added: «{note}»."

_PROPOSAL = re.compile(r"P[1-9][0-9]{0,5}")


CHOICES_MIN, CHOICES_MAX, CHOICE_CHARS = 2, 4, 60
# Under Ask Me First the bot waits for every answer; only Auto lets it carry
# on with its recommendation meanwhile (Eric, 2026-11-21).
WAIT_UNDER_ASK = (
    " The coordination setting is Ask Me First, so you don't go ahead: wait for their answer "
    "before doing what it decides."
)


def _choices(args: dict) -> tuple[list[str] | None, str, dict | None]:
    """The question's options and the recommended one, or why they're refused."""
    raw = args.get("choices")
    if raw in (None, "", []):
        recommended = _short(args.get("recommended"), CHOICE_CHARS)
        if recommended:
            return (
                None,
                "",
                {
                    "ok": False,
                    "error": "missing",
                    "note": "recommended names one of choices; give the choices too, or leave it out "
                    "for a yes or no.",
                },
            )
        return [], "", None
    if not isinstance(raw, list):
        return (
            None,
            "",
            {"ok": False, "error": "missing", "note": "choices is a list of two to four options."},
        )
    choices: list[str] = []
    for value in raw:
        choice = _short(value, CHOICE_CHARS)
        if choice and choice.casefold() not in (known.casefold() for known in choices):
            choices.append(choice)
    if not CHOICES_MIN <= len(choices) <= CHOICES_MAX:
        return (
            None,
            "",
            {
                "ok": False,
                "error": "missing",
                "note": "Give two to four different choices, or none for a yes or no.",
            },
        )
    recommended = _short(args.get("recommended"), CHOICE_CHARS)
    if recommended:
        match = next(
            (choice for choice in choices if choice.casefold() == recommended.casefold()), None
        )
        if match is None:
            return (
                None,
                "",
                {
                    "ok": False,
                    "error": "missing",
                    "note": "recommended is one of choices, as written.",
                },
            )
        recommended = match
    return choices, recommended, None


def free_answer(row: dict) -> bool:
    """Whether a question is answered in the user's own words: a clarify
    question with no choices to tap, kept after it ran out."""
    return row.get("source") == "clarify" and not work_store.proposal_choices(row)


def _answer(row: dict, given: str) -> tuple[str, str]:
    """A question's status and answer from what the user said: approved or
    declined for a yes or no, else the choice they picked; ("", "") when
    it's neither."""
    choices = work_store.proposal_choices(row)
    if not choices and free_answer(row):
        return ("answered", _short(given, PROPOSAL_CHARS)) if given.strip() else ("", "")
    if not choices:
        return (given, "") if given in ("approved", "declined") else ("", "")
    match = next((choice for choice in choices if choice.casefold() == given.casefold()), None)
    return ("answered", match) if match else ("", "")


def answer_given(row: dict, given: str) -> tuple[str, str]:
    """``_answer`` for what a turn says the user answered: a choice or
    their own words as they gave them, a yes or no in any case."""
    exact = work_store.proposal_choices(row) or free_answer(row)
    return _answer(row, given if exact else given.lower())


def propose(
    home: Path, store: work_store.Store, args: dict, session_id: Any, chat: str = ""
) -> dict:
    """work_propose, from the Bot Chat or, with ``chat`` (its session),
    from another chat of the bot's, whose question is about no workstream
    and whose answer goes back to that chat."""
    withdraw = str(args.get("withdraw") or "").strip().upper()
    if withdraw:
        if not _PROPOSAL.fullmatch(withdraw):
            return {
                "ok": False,
                "error": "missing",
                "note": "withdraw is the open question's id (P1).",
            }
        asked = store.proposal(withdraw)
        if asked is None or asked["status"] != "open" or (asked.get("chat") or "") != chat:
            return {
                "ok": False,
                "id": withdraw,
                "error": "no_such_proposal",
                "note": f"There's no open {withdraw} asked here.",
            }
        store.proposals_withdraw([withdraw])
        return {
            "ok": True,
            "id": withdraw,
            "status": "withdrawn",
            "note": f"{withdraw} is off the user's list; it isn't their yes or no. Tell them in a line why "
            "it no longer needs an answer.",
        }
    wanted = str(args.get("id") or "").strip().upper()
    given = " ".join(str(args.get("answer") or "").split())
    if wanted or given:
        if not _PROPOSAL.fullmatch(wanted):
            return {
                "ok": False,
                "error": "missing",
                "note": "Give the question's id (P1) with the answer.",
            }
        if not user_wrote(home, session_id):
            # Only the user's own message answers one: a work update's turn
            # can't approve for them, nor can one that carries another bot's ask.
            return {
                "ok": False,
                "id": wanted,
                "error": "not_the_user",
                "note": f"The user didn't write this turn's message, so {wanted} stays open. Record their "
                "answer when they give it.",
            }
        asked = store.proposal(wanted)
        if asked is None or asked["status"] != "open":
            return {
                "ok": False,
                "id": wanted,
                "error": "no_such_proposal",
                "note": f"There's no open {wanted}. Your note lists the open ones.",
            }
        status, choice = answer_given(asked, given)
        if not status:
            choices = work_store.proposal_choices(asked)
            return {
                "ok": False,
                "id": wanted,
                "error": "missing",
                "note": ("answer is the choice they picked, one of: " + "; ".join(choices) + ".")
                if choices
                else "answer is what they said."
                if free_answer(asked)
                else "answer is approved or declined.",
            }
        note = _short(args.get("note"), PROPOSAL_CHARS)
        done = store.proposal_answer(
            wanted,
            status,
            choice
            if status == "answered" and not note
            else (f"{choice}: {note}" if choice else note),
        )
        if done is None:
            return {
                "ok": False,
                "id": wanted,
                "error": "no_such_proposal",
                "note": f"There's no open {wanted}. Your note lists the open ones.",
            }
        said = (
            "Act on it now."
            if status in ("approved", "answered")
            else "It stays on your board for a day, so you don't ask again unless something new came up."
        )
        if asked.get("going_ahead") and choice and choice != asked.get("recommended"):
            said = "You went ahead with your recommendation: undo what doesn't fit their pick, then act on it."
        elif asked.get("going_ahead") and status == "declined":
            said = "You went ahead with it: undo what you did, and tell them."
        return {
            "ok": True,
            "id": wanted,
            "status": status,
            "note": f"Kept: the user {('answered «' if free_answer(asked) else 'picked «') + choice + '» for' if choice else status} {wanted}. {said}",
        }
    text = _short(args.get("text"), PROPOSAL_CHARS)
    if not text:
        return {
            "ok": False,
            "error": "missing",
            "note": "Say what you ask in text, or give id and answer.",
        }
    choices, recommended, refused = _choices(args)
    if refused is not None:
        return refused
    raw_refs = args.get("refs")
    listed = raw_refs if isinstance(raw_refs, list) else []
    refs: list[str] = []
    for raw in [args.get("ref"), *listed]:
        if raw in (None, ""):
            continue
        if chat:
            return {
                "ok": False,
                "error": "bot_chat_only",
                "note": "Only the Bot Chat asks about workstreams. Ask without ref here.",
            }
        ref = work_store.normalize_ref(raw)
        if not ref or store.get(ref) is None:
            return {
                "ok": False,
                "error": "no_such_work",
                "note": f"There's no {raw} in this bot's work.",
            }
        if ref not in refs:
            refs.append(ref)
    new = _short(args.get("new"), PROPOSAL_CHARS)
    replaces = str(args.get("replaces") or "").strip().upper()
    if replaces:
        if not _PROPOSAL.fullmatch(replaces):
            return {
                "ok": False,
                "error": "missing",
                "note": "replaces is the open question's id (P1).",
            }
        asked = store.proposal(replaces)
        if asked is None or asked["status"] != "open" or (asked.get("chat") or "") != chat:
            return {
                "ok": False,
                "id": replaces,
                "error": "no_such_proposal",
                "note": f"There's no open {replaces}. Your note lists the open ones.",
            }
        # A reworded question keeps the work it covered; work it adds is held
        # to the same rules as a new question's.
        had = work_store.proposal_refs(asked)
        added = [ref for ref in refs if ref not in had]
        # One about no workstream is held against the other open ones' words.
        refusal = _asked_before(
            store, added, new, besides=replaces, text="" if had else text, chat=chat
        )
        if refusal is not None:
            return refusal
        # "New since the last no" only on a question about work the user said no
        # to: kept, or replaced when there's more, and cleared otherwise.
        # About no workstream the no is found by its words, which a reword
        # may leave behind: what the question already carries is kept then,
        # also when the reword attaches a workstream.
        declined = _refused(store, had + added, text, chat)[0] or (
            asked if asked.get("new") and not had else None
        )
        # Its choices, recommended one and going ahead are as this call gives
        # them, under the same rules as a new question's; left out, they stay
        # as they were (a reword that only adds evidence keeps its choices).
        if args.get("choices") is None and not args.get("recommended"):
            choices, recommended = (
                work_store.proposal_choices(asked),
                asked.get("recommended") or "",
            )
        wants_ahead = (
            bool(args.get("going_ahead"))
            if "going_ahead" in args
            else bool(asked.get("going_ahead"))
        ) and (bool(recommended) or not choices)
        going_ahead = wants_ahead and mode(store) == "auto"
        done = store.proposal_reword(
            replaces,
            had + added if added else [],
            text,
            (new or None) if declined is not None else "",
            choices=choices or [],
            recommended=recommended,
            going_ahead=going_ahead,
        )
        if done is None:
            return {
                "ok": False,
                "id": replaces,
                "error": "no_such_proposal",
                "note": f"There's no open {replaces}. Your note lists the open ones.",
            }
        ahead = (
            f" You may carry on with «{recommended}» until they answer."
            if going_ahead and recommended
            else " You may carry on with it until they answer."
            if going_ahead
            else WAIT_UNDER_ASK
            if wants_ahead and mode(store) == "ask"
            else ""
        )
        return {
            "ok": True,
            "id": replaces,
            "going_ahead": going_ahead,
            "note": f"{replaces} now reads as you wrote it. Tell the user what changed in your reply; it's "
            f"still one question.{ahead}",
        }
    refusal = _asked_before(store, refs, new, text=text, chat=chat)
    if refusal is not None:
        return refusal
    waiting = [row for row in open_questions(store) if (row.get("chat") or "") == chat]
    if len(waiting) >= PROPOSALS_SHOWN:
        # Each open question is a card the user answers: a pile of them is
        # no question at all, and one that loops would fill their Work panel.
        return {
            "ok": False,
            "error": "too_many_open",
            "note": f"The user already has {len(waiting)} of your questions waiting, so this one wasn't kept. "
            "Reword one that covers it (replaces), or wait for their answers.",
        }
    wants_ahead = bool(args.get("going_ahead")) and (bool(recommended) or not choices)
    going_ahead = wants_ahead and mode(store) == "auto"
    declined = _refused(store, refs, text, chat)[0]
    made = store.proposal_add(
        refs,
        text,
        new if declined is not None else "",
        chat=chat,
        choices=choices,
        recommended=recommended,
        going_ahead=going_ahead,
    )
    covers = f" It covers {_listed(refs)}; their answer is for each." if len(refs) > 1 else ""
    if going_ahead:
        until = (
            f"You may carry on with «{recommended}» until they answer; if they pick otherwise, undo what "
            "doesn't fit."
            if recommended
            else "You may carry on with it until they answer; if they say no, undo what you did."
        )
    else:
        until = "Until they answer, don't do what you asked about." + (
            WAIT_UNDER_ASK if wants_ahead and mode(store) == "ask" else ""
        )
    return {
        "ok": True,
        "id": made,
        "going_ahead": going_ahead,
        "note": f"Kept as {made}.{covers} Ask the user in your reply, with the evidence: it stays on their "
        f"Needs you list until they answer. {until} A tapped answer comes to this chat as a message, "
        f"already recorded; one they write, record with work_propose id {made} and their answer.",
    }


def is_question(ref: Any) -> bool:
    """Whether ``ref`` is a question's id (P1), as the app sends it."""
    return bool(_PROPOSAL.fullmatch(str(ref or "").strip().upper()))


def answer_tapped(
    store: work_store.Store,
    item: str,
    answer: str,
    coordinator: str = "",
    choice: str = "",
    note: str = "",
) -> dict:
    """The user's own answer to an open question, tapped on its card in
    Conduit: kept as theirs with no Bot Chat turn to record it. ``answer``
    is approved or declined, or "answered" with the ``choice`` they picked.
    It returns ``line``, what it tells the chat that asked (``coordinator``:
    the Bot Chat, or the chat the question was asked in), which then acts on
    it, and ``outbox``, that line's outbox row, written with the answer so a
    restart between the two doesn't lose it. A Bot Chat's no to a question
    it waited on is only kept on its board, as before: nothing was done to
    undo. ``note``: what the user added in their own words, when they
    answered by voice or in another chat, told with the answer."""
    row = store.proposal(item)
    if row is None or row["status"] != "open":
        return {
            "ok": False,
            "id": item,
            "error": "not_now",
            "note": f"{item} isn't waiting on an answer any more.",
        }
    choices = work_store.proposal_choices(row)
    if answer == "dismissed":
        choice = note = ""
    elif choices:
        choice = next(
            (known for known in choices if known.casefold() == choice.strip().casefold()), ""
        )
        if answer != "answered" or not choice:
            return {
                "ok": False,
                "id": item,
                "error": "unknown_choice",
                "note": f"{item} is answered with one of its choices.",
            }
    elif free_answer(row):
        choice = _short(choice, PROPOSAL_CHARS)
        if answer != "answered" or not choice:
            return {
                "ok": False,
                "id": item,
                "error": "unknown_choice",
                "note": f"{item} is answered in words.",
            }
    elif answer not in ("approved", "declined"):
        return {
            "ok": False,
            "id": item,
            "error": "unknown_action",
            "note": f"{item} is a yes or no.",
        }

    def line(done: dict) -> str:
        # Never for a dismissal: ``told`` is False for one, as it wakes no chat.
        refs = work_store.proposal_refs(done)
        about = f" (about {_listed(refs)})" if refs else ""
        text = _short(done["text"], PROPOSAL_CHARS)
        if choice:
            said = (ANSWER_SAID if free_answer(row) else ANSWER_PICKED).format(
                id=item, about=about, choice=choice, text=text
            )
        else:
            said = (ANSWER_LINE if answer == "approved" else ANSWER_DECLINED).format(
                id=item, about=about, text=text
            )
        return said + (ANSWER_WORDS.format(note=note) if note else "")

    # A dismissal is no answer and asks nothing of the bot, so no chat is
    # woken for it (araidai 2026-11-30): it's on the Bot Chat's board, and
    # work_propose refuses asking it again that day.
    told = (
        bool(coordinator)
        and answer != "dismissed"
        and (answer != "declined" or bool(row.get("chat")) or bool(row.get("going_ahead")))
    )
    note = _short(note, PROPOSAL_CHARS)
    kept = (f"{choice}: {note}" if choice else note) if note else choice
    done = store.proposal_answer(
        item, answer, kept, target=coordinator if told else "", line=line if told else None
    )
    if done is None:
        return {
            "ok": False,
            "id": item,
            "error": "not_now",
            "note": f"{item} isn't waiting on an answer any more.",
        }
    out = {"ok": True, "id": item, "status": answer}
    if choice:
        out["answer"] = choice
    if done.get("outbox"):
        out.update({"line": done["line"], "outbox": done["outbox"]})
    return out
