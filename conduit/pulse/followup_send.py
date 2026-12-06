"""Choose a follow-up delivery slot and destination."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from . import pulse_followup as _runtime
from . import pulse_hermes as hermes
from . import pulse_hours as hours
from . import pulse_learning as learning
from . import pulse_picks
from . import pulse_prefs as prefs
from . import pulse_report as report
from . import pulse_store as store


def _reminders_today(pulse_store: store.PulseStore, now: float) -> list[float]:
    told = pulse_store.get(_runtime.REMINDERS_TOLD)
    return sorted(
        at
        for at in (told if isinstance(told, list) else [])
        if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < 86400.0
    )


def _count_reminder(pulse_store: store.PulseStore, now: float) -> None:
    """Counts a reminder that goes whatever the day's count: one for a place."""
    pulse_store.set(_runtime.REMINDERS_TOLD, [*_reminders_today(pulse_store, now), now])


def mute(pulse_store: store.PulseStore, item: dict, row: dict, now: float) -> bool:
    """Closes the item when a "not relevant" rule covers its chat; whether it did."""
    rule = learning.muted_by(pulse_store, _runtime.FOLLOWUP, item["profile"], item["chat_id"])
    if rule is None:
        return False
    closed = pulse_store.close_item(
        item["id"], status="cancelled", closed_by=f"pulse rule {rule['id']}"
    )
    pulse_store.decide_followup(
        item["id"],
        decision=_runtime.MUTED if closed else "closed",
        news=row["news"],
        why=f'you asked for no updates about "{rule["value"]}"'[: _runtime.WHY_LIMIT],
        checks=int(row["checks"]),
        next_check_at=None,
        now=now,
    )
    return True


def text_for(item: dict, followup: dict, *, title: str, zone: tzinfo) -> Callable[[str], str]:
    said = _runtime._local(float(item["valid_from"]), zone)
    text = {_runtime.COMMITMENT: _runtime.COMMITMENT_TEXT, _runtime.WATCH: _runtime.WATCH_TEXT}.get(
        item["kind"], _runtime.TEXT
    )
    if item.get("asked") and item["kind"] == _runtime.COMMITMENT:
        text = _runtime.ASKED_TEXT if item["chat_id"] else _runtime.ASKED_SCREEN_TEXT
    return lambda tag: text.format(
        tag=tag,
        title=_runtime._clip(title, 80),
        said=said,
        text=_runtime._clip(item["text"], 300),
        evidence=_runtime._clip(item["evidence"], 300),
        news=followup["news"],
    )


def chat_title(home: Path, item: dict) -> str:
    """The title of the chat an item came from; "" for one from no chat (a
    deadline from the Shortcuts inbox)."""
    if not item["chat_id"]:
        return ""
    where = _runtime.home_for(home, item["profile"])
    try:
        chat = hermes.chat_by_id(where, item["chat_id"]) if where is not None else None
    except hermes.HermesUnreadable:
        chat = None
    title = (chat.title if chat else "") or "Untitled chat"
    return f"[{item['profile']}] {title}" if item["profile"] else title


def attempt_item_id(item_id: int) -> str:
    """A fresh id per attempt, random first: the turn's tag is made from its
    start, so a tag can't be guessed from the item's number."""
    return f"{secrets.token_hex(4)}-f{item_id}"


def attempts_of(pulse_store: store.PulseStore, item_id: int) -> list[dict]:
    return pulse_store.attempts_for_suffix(f"-f{item_id}")


def next_send(
    pulse_store: store.PulseStore,
    now: float,
    home: Path | None = None,
    *,
    quiet: bool = False,
    zone: tzinfo | None = None,
) -> tuple[dict, dict, int] | None:
    """The follow-up to send now, its item and the attempt number: the
    oldest ``tell`` whose last attempt failed long enough ago, or none.
    Each ``tell`` comes up at its own level (``item_level``: what the user
    did with earlier follow-ups, within the level they set); below "push"
    nothing is sent: it becomes a card in the Pulse screen (or waits for
    the brief) instead, and so does a push due while it's ``quiet``
    (pulse_quiet): held for the first brief after. A push waits for its
    time in ``zone`` (``_timed``)."""
    ceiling = learning.level(pulse_store, _runtime.FOLLOWUP)
    if ceiling == "off":
        return None
    learned: prefs.Learned | None = (
        None  # read once a follow-up needs it (fitted when the signals change)
    )
    nudge = learning.nudge(pulse_store)
    for followup in pulse_store.followups_to_tell():
        item = pulse_store.item(followup["item_id"])
        attempts = attempts_of(pulse_store, followup["item_id"])
        if (
            item is None or item["status"] != "open" or item["superseded_at"] is not None
        ) and not any(
            row["state"] in store.IN_FLIGHT or row["state"] == store.DELIVERED for row in attempts
        ):
            # Forgotten, replaced or closed by the chat before it went out.
            pulse_store.decide_followup(
                followup["item_id"],
                decision="closed",
                news=followup["news"],
                why=followup["why"],
                checks=followup["checks"],
                next_check_at=None,
                now=now,
            )
            continue
        if any(row["state"] in store.IN_FLIGHT for row in attempts):
            return None  # one follow-up in flight at a time
        if any(row["state"] == store.DELIVERED for row in attempts):
            continue  # settle() closes it
        assert item is not None
        if mute(pulse_store, item, followup, now):
            continue
        if learned is None:
            learned = pulse_store.learned(now)
        timing = _runtime._this_try(followup)
        moment = timing.get("moment")
        # A reminder for a place the user just got to comes up at least on
        # the screen, up to the level the user set, and is never held for
        # the brief or a better time: by then they've left. Its time was
        # checked as they got there (pulse_places.not_now).
        loudness = item_level(
            item, learned, nudge=nudge, ceiling=ceiling, now=now, floor=bool(moment)
        )
        if moment:
            if loudness == "push" and now - float(moment.get("at") or 0) > _runtime.MOMENT_FRESH_S:
                loudness, timing = "screen", {**timing, "late": True}
        elif quiet and loudness == "push":
            loudness, timing = "brief", {**timing, "held": QUIET}
        if loudness == "push":
            if len(attempts) >= _runtime.TRIES or (
                attempts and now - attempts[-1]["updated_at"] < _runtime.RETRY_S
            ):
                continue
            if zone is not None and not moment:
                loudness, timing = _timed(
                    pulse_store, item, followup, now=now, zone=zone, home=home
                )
                if loudness is None:
                    continue
        if loudness != "push":  # a push that failed earlier becomes a card instead of trying again
            _told(pulse_store, item, followup, now, loudness, home, timing=timing)
            continue
        if timing != _runtime.followup_timing(followup):
            # What held it, for the card once it's delivered (settle).
            pulse_store.decide_followup(
                followup["item_id"],
                decision="tell",
                news=followup["news"],
                why=followup["why"],
                checks=followup["checks"],
                next_check_at=None,
                now=now,
                timing=timing,
            )
        return item, followup, len(attempts) + 1
    return None


def _timed(
    pulse_store: store.PulseStore,
    item: dict,
    followup: dict,
    *,
    now: float,
    zone: tzinfo,
    home: Path | None,
) -> tuple[str | None, dict[str, Any]]:
    """When a follow-up's push goes (pulse_hours), and its timing as it
    stands: "push" now; "brief" when it's held for the morning brief; None
    while it waits, held for its time (TIMED: checked again then) or while
    the user is busy; "screen" when that took over BUSY_MAX_S."""
    timing = _runtime._this_try(followup)
    due_end = _due_end(pulse_store, item, zone)
    found = hours.timing(
        pulse_store,
        zone,
        now,
        brief_at=_next_brief(pulse_store, zone, now),
        closed=learning.closed_parts(pulse_store, _runtime.FOLLOWUP),
        when=str(timing.get("when") or hours.ANY),
        due_end=due_end,
        urgent=timing.get("urgent") is True,
    )
    if found.action == hours.BRIEF:
        return "brief", {**timing, "held": found.held_by}
    # Unless it goes once the user is free, an earlier wait while busy isn't its Why?.
    calm = {key: value for key, value in timing.items() if not key.startswith("busy")}
    if found.action == hours.HOLD:
        until = found.until if found.until is not None else now
        timing = {
            **calm,
            "held": found.held_by,
            "held_until": until,
            "held_clock": datetime.fromtimestamp(until, zone).strftime("%H:%M"),
        }
        pulse_store.decide_followup(
            followup["item_id"],
            decision=_runtime.TIMED,
            news=followup["news"],
            why=followup["why"],
            checks=followup["checks"],
            next_check_at=until,
            now=now,
            timing=timing,
        )
        return None, timing
    if found.cant_wait:
        timing = {
            key: value for key, value in calm.items() if key not in ("held_until", "held_clock")
        }
        return "push", {**timing, "held": found.held_by, "cant_wait": True}
    if timing.get("urgent") is True:
        return "push", calm
    busy = hours.busy(home, now)
    if busy is None:
        return "push", timing
    what, until = busy
    if due_end is not None and now < due_end <= (
        now + hours.BUSY_MAX_S if until is None else until
    ):
        return "push", calm  # due before the user is free
    since = timing.get("busy_since")
    since = float(since) if isinstance(since, (int, float)) and not isinstance(since, bool) else now
    if (until is not None and until - now > hours.BUSY_MAX_S) or now - since >= hours.BUSY_MAX_S:
        return "screen", {**timing, "busy_long": what}
    if timing.get("busy") != what or timing.get("busy_since") != since:
        timing = {**timing, "busy": what, "busy_since": since}
        pulse_store.decide_followup(
            followup["item_id"],
            decision="tell",
            news=followup["news"],
            why=followup["why"],
            checks=followup["checks"],
            next_check_at=None,
            now=now,
            timing=timing,
        )
    return None, timing


def _next_brief(pulse_store: store.PulseStore, zone: tzinfo, now: float) -> float:
    from . import pulse_brief as brief

    return report.next_time(now, zone, pulse_store.get("brief_time") or brief.DEFAULT_TIME)


def _due_end(pulse_store: store.PulseStore, item: dict, zone: tzinfo) -> float | None:
    """When an item stops being of use, if it's due (pulse_hours.due_end;
    "T" in the date as said: a time was given)."""
    due = _due(item)
    return (
        None
        if due is None
        else hours.due_end(pulse_store, zone, due, timed="T" in str(item.get("due") or ""))
    )


# A follow-up is a floor (it comes up at least on the Pulse screen, whatever
# learning says) when it's a promise Hermes made that's overdue, or a
# commitment due within FLOOR_S either side of now.
FLOOR_S = 86400.0


def _due(item: dict) -> float | None:
    due = item.get("due_at")
    return float(due) if isinstance(due, (int, float)) and not isinstance(due, bool) else None


def item_attrs(item: dict, now: float) -> dict[str, str]:
    """A follow-up's attributes as learning sees them (pulse_prefs.attributes):
    the follow-ups' kind, its chat, and how soon it's due."""
    return prefs.attributes(
        _runtime.FOLLOWUP,
        prefs.place(item["profile"], item["chat_id"]),
        prefs.band(_due(item), now),
    )


def item_level(
    item: dict, learned: prefs.Learned, *, nudge: str, ceiling: str, now: float, floor: bool = False
) -> str:
    """How loudly a follow-up the check decided to tell comes up: its score
    (pulse_prefs.score: what learning adds for follow-ups from its chat and
    of its timing, as a pick) gives push, the screen or the brief
    (``FLOOR_S``: a floor never goes below the screen), at most
    ``ceiling``, the level the user set. It's news now, so it's as loud as
    something due soon whatever its due date, which counts for what's
    learned about timing: with nothing learned it pushes at every nudge
    level, as follow-ups did before learning. ``floor``: it's one anyway
    (a reminder for a place the user just got to)."""
    due = _due(item)
    attrs = item_attrs(item, now)
    floor = floor or (
        due is not None
        and (
            due < now
            if item["kind"] == _runtime.PROMISE
            else item["kind"] == _runtime.COMMITMENT and abs(due - now) <= FLOOR_S
        )
    )
    level = prefs.level(
        prefs.score(learned, attrs),
        prefs.SOON,
        loud=learned.loudness(_runtime.FOLLOWUP),
        nudge=nudge,
        floor=floor,
        lowest="brief",
    )
    return prefs.quieter(level, ceiling)


# What held a push on a quiet day (pulse_quiet), as followup_timing keeps it.
QUIET = "quiet"


PART_WORDS = {
    hours.MORNING: "the morning",
    hours.MIDDAY: "the middle of the day",
    hours.EVENING: "the evening",
    hours.NIGHT: "the night",
}


WHEN_WORDS = {
    hours.OFFICE_HOURS: "office hours",
    hours.MORNING: "the morning",
    hours.EVENING: "the evening",
}


# What kept the user busy (pulse_hours.busy): what a push waited for, and what took too long.
BUSY_WORDS = {
    hours.EVENT: ("your event ended", "your calendar was busy"),
    hours.DRIVING: ("you'd stopped driving", "you were driving"),
    hours.FOCUS: ("your Focus ended", "your Focus held calls"),
}


def held_note(timing: dict[str, Any], loudness: str) -> str:
    """What a follow-up's card adds to its Why? about when it came
    (``timing``, as next_send left it): what held it and until when, what
    it waited for, or what it went in spite of. "" for nothing."""
    held = str(timing.get("held") or "")
    kind, _, value = held.partition(":")
    part = PART_WORDS.get(value, value)
    when = WHEN_WORDS.get(value, value)
    notes = []
    if loudness == "brief" and held:
        notes.append(
            "Held for the morning brief: "
            + (
                "it came during your quiet time."
                if held == QUIET
                else "it came up at night."
                if held == hours.NIGHT
                else f"you said {part} was the wrong time for these."
                if kind == "part"
                else f"it's for {when}."
            )
        )
    elif timing.get("cant_wait") is True and held:
        notes.append(
            "Sent at night: it couldn't wait for the morning."
            if held == hours.NIGHT
            else f"Sent in {part}, which you said was the wrong time for these: it couldn't wait."
            if kind == "part"
            else f"Sent now, though it's for {when}: it couldn't wait."
        )
    elif timing.get("held_clock") and held:
        clock = timing["held_clock"]
        notes.append(
            f"Held until {clock}, since it came up at night."
            if held == hours.NIGHT
            else f"Held until {clock}, since you said {part} was the wrong time for these."
            if kind == "part"
            else f"Held until {clock}, for {when}."
        )
    busy = BUSY_WORDS.get(str(timing.get("busy_long") or timing.get("busy") or ""))
    if busy and loudness == "screen" and timing.get("busy_long"):
        notes.append(f"Shown without a notification: {busy[1]} for over three hours.")
    elif busy and loudness == "push":
        notes.append(f"Waited until {busy[0]}.")
    moment = timing.get("moment")
    if isinstance(moment, dict) and moment.get("words"):
        words = _runtime._clip(moment["words"], 60)
        notes.insert(
            0,
            f"You said this for {words}, and you just arrived."
            if moment.get("on") == "arrive"
            else f"You said this for leaving {words}, and you just left.",
        )
        if loudness == "screen" and timing.get("late") is True:
            notes.append("Shown without a notification: it couldn't go out while you were there.")
    return " ".join(notes)


def _told(
    pulse_store: store.PulseStore,
    item: dict,
    followup: dict,
    now: float,
    loudness: str,
    home: Path | None,
    *,
    timing: dict[str, Any] | None = None,
    looked: Sequence[str] = (),
) -> None:
    """A follow-up reached the user (delivered, or a card at ``loudness``):
    its card, then the promise closes, or, for the week-old "still want
    it?", stays open for one last check. ``timing``: what held it, for its
    Why? (``held_note``); the row's when not given. ``looked``: what the
    turn that told it looked up (pulse_tools labels)."""
    attrs = item_attrs(item, now)
    why = followup["why"].rstrip()
    note = held_note(_runtime.followup_timing(followup) if timing is None else timing, loudness)
    if note:
        why = f"{why}{'' if not why or why[-1] in '.!?…' else '.'} {note}".strip()
    # The week-old ask names what it's about; the follow-up row keeps STALE_NEWS as its mark.
    news = (
        _runtime.stale_news(item.get("text"), item.get("kind") or "")
        if followup["news"] == _runtime.STALE_NEWS
        else followup["news"]
    )
    pick = (
        pulse_picks.loads(followup.get("pick")) if followup["news"] != _runtime.STALE_NEWS else None
    )
    if pick is not None:
        pulse_picks.count(
            pulse_store,
            now,
            [f"shape:{pick.get('shape')}"]
            + ([f"plain:{pick['dropped']}"] if pick.get("dropped") else []),
        )
    learning.add_card(
        pulse_store,
        kind=_runtime.FOLLOWUP,
        item=item,
        level_name=loudness,
        news=news,
        why=why,
        chat_title=chat_title(home, item) if home is not None else "",
        now=now,
        learned=pulse_store.learned(now).factor(attrs),
        place=attrs["place"],
        band=attrs["band"],
        looked=looked,
        pick=pick,
    )
    if (
        followup["news"] == _runtime.STALE_NEWS
        and item["status"] == "open"
        and item["superseded_at"] is None
    ):
        # The ask is done with: news from the last check gets its own attempts.
        pulse_store.retire_attempts(f"-f{item['id']}")
        pulse_store.decide_followup(
            followup["item_id"],
            decision=_runtime.ASKED,
            news=followup["news"],
            why=followup["why"],
            checks=followup["checks"],
            next_check_at=now + _runtime.BACKOFF_S[-1],
            now=now,
        )
        return
    # Closed by the user (or the chat) while it was on its way: the item says so, not "told".
    # A reminded commitment isn't done, only reminded: memory's "done" needs the chat to show it.
    status, by = (
        (_runtime.REMINDED, "pulse reminder")
        if item["kind"] == _runtime.COMMITMENT
        else ("done", learning.TOLD_BY)
    )
    told = pulse_store.close_item(
        followup["item_id"],
        status=status,
        closed_by=by if loudness == "push" else f"{by} ({loudness})",
    )
    pulse_store.decide_followup(
        followup["item_id"],
        decision=(
            {"push": "told", "screen": "shown", "brief": "held"}.get(loudness, "shown")
            if told
            else "closed"
        ),
        news=followup["news"],
        why=followup["why"],
        checks=followup["checks"],
        next_check_at=None,
        now=now,
    )


def settle(pulse_store: store.PulseStore, now: float, home: Path | None = None) -> None:
    """Closes the promises whose follow-up was delivered, and marks the ones
    that ran out of tries (`pulse followups` shows both)."""
    for followup in pulse_store.followups_to_tell():
        attempts = attempts_of(pulse_store, followup["item_id"])
        delivered = [row for row in attempts if row["state"] == store.DELIVERED]
        if delivered:
            item = pulse_store.item(followup["item_id"])
            if item is None:
                pulse_store.decide_followup(
                    followup["item_id"],
                    decision="closed",
                    news=followup["news"],
                    why=followup["why"],
                    checks=followup["checks"],
                    next_check_at=None,
                    now=now,
                )
                continue
            _told(
                pulse_store,
                item,
                followup,
                now,
                "push",
                home,
                looked=[
                    label for row in delivered for label in store.looked_labels(row.get("looked"))
                ],
            )
        elif len(attempts) >= _runtime.TRIES and all(
            row["state"] not in store.IN_FLIGHT for row in attempts
        ):
            # Out of memory's open promises, so it isn't counted or reported as open; the journal says why.
            expired = pulse_store.close_item(
                followup["item_id"], status="expired", closed_by="pulse follow-up not delivered"
            )
            pulse_store.decide_followup(
                followup["item_id"],
                decision="undelivered" if expired else "closed",
                news=followup["news"],
                why=f"{followup['why']} (not delivered after {_runtime.TRIES} tries: "
                f"{attempts[-1]['detail']})"[: _runtime.WHY_LIMIT],
                checks=followup["checks"],
                next_check_at=None,
                now=now,
            )


def describe(row: dict, item: dict | None, zone: tzinfo) -> str:
    what = _runtime._clip(item["text"], 100) if item else f"item {row['item_id']}"
    state = row["decision"] or "waiting"
    if row["decision"] == _runtime.PLACE and item and row.get("next_check_at"):
        due = _runtime.followup_timing(row).get("moment")
        state += f" ({_runtime._clip(item.get('place_words'), 40)})"
        when = ", checking now" if due else f", until {_runtime._local(row['next_check_at'], zone)}"
    else:
        when = (
            f", next check {_runtime._local(row['next_check_at'], zone)}"
            if row.get("next_check_at")
            else ""
        )
    why = f": {row['why']}" if row.get("why") else ""
    return f"#{row['item_id']} {what}  [{state}{when}]{why}"
