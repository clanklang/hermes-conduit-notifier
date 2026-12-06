"""Pulse notification text and structured push payloads."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, cast

from ... import compaction_skip  # ty: ignore[import-not-found]
from . import pulse as _runtime
from . import pulse_brief as brief
from . import pulse_candidates as candidates
from . import pulse_followup as followup
from . import pulse_hours as hours
from . import pulse_picks
from . import pulse_places as places
from . import pulse_push as push
from . import pulse_store as store
from .turn_hooks import _turn_attempt, is_pulse_turn


def _run_picks(pulse_store: store.PulseStore, attempt: dict) -> list[dict] | None:
    """The picks of the candidate list a report attempt says, in order; None
    for a report the turn picked itself (no list behind it)."""
    rows = pulse_store.run_candidates(str(attempt["item_id"])) if attempt["item_id"] else []
    return candidates.picks(rows) if rows else None


def _run_closes(pulse_store: store.PulseStore, attempt: dict, now: float) -> list[int]:
    """The open cards any pick of a report attempt's list closes, whether
    that pick came up or not: decide let a new pick about the same subject
    through on it (pulse_candidates.decide), so the close is applied too."""
    rows = pulse_store.run_candidates(str(attempt["item_id"])) if attempt["item_id"] else []
    return pulse_picks.closed_in(
        pulse_store,
        [(pulse_picks.loads(row.get("pick")), str(row.get("subject") or "")) for row in rows],
        now,
    )


def _pushed_picks(attempt: dict | None) -> list[dict] | None:
    """A report turn's picks that came up as a push (pulse_candidates.levels;
    one journaled before levels were counts as one, as every item rode its
    report's push then); None for a report with no candidate list behind
    it. Raises when Pulse's store can't be read."""
    picked = _runtime._run_picks(_runtime.open_store(), cast(dict, attempt))
    if picked is None:
        return None
    return [
        pick
        for pick, level in zip(picked, candidates.levels(picked), strict=False)
        if level in ("push", "")
    ]


def _report_lines(picks: list[dict] | None) -> list[tuple[str, str, int | None]]:
    """The pushed picks as lines; none for a report with no candidate list
    behind it (its words aren't read back)."""
    return candidates.lines(picks) if picks else []


def pushes(session_id: str, turn_id: Any, response: Any = None) -> bool:
    """Whether a Pulse turn's reply goes to the phone like any reply: a
    follow-up, the morning brief or a pick held for a place does (it's news
    for the user), and so does a report with something that came up as a
    push (``_pushed_picks``: a report whose picks all came up quieter lands
    as cards only); a probe doesn't."""
    if compaction_skip.notice(response):
        return False  # Hermes' status line: compaction ended the turn before the model ran
    attempt = _turn_attempt(session_id, turn_id)
    kind = attempt["kind"] if attempt else ""
    if kind == _runtime.REPORT:
        try:
            return bool(_pushed_picks(attempt))
        except Exception:
            _runtime.logger.debug(
                "conduit_push: Pulse couldn't read the report's picks", exc_info=True
            )
            return True
    return kind in (_runtime.FOLLOWUP, _runtime.BRIEF, _runtime.MOMENT)


def push_copy(session_id: str, turn_id: Any, response: Any) -> dict[str, Any]:
    """What a Pulse turn's push says, as push_event takes it: titled by
    what it is, not by Pulse's hidden chat. A report's body is its items
    that came up as a push (``_pushed_picks``), one after another, without
    the numbers, kinds and remembered-item refs that are for the cards, and
    ``count`` says how many there are (two or more). Then how it goes
    (``_push_how``): its "level", and a private one's "private" and body.
    When a Pulse turn's attempt or a report's picks can't be read here
    (``pushes`` read them a moment before), it fails closed as ``_push_how``
    does: it says only that Pulse has something, with no level."""
    attempt = _turn_attempt(session_id, turn_id)
    kind = attempt["kind"] if attempt else ""
    response = response if isinstance(response, str) else ""
    try:
        picks = _pushed_picks(attempt) if kind == _runtime.REPORT else None
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse couldn't read the report's picks", exc_info=True)
        return _unread_copy()  # a pick may be private where the reply's words don't say so
    lines = _report_lines(picks) if kind == _runtime.REPORT else []
    if lines:
        copy = {
            "title_label": "pulse.noticed",
            "title": "Pulse noticed something",
            "body": " · ".join(" ".join(text.split()) for _, text, _ in lines),
        }
        if len(lines) > 1:  # one thing is "something", with no count
            copy.update(title=f"Pulse noticed {len(lines)} things", count=len(lines))
    else:
        label, title = _runtime.PUSH_TITLES.get(kind, ("response.ready", "Pulse"))
        copy = {
            "title_label": label,
            "title": title,
            "body": brief.summary_line(response) if kind == _runtime.BRIEF else response,
        }
    if attempt:
        return {**copy, **_push_how(attempt, copy["body"], picks or [])}
    if is_pulse_turn(session_id, turn_id):  # what it is can't be read, so its words stay home
        return _unread_copy()
    return copy


def _unread_copy() -> dict[str, Any]:
    """A Pulse push whose turn or picks can't be read: only that Pulse has
    something, with no level."""
    return {
        "title_label": "pulse.noticed",
        "title": "Pulse noticed something",
        "private": True,
        "body": push.PRIVATE_BODY,
    }


def _push_how(attempt: dict, body: str, picks: list[dict]) -> dict[str, Any]:
    """How a Pulse turn's push goes (pulse_push): its "level" (a place's
    moment, a follow-up that can't wait, a report's quiet picks, and whether
    the phone says the user is busy), and, with Hide private reminders on,
    for a private one (its words, its item, its picks or its held card),
    "private" and the private body in place of its words. When Pulse's store
    can't be read it fails closed, with no level: a follow-up's or a
    moment's push, or one with a pick on a remembered item or a date, is
    private, as are private words, and Hide private reminders counts as on."""
    try:
        pulse_store = _runtime.open_store()
        home = Path(_runtime.get_hermes_home())
        now = time.time()
        timing: dict[str, Any] = {}
        item = card = None
        if attempt["kind"] == _runtime.FOLLOWUP:
            _, _, number = str(attempt["item_id"] or "").rpartition("-f")
            item = pulse_store.item(int(number)) if number.isdigit() else None
            row = pulse_store.followup(item["id"]) if item else None
            timing = followup.followup_timing(row) if row else {}
        elif attempt["kind"] == _runtime.MOMENT:
            card = places.attempt_card(pulse_store, str(attempt["item_id"] or ""))
        level = push.level(
            pulse_store,
            moment=attempt["kind"] == _runtime.MOMENT or bool(timing.get("moment")),
            cant_wait=timing.get("urgent") is True or timing.get("cant_wait") is True,
            quiet=attempt["kind"] == _runtime.REPORT and push.quiet_picks(picks),
            busy=hours.busy(home, now),
            zone=_runtime.report_zone(pulse_store, home, now),
            now=now,
        )
        private = (
            push.private_words(body)
            or push.private_item(item)
            or any(push.private_row(pulse_store, pick) for pick in picks)
            or (
                card is not None
                and (
                    places.held(card).get("private") is True
                    or push.private_words(card["news"])
                    or push.private_words(card["title"])
                )
            )
        )
        hide = push.hides_private(pulse_store)
    except Exception:
        _runtime.logger.debug("conduit_push: Pulse couldn't tell how its push goes", exc_info=True)
        # What the push rests on can't be read, so its words stay home.
        level, hide = "", True
        private = (
            attempt["kind"] in (_runtime.FOLLOWUP, _runtime.MOMENT)
            or push.private_words(body)
            or any(push.private_row(None, pick) for pick in picks)
        )
    how = {"level": level} if level else {}
    return {**how, "private": True, "body": push.PRIVATE_BODY} if private and hide else how
