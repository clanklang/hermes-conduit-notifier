"""Waiting cards: questions a call is holding for and the answers they get."""

from __future__ import annotations

import logging
from typing import Any

from . import calls
from .approval_follow import follow_approval as follow_approval
from .call_text import call_delivery as call_delivery
from .call_text import call_event as call_event
from .call_text import outcome_note as outcome_note

logger = logging.getLogger("hermes.plugins.conduit_push")


def keep_waiting_card(request_id: str, decision: Any) -> bool:
    """The relay holds a question and takes answers for it
    (``CallStore.keep_waiting_card``): the Needs you list hands Conduit its
    card from now on. Never raises: False when the store couldn't be
    written, so the caller tries again."""
    try:
        calls._store(calls.get_hermes_home()).keep_waiting_card(request_id, decision)
        return True
    except Exception:
        logger.warning(
            "Conduit could not keep a question's card on the waiting list", exc_info=True
        )
        return False


def forget_waiting_card(request_id: str) -> None:
    """A question's card can no longer be answered (``CallStore.forget_waiting_card``):
    the Needs you list stops handing it to Conduit. Never raises."""
    try:
        calls._store(calls.get_hermes_home()).forget_waiting_card(request_id)
    except Exception:
        logger.warning(
            "Conduit could not take a question's card off the waiting list", exc_info=True
        )


def note_waiting(session_id: str, kind: str, *, turn_session_id: str = "", **detail: Any) -> bool:
    """Keeps what Hermes waits on (``CallStore.note_waiting``) for Conduit's
    "Needs you" list, and for a call to read and answer: True when a call
    may (alert calls on), or an approval's notification may (``pushed``,
    hermes-conduit issue 3548). Never raises: a hook calls this."""
    ids = list(dict.fromkeys(value for value in (session_id, turn_session_id) if value))
    if not ids:
        return False
    try:
        return calls._store(calls.get_hermes_home()).note_waiting(ids, kind, **detail)
    except Exception:
        logger.warning("Conduit could not keep what Hermes waits on for a call", exc_info=True)
        return False


def taken_answers(request_id: str) -> dict[str, str] | None:
    """A question batch answered in full from a call, taken. Never raises."""
    try:
        return calls._store(calls.get_hermes_home()).take_answers(request_id)
    except Exception:
        logger.warning("Conduit could not read a call's answers", exc_info=True)
        return None


def answer_in_writing(
    home: Any, session_id: str, words: str, asked_before: float | None = None
) -> bool:
    """The user's written answer, passed on from outside the chat, to the
    question Hermes waits on in ``session_id`` (``CallStore.answer_in_writing``):
    True when it answered one. Never raises."""
    try:
        return calls._store(home).answer_in_writing(session_id, words, asked_before=asked_before)
    except Exception:
        logger.warning("Conduit could not pass on an answer to a question", exc_info=True)
        return False


def has_call_answers(request_id: str) -> bool:
    """Whether a call has answered every question of ``request_id``,
    without taking them. Never raises."""
    try:
        return calls._store(calls.get_hermes_home()).answers_ready(request_id)
    except Exception:
        return False
