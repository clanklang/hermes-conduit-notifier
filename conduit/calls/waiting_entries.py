"""What a waiting question or approval keeps, and how it is listed."""

from __future__ import annotations

import re
from typing import Any

from .store_inputs import _as_dict, _as_list, _session_ids
from .store_limits import (
    _ROOM_ID,
    _WATCH_ID,
    ALERT_KINDS,
    APPROVAL_CHOICES,
    CARD_MAX_CHOICES,
    FOLLOWED_TTL_S,
    MAX_WAITING,
    MAX_WAITING_ANSWER_CHARS,
    MAX_WAITING_CHOICE_CHARS,
    MAX_WAITING_CHOICES,
    MAX_WAITING_COMMAND_CHARS,
    MAX_WAITING_KEPT_ANSWER_CHARS,
    MAX_WAITING_QUESTIONS,
    MAX_WAITING_SUMMARY_CHARS,
    MAX_WAITING_TEXT_CHARS,
    MAX_WAITING_TITLE_CHARS,
    WAITING_TTL_S,
)


def _calls_wait(item: dict[str, Any], now: float) -> bool:
    """Whether a call may read or answer this wait: kept with alert calls on,
    and no older than a call could ever answer one."""
    return bool(item["followed"]) and now - item["at"] < FOLLOWED_TTL_S


def _answered_outside(item: dict[str, Any], now: float) -> bool:
    """Whether an answer from outside the chat may come for this wait: a
    call's (``_calls_wait``) or, for an approval, its notification's
    (hermes-conduit issue 3548), within a call's age limit."""
    return bool(item["followed"] or item.get("pushed")) and now - item["at"] < FOLLOWED_TTL_S


def _capped_waiting(waiting: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """At most MAX_WAITING, oldest out first, but a wait only listed goes
    before one a call may be answering."""
    over = len(waiting) - MAX_WAITING
    if over <= 0:
        return waiting
    listed_only = [id(item) for item in waiting if not item["followed"] and not item.get("pushed")][
        :over
    ]
    kept = [item for item in waiting if id(item) not in set(listed_only)]
    return kept[-MAX_WAITING:]


def _waiting_text(value: Any, limit: int) -> str:
    text = value.strip() if isinstance(value, str) else ""
    text = "".join(char for char in text if char.isprintable() or char == "\n")
    return text[:limit]


def _waiting_entry(raw: dict[str, Any], now: float) -> dict[str, Any] | None:
    """A well-formed wait from ``raw``, or None when it is malformed or
    older than WAITING_TTL_S."""
    try:
        at = raw["at"]
        if not isinstance(at, (int, float)) or isinstance(at, bool) or now - at >= WAITING_TTL_S:
            return None
        kind = raw["kind"]
        if kind not in ALERT_KINDS or not _WATCH_ID.match(str(raw["id"])):
            return None
        entry: dict[str, Any] = {
            "id": str(raw["id"]),
            "session_ids": _session_ids(raw["session_ids"]),
            "kind": kind,
            "at": float(at),
            # A wait kept before the list was kept only with alerts on.
            "followed": raw.get("followed", True) is not False,
            "title": _waiting_text(raw.get("title"), MAX_WAITING_TITLE_CHARS).replace("\n", " "),
        }
    except (KeyError, TypeError, ValueError):
        return None
    room = raw.get("room")
    if isinstance(room, str) and _ROOM_ID.fullmatch(room):
        # The group room this Hermes hosts that the wait is in.
        entry["room"] = room
    if kind == "approval":
        description = _waiting_text(raw.get("description"), MAX_WAITING_TEXT_CHARS)
        if not description:
            return None
        answer_id = raw.get("answer_id")
        answer_id = answer_id if isinstance(answer_id, str) and _WATCH_ID.match(answer_id) else ""
        # An answer is followed by its id: one without (a plugin before) reads as unanswered.
        choice = raw.get("choice") if answer_id else None
        sha = raw.get("command_sha")
        entry.update(
            {
                "description": description,
                "command": _waiting_text(raw.get("command"), MAX_WAITING_COMMAND_CHARS),
                "command_sha": sha
                if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)
                else "",
                "cut": raw.get("cut") is True,
                # Its notification may answer it (issue 3548).
                "pushed": raw.get("pushed") is True,
                "choice": choice if choice in APPROVAL_CHOICES else None,
                "reason": _waiting_text(raw.get("reason"), MAX_WAITING_ANSWER_CHARS),
                "answer_id": answer_id if choice in APPROVAL_CHOICES else "",
            }
        )
        return entry
    request_id = raw.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
        return None
    questions = []
    for item in _as_list(raw.get("questions")):
        if not isinstance(item, dict) or len(questions) >= MAX_WAITING_QUESTIONS:
            continue
        qid = item.get("qid")
        text = _waiting_text(item.get("question"), MAX_WAITING_TEXT_CHARS)
        if not isinstance(qid, str) or not qid or len(qid) > 128 or not text:
            continue
        choices = [
            _waiting_text(choice, MAX_WAITING_CHOICE_CHARS)
            for choice in item.get("choices") or []
            if isinstance(choice, str) and choice.strip()
        ][:MAX_WAITING_CHOICES]
        answer = item.get("answer")
        questions.append(
            {
                "qid": qid,
                "question": text,
                "choices": choices,
                "multi_select": item.get("multi_select") is True,
                "answer": answer[:MAX_WAITING_KEPT_ANSWER_CHARS]
                if isinstance(answer, str)
                else None,
            }
        )
    if not questions:
        return None
    entry.update({"request_id": request_id, "questions": questions})
    decision = _waiting_decision(raw.get("decision"), request_id)
    if decision:
        entry["decision"] = decision
    return entry


def _waiting_decision(raw: Any, request_id: str) -> dict[str, Any] | None:
    """A question's card as its push carried it (events.sanitize_decision's
    shape, kept field by field), or None when it isn't this wait's."""
    if (
        not isinstance(raw, dict)
        or raw.get("kind") != "clarify"
        or raw.get("request_id") != request_id
    ):
        return None
    question = raw.get("question")
    if not isinstance(question, str) or not question.strip():
        return None

    def labels(value: Any) -> list[str]:
        return (
            [
                label[:MAX_WAITING_CHOICE_CHARS]
                for label in value
                if isinstance(label, str) and label.strip()
            ][:MAX_WAITING_CHOICES]
            if isinstance(value, list)
            else []
        )

    decision: dict[str, Any] = {
        "kind": "clarify",
        "request_id": request_id,
        "question": question[:MAX_WAITING_TEXT_CHARS],
    }
    if labels(raw.get("choices")):
        decision["choices"] = labels(raw.get("choices"))
    questions = []
    for item in _as_list(raw.get("questions")):
        if not isinstance(item, dict) or len(questions) >= MAX_WAITING_QUESTIONS:
            continue
        qid, text = item.get("qid"), item.get("question")
        if (
            not isinstance(qid, str)
            or not qid
            or len(qid) > 128
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        entry: dict[str, Any] = {"qid": qid, "question": text[:MAX_WAITING_TEXT_CHARS]}
        if labels(item.get("choices")):
            entry["choices"] = labels(item.get("choices"))
        if item.get("multi_select") is True:
            entry["multi_select"] = True
        questions.append(entry)
    if questions:
        decision["questions"] = questions
    return decision


def _complete(item: dict[str, Any], request_id: str) -> bool:
    return (
        item["kind"] == "question"
        and item["request_id"] == request_id
        and bool(item["questions"])
        and all(entry["answer"] is not None for entry in item["questions"])
    )


def _public_question(entry: dict[str, Any], index: int) -> dict[str, Any]:
    return {
        "number": index + 1,
        "question": entry["question"],
        "choices": list(entry["choices"]),
        "multi_select": entry["multi_select"],
        "answered": entry["answer"] is not None,
        # Every question here has its qid, so each may go blank, as
        # ClarifyActivity.mayLeaveBlank reads one Hermes named
        # (hermes-conduit#3080); older Conduits read only a form's.
        "may_leave_blank": True,
    }


def _listed_waiting(item: dict[str, Any]) -> dict[str, Any]:
    """A wait as the "Needs you" list shows it: never a command, and only
    the first question of a batch, with how many there are, then the
    question's whole card when its push carried one."""
    if item["kind"] == "approval":
        summary, count = item["description"], 1
    else:
        summary, count = item["questions"][0]["question"], len(item["questions"])
    return {
        "id": item["id"],
        "kind": item["kind"],
        "session_ids": list(item["session_ids"]),
        "title": item["title"],
        "summary": " ".join(summary.split())[:MAX_WAITING_SUMMARY_CHARS],
        "questions": count if item["kind"] == "question" else 0,
        "at": item["at"],
        # A wait in a group room this Hermes hosts opens the room (hermes-conduit#2064).
        **({"room": item["room"]} if item.get("room") else {}),
        # A question's card, for a Conduit on screen to draw in its chat
        # when Hermes drew none there (hermes-conduit#2556).
        **({"decision": item["decision"]} if item.get("decision") else {}),
    }


def _public_waiting(item: dict[str, Any]) -> dict[str, Any]:
    if item["kind"] == "approval":
        return {
            "kind": "approval",
            "description": item["description"],
            "command": item["command"],
            "command_cut": item["cut"],
            "answered": item["choice"] is not None,
        }
    return {
        "kind": "question",
        "questions": [
            _public_question(entry, index) for index, entry in enumerate(item["questions"])
        ],
    }


def _card_labels(choice: str) -> set[str]:
    """The labels a clarify card can show for ``choice``, the way
    events.card_choice_labels cuts them (this module can't import the plugin
    package): the whole choice with its whitespace collapsed, and its cut to
    80 code points or, by the relay, 80 UTF-16 units. Unlike that one it
    doesn't read MEDIA tags as their files; answer_card matches those through
    the kept card's choices (``_card_choices``)."""
    whole = " ".join(choice.split())
    cut = whole[:80]
    units = cut.encode("utf-16-le", "surrogatepass")[:160].decode("utf-16-le", "ignore").strip()
    return {label for label in (whole, cut, units) if label}


def _card_choices(item: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """The choices the wait's kept card (``decision``) showed for question
    ``entry``, in order: its batch's question with that qid, or a one-question
    card's own choices (up to 8 offered). Empty when no card is kept."""
    card = _as_dict(item.get("decision"))
    batch = _as_list(card.get("questions"))
    question = next(
        (each for each in batch if isinstance(each, dict) and each.get("qid") == entry["qid"]), None
    )
    if question is None and not batch and len(item["questions"]) == 1:
        # A one-question card cleans every choice before it keeps 8, so past 8 a dropped one pulls
        # in the next and the card no longer stands in the store's places: none to map by.
        if len(entry["choices"]) > CARD_MAX_CHOICES:
            return []
        question = card
    choices = question.get("choices") if isinstance(question, dict) else None
    return (
        [choice for choice in choices if isinstance(choice, str)]
        if isinstance(choices, list)
        else []
    )
