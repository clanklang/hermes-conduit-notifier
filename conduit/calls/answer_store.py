"""Answers to a kept question, from a call, a card or writing."""

from __future__ import annotations

import json
from typing import Any

from . import calls_store
from .answer_match import SKIPPED_ANSWER, is_skip, map_answer, names_one_choice
from .approval_store import ApprovalStore
from .store_inputs import _session_key
from .store_limits import (
    APPROVAL_CHOICES,
    CARD_MAX_CHOICES,
    MAX_WAITING_ANSWER_CHARS,
    NOT_READY_KEPT,
)
from .waiting_entries import _calls_wait, _card_choices, _card_labels, _complete, _public_question


class AnswerStore(ApprovalStore):
    def answer_waiting(
        self,
        session_id: Any,
        *,
        answer: Any = None,
        choice: Any = None,
        question: Any = None,
        reason: Any = None,
    ) -> dict[str, Any]:
        """The user's spoken answer, from a call, to what Hermes waits on in
        ``session_id``. A question takes ``answer`` (a choice's number or
        label, "the recommended one", or their own words) for ``question``
        (its number in the batch; the first unanswered one by default); one
        is left blank by "skip", as its card's Skip leaves it. An
        approval takes ``choice`` (once or deny) and, for a deny, ``reason``.
        The agent's process passes it on (``take_answers``,
        ``take_approval``): ``{"status": "answered", ...}`` says it's on
        its way, with the batch's next question to ask, if any. An
        approval's answer also carries ``answer_id``: whether Hermes took it
        is ``approval_delivery``'s to say."""
        if not isinstance(session_id, str) or not _session_key(session_id.strip()):
            raise ValueError("session_id must be a session id")
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            found = [
                item
                for item in state["waiting"]
                if _calls_wait(item, now) and session_id in item["session_ids"]
            ]
            if not found:
                return {
                    "status": "not_waiting",
                    "message": "Hermes isn't waiting on the user in that chat any more.",
                }
            item = max(found, key=lambda entry: entry["at"])
            if item["kind"] == "approval":
                picked = choice.strip().lower() if isinstance(choice, str) else ""
                if picked not in APPROVAL_CHOICES:
                    raise ValueError("choice must be once or deny")
                if picked == "once" and item["cut"]:
                    return {
                        "status": "refused",
                        "message": "The command is too long to read out whole, so it can only be denied here. "
                        "The user can approve it in Conduit.",
                    }
                if picked == "once" and not item["command"]:
                    # Never approve what wasn't shown (as the Watch's job cards).
                    return {
                        "status": "refused",
                        "message": "Hermes didn't say which command it wants to run, so it can only be denied "
                        "here. The user can approve it in Conduit.",
                    }
                return self._answer_approval(state, item, picked, reason)
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("answer must be the user's answer")
            open_numbers = [
                index for index, entry in enumerate(item["questions"]) if entry["answer"] is None
            ]
            if not open_numbers:
                return {"status": "answered", "message": "Every question is answered already."}
            if question is None:
                index = open_numbers[0]
            elif (
                isinstance(question, int)
                and not isinstance(question, bool)
                and 1 <= question <= len(item["questions"])
            ):
                index = question - 1
            else:
                raise ValueError(f"question must be a number from 1 to {len(item['questions'])}")
            entry = item["questions"][index]
            if entry["answer"] is not None:
                return {
                    "status": "answered",
                    "message": f"Question {index + 1} is answered already.",
                }
            result: dict[str, Any] = {"status": "answered", "question": index + 1}
            # A choice named whole ("Pass") is picked; other words that
            # leave it blank do, even with a choice's name in them ("leave
            # it blank" beside a choice called Blank).
            if is_skip(answer) and not names_one_choice(answer, entry["choices"]):
                # Blank, as the card's Skip sends it: Hermes reads it as skipped.
                entry["answer"] = ""
                result.update(answer=SKIPPED_ANSWER, skipped=True)
            else:
                value, labels = map_answer(
                    answer[:MAX_WAITING_ANSWER_CHARS], entry["choices"], entry["multi_select"]
                )
                entry["answer"] = value
                result["answer"] = ", ".join(labels) if labels else value
            following = next((number for number in open_numbers if number != index), None)
            if following is not None:
                result["next"] = _public_question(item["questions"][following], following)
            return result

    def answer_in_writing(
        self, session_id: Any, words: Any, *, asked_before: float | None = None
    ) -> bool:
        """The user's written answer, from outside the chat (the Bot Chat
        passing it on, a workstream's card in Conduit), to the question batch
        Hermes waits on in ``session_id``: every question still open takes
        the words as written, as a reply typed on the card would, whether
        or not a call follows the wait. True when the batch is answered now,
        for the clarify loop to take (``take_answers``); False when no
        question waits there (an approval, or nothing), or only one asked
        after ``asked_before`` (when the user wrote the words)."""
        if (
            not isinstance(session_id, str)
            or not session_id.strip()
            or not isinstance(words, str)
            or not words.strip()
            or not self.path.exists()
        ):
            return False
        session_id = session_id.strip()
        text = words.strip()[:MAX_WAITING_ANSWER_CHARS]
        with self._locked() as state:
            found = [item for item in state["waiting"] if session_id in item["session_ids"]]
            if not found:
                return False
            # The newest wait is what the chat waits on: a question left from
            # before a restart doesn't take words meant for a newer approval.
            item = max(found, key=lambda entry: entry["at"])
            if (
                item["kind"] != "question"
                or not item["questions"]
                or (asked_before is not None and item["at"] >= asked_before)
            ):
                return False
            filled = False
            for entry in item["questions"]:
                if entry["answer"] is None:
                    entry["answer"] = text
                    filled = True
            # Already answered, and not taken yet: these words aren't its answer.
            return filled

    def answer_card(
        self, request_id: Any, question_id: Any, answer: Any, *, max_age: float | None = None
    ) -> dict[str, Any]:
        """The user's answer, tapped on the card Conduit drew from a question's
        Needs you row (its ``decision``), to question ``question_id`` of the
        clarify loop's batch ``request_id``: on a computer, which no
        notification's relay card reaches (hermes-conduit issue 3626). A
        choice is taken as tapped (several, for a question that takes several),
        words as written, and None or blank leaves it blank, as the card's
        Skip. Whether or not a call follows the wait; the loop takes the batch
        once every question has its answer (``take_answers``).
        ``{"status": "answered", "remaining": [...]}`` lists the questions
        still open; ``not_waiting`` once the wait is gone (answered elsewhere,
        or it ran out) or older than ``max_age`` (Hermes gave up on it, as
        waiting_list leaves it out), so a card drawn before then refuses the
        answer nobody would take."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be the question's id")
        if not isinstance(question_id, str) or not question_id.strip():
            raise ValueError("question_id must be one of its questions")
        if (
            answer is not None
            and not isinstance(answer, str)
            and not (isinstance(answer, list) and all(isinstance(item, str) for item in answer))
        ):
            raise ValueError("answer must be words, the choices picked, or null to leave it blank")
        if not self.path.exists():
            return {"status": "not_waiting"}
        with self._locked() as state:
            item = next(
                (
                    entry
                    for entry in state["waiting"]
                    if entry["kind"] == "question" and entry["request_id"] == request_id
                ),
                None,
            )
            if item is None or (max_age is not None and self.clock() - item["at"] >= max_age):
                return {"status": "not_waiting"}
            entry = next(
                (question for question in item["questions"] if question["qid"] == question_id), None
            )
            if entry is None:
                raise ValueError("question_id must be one of its questions")

            def remaining() -> list[str]:
                return [
                    question["qid"] for question in item["questions"] if question["answer"] is None
                ]

            if entry["answer"] is not None:
                return {"status": "already_answered", "remaining": remaining()}
            picked = [answer] if isinstance(answer, str) else list(answer or [])
            picked = [" ".join(text.split()) for text in picked if text.strip()]

            shown = _card_choices(item, entry)
            # The card's choices stand in the store's places: the push keeps the first 8 in order and drops
            # none of them (a duplicate label or a blank one would shift the rest, so a shorter card maps
            # nothing by place), and every label of it that names a stored choice names the one in its place.
            aligned = len(shown) == min(CARD_MAX_CHOICES, len(entry["choices"])) and all(
                index
                == next(
                    (
                        at
                        for at, choice in enumerate(entry["choices"])
                        if label in _card_labels(choice)
                    ),
                    index,
                )
                for index, label in enumerate(shown)
            )

            choices: list[str] = entry["choices"]

            def stored(text: str) -> str | None:
                # The choice as Hermes offered it, from the label the card showed: whitespace collapsed
                # and cut to 80, by this plugin or by the relay (events.card_choice_labels).
                hit = next(
                    (choice for choice in entry["choices"] if text in _card_labels(choice)), None
                )
                if hit is not None or not aligned:
                    return hit
                # A label the card drew otherwise (a MEDIA tag read as its file, a tab kept as a space
                # where the store dropped it): the kept card's choice in the same place.
                return next(
                    (
                        choices[index]
                        for index, label in enumerate(shown)
                        if text in _card_labels(label)
                    ),
                    None,
                )

            labels = [stored(text) for text in picked]
            if not picked:
                value = ""
            elif all(label is not None for label in labels):
                kept = list(dict.fromkeys(label for label in labels if label is not None))
                value = (
                    json.dumps(kept, ensure_ascii=False)
                    if entry["multi_select"]
                    else ", ".join(kept)
                )
            else:
                # The user's own words.
                value = ", ".join(picked)[:MAX_WAITING_ANSWER_CHARS]
            entry["answer"] = value
            return {"status": "answered", "remaining": remaining()}

    def answers_ready(self, request_id: Any) -> bool:
        """Whether a call has answered every question of the clarify loop's
        batch ``request_id``. Reads only.

        A parked question asks every second for up to an hour (#563), so a
        "not yet" is remembered against the file as it was: until the file
        changes, the answer can't have come (only expiry happens without a
        write, and that can't complete a batch)."""
        if not isinstance(request_id, str) or not request_id:
            return False
        signature = calls_store._settled_signature(self.path)
        key = (str(self.path), request_id)
        if signature is None and not self.path.exists():
            return False
        if signature is not None:
            with calls_store._not_ready_lock:
                if calls_store._not_ready.get(key) == signature:
                    return False
        try:
            # Read as a write does: a read that failed (too many open files,
            # a brief I/O error) says nothing about the file, so it isn't
            # remembered, and the next ask reads again.
            state = self._load(for_write=True)
            read = True
        except OSError:
            state, read = self._load(), False
        ready = any(_complete(item, request_id) for item in state["waiting"])
        if not ready and read and signature is not None:
            # Each parked question asks from its own thread.
            with calls_store._not_ready_lock:
                if len(calls_store._not_ready) >= NOT_READY_KEPT:
                    calls_store._not_ready.pop(next(iter(calls_store._not_ready)), None)
                calls_store._not_ready[key] = signature
        return ready

    def take_answers(self, request_id: Any) -> dict[str, str] | None:
        """The clarify loop's question batch ``request_id``, once every
        question has an answer from a call: ``{qid: answer}``, taken."""
        if not self.answers_ready(request_id):
            return None

        def complete(item: dict[str, Any]) -> bool:
            return _complete(item, request_id)

        with self._locked() as state:
            item = next((entry for entry in state["waiting"] if complete(entry)), None)
            if item is None:
                return None
            state["waiting"] = [entry for entry in state["waiting"] if entry is not item]
            return {entry["qid"]: entry["answer"] for entry in item["questions"]}
