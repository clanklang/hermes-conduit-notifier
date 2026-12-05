"""Reject duplicate questions and questions the user recently refused."""

from __future__ import annotations

import re
import time

from . import work_store
from .coord_text import PROPOSAL_CLOSED_AGE_S, _listed

SAME_QUESTION_SHARE = 0.7
CLOSED_COMPARED = 50


# A question's words in any language; where words aren't spaced (Chinese,
# Japanese, Thai, Lao, Khmer, Burmese), each character is one.
_UNSPACED = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff"
_WORDS = re.compile(rf"[^\W_{_UNSPACED}]+|[{_UNSPACED}]")


def _same_words(one: str, other: str) -> bool:
    """Whether two questions say nearly the same: most of the words of each
    are the other's, and neither names something of its own in the other's
    place. "Fix the login bug" and "fix the logout bug", the SQL bug and the
    CSS bug, or an upgrade to 16 and to 17, share their frame and are two
    questions. A word names something at four letters, with a digit or in
    capitals (an acronym); shorter words ("the", "a") are the frame. A
    Korean word that changes only its particle ("작업을", "작업이") is the
    same word reworded, so short Hangul words stay frame too."""
    first, second = (set(_WORDS.findall(text.lower())) for text in (one, other))
    if not first or not second:
        return False
    if len(first & second) / len(first | second) < SAME_QUESTION_SHARE:
        return False
    capitals = {
        word.lower()
        for text in (one, other)
        for word in _WORDS.findall(text)
        if len(word) >= 2 and word.isupper()
    }

    def names(words: set[str]) -> bool:
        return any(
            len(word) >= 4 or any(ch.isdigit() for ch in word) or word in capitals for word in words
        )

    return not (names(first - second) and names(second - first))


def _refused(
    store: work_store.Store, refs: list[str], text: str, chat: str
) -> tuple[dict | None, dict | None]:
    """The question about this the user declined in the last day, and the
    one they dismissed: the newest of each."""
    since = time.time() - PROPOSAL_CLOSED_AGE_S
    if refs or not text:
        return (
            store.proposal_about(refs, status="declined", since=since),
            store.proposal_about(refs, status="dismissed", since=since),
        )
    # About no workstream there's no work to find the no by: nearly the
    # same words in the same chat are the same question (issue 1031).
    closed = sorted(
        (
            row
            for row in store.proposals_answered(since=since, limit=CLOSED_COMPARED, refused_in=chat)
            if not work_store.proposal_refs(row) and _same_words(row["text"], text)
        ),
        key=lambda row: row.get("answered_at") or 0.0,
        reverse=True,
    )
    return (
        next((row for row in closed if row["status"] == "declined"), None),
        next((row for row in closed if row["status"] == "dismissed"), None),
    )


def _asked_before(
    store: work_store.Store,
    refs: list[str],
    new: str,
    *,
    besides: str = "",
    text: str = "",
    chat: str = "",
) -> dict | None:
    """Why a question about ``refs`` isn't asked now, or None: another open
    question covers some of that work (or, about no workstream, asks nearly
    the same as ``text`` in the same chat), or the user said no to it or
    dismissed it in the last day and nothing new came up."""
    # One open question per workstream: a second would ask the user twice.
    pending = store.proposal_about(refs, status="open", besides=besides)
    if pending is None and not refs:
        # About no workstream (a start it would make, or another chat's
        # question): the same words again in that chat are the same question.
        pending = next(
            (
                row
                for row in store.proposals_open()
                if row["id"] != besides
                and not work_store.proposal_refs(row)
                and (row.get("chat") or "") == chat
                and _same_words(row["text"], text)
            ),
            None,
        )
        if pending is not None:
            return {
                "ok": False,
                "id": pending["id"],
                "error": "already_asked",
                "note": f"{pending['id']} asks the user nearly the same and is still open. Wait for their "
                f"answer, or call again with replaces {pending['id']} to reword it with what's new.",
            }
    if pending is not None:
        return {
            "ok": False,
            "id": pending["id"],
            "error": "already_asked",
            "note": f"{pending['id']} about {_listed(work_store.proposal_refs(pending))} is still open. "
            "Wait for the user's answer, or call again with replaces "
            f"{pending['id']} to reword it with what's new.",
        }
    # A no stands for a day unless something new came up. So does a
    # question they took off their list without answering.
    declined, dismissed = _refused(store, refs, text, chat)
    about = "about this work" if refs else "that asked nearly the same"
    if declined is not None and not new:
        return {
            "ok": False,
            "id": declined["id"],
            "error": "declined",
            "note": f"The user declined {declined['id']} {about}. Ask again only with what came "
            "up since, in new, and say it to them; otherwise leave it.",
        }
    if dismissed is not None and not new:
        return {
            "ok": False,
            "id": dismissed["id"],
            "error": "dismissed",
            "note": f"The user dismissed {dismissed['id']} {about} without answering. Ask again only "
            "with what came up since, in new, and say it to them; otherwise leave it.",
        }
    return None
