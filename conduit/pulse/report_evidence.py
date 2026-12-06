"""Render job, closure, calendar and tool evidence for reports."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from . import pulse_dates, pulse_memory
from . import pulse_hermes as hermes
from . import pulse_learning as learning
from . import pulse_ledger as ledger
from . import pulse_report as _runtime
from . import pulse_store as store


def memory_files(home: Path, others: Sequence[tuple[str, Path]] = ()) -> str:
    """This profile's memory files, each within MEMORY_BUDGET, then other
    profiles' files sharing one more MEMORY_BUDGET between them."""
    sources = [("", home, _runtime.MEMORY_BUDGET)]
    if others:
        share = _runtime.MEMORY_BUDGET // (2 * len(others))
        if share >= 200:  # too thin a slice says nothing; leave them out
            sources += [(profile, path, share) for profile, path in others]
    parts = []
    for profile, path, budget in sources:
        for name, label in (
            ("USER.md", "What Hermes knows about the user"),
            ("MEMORY.md", "Hermes's own notes"),
        ):
            try:
                text = (
                    (Path(path) / "memories" / name)
                    .read_text(encoding="utf-8", errors="replace")
                    .strip()
                )
            except OSError:
                continue
            if text:
                where = f", profile {profile}" if profile else ""
                parts.append(
                    f"## {label} ({name}{where})\n"
                    + (text if len(text) <= budget else text[: budget - 1] + "…")
                )
    return "\n\n".join(parts)


def _next_run(job: dict) -> float:
    # ISO times can carry different offsets, so compare instants, not text.
    try:
        return datetime.fromisoformat(str(job.get("next_run_at"))).timestamp()
    except (TypeError, ValueError, OverflowError):
        return float("inf")


def _active_jobs(home: Path) -> list[dict]:
    try:
        data = json.loads((Path(home) / "cron" / "jobs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    if not isinstance(jobs, list):
        return []
    return [
        job
        for job in jobs
        if isinstance(job, dict)
        and job.get("enabled", True)
        and job.get("state") not in ("paused", "completed")
    ]


def cron_jobs(
    home: Path,
    others: Sequence[tuple[str, Path]] = (),
    keys: dict[str, str] | None = None,
    health: dict[str, str] | None = None,
) -> str:
    """Hermes's active cron jobs: a promise with a job behind it is handled,
    unless the job is failing (``job_health``), which covers nothing. With
    ``keys``, each job listed gets a key ("j1"), and ``keys`` maps it to the
    job's lasting subject ("job:<profile>:<id>", pulse_picks). With ``health``,
    that subject maps to what ``job_health`` said of it ("" when its last run
    went fine; a job that hasn't run yet isn't in it),
    so a pick naming the job as failing can be checked against this list
    (pulse_picks.unbacked_failing)."""
    active = [("", job) for job in _active_jobs(home)]
    for profile, path in others:
        active += [(profile, job) for job in _active_jobs(path)]
    if not active:
        return ""
    active.sort(key=lambda entry: _next_run(entry[1]))
    lines = []
    for profile, job in active[: _runtime.MAX_JOBS]:
        when = _runtime._clip(job.get("schedule_display") or "", 60)
        upcoming = job.get("next_run_at")
        failing = job_health(job)
        key = ""
        job_id = str(job.get("id") or "")
        subject = f"job:{profile}:{job_id}" if job_id else ""
        if keys is not None and subject:
            key = f"j{len(keys) + 1} "
            keys[key.strip()] = subject
        # Only a job with a run behind it is known to run fine: one that hasn't
        # run yet (or an older Hermes that keeps no status) says nothing either way.
        if (
            health is not None
            and subject
            and (failing or job.get("last_status") in _runtime.JOB_OK)
        ):
            health[subject] = failing
        lines.append(
            f"- {key}{f'[{profile}] ' if profile else ''}{_runtime._clip(job.get('name') or job.get('id'), 80)} ({when}"
            + (f", next {_runtime._clip(upcoming, 40)}" if upcoming else "")
            + ")"
            + (f" [failing: {failing}]" if failing else "")
            + f": {_runtime._clip(job.get('prompt'), 160)}"
        )
    more = (
        f"\n(and {len(active) - _runtime.MAX_JOBS} more)" if len(active) > _runtime.MAX_JOBS else ""
    )
    return "## Hermes's scheduled jobs\n" + "\n".join(lines) + more


def job_health(job: dict) -> str:
    """How a job has been running, when it's failing: "failed its last 3
    runs: <error>" (Hermes's ``failure_streak``), "last run failed: <error>",
    or "its last message didn't reach the user: <error>" (the run worked, its
    delivery didn't); "" for a job that's running fine or hasn't run yet. An
    older Hermes keeps no streak: the last status alone says it. A status
    this doesn't know is a failure (``JOB_OK``)."""
    status = job.get("last_status")
    if status == "delivery_failed":
        error = _runtime._clip(job.get("last_delivery_error"), _runtime.JOB_ERROR_CLIP)
        return "its last message didn't reach the user" + (f": {error}" if error else "")
    if not isinstance(status, str) or not status or status in _runtime.JOB_OK:
        return ""
    error = _runtime._clip(job.get("last_error"), _runtime.JOB_ERROR_CLIP)
    streak = job.get("failure_streak")
    runs = (
        f"failed its last {streak} runs"
        if isinstance(streak, int) and not isinstance(streak, bool) and streak > 1
        else "last run failed"
    )
    return runs + (f": {error}" if error else "")


# How each close of a done item reads (done_section): memory's from a chat
# ("chat <id> message <n>: <words>") or the Shortcuts inbox ("inbox <event>:
# <words>"), and a follow-up's check ("<CHECKED_BY>: <why>").
_CHAT_CLOSE = re.compile(r"chat \S+ message \d+: (.*)", re.DOTALL)


_CHAT_CLOSED_AT = re.compile(r"chat (\S+) message (\d+): ")


_INBOX_CLOSE = re.compile(r"inbox \S+: (.*)", re.DOTALL)


_CHECK_CLOSE = re.compile(re.escape(learning.CHECKED_BY) + r": (.*)", re.DOTALL)


def done_items(pulse_store: store.PulseStore, since: float) -> list[dict]:
    """What Pulse remembered that got done since ``since``, latest first, at
    most MAX_DONE: closed by the user (Done on a card), by a chat or the
    Shortcuts inbox, or by Pulse's checks. Not a promise or a watch Pulse
    closed by telling the user (pulse_learning.told): the news was that.
    Nor a fact or an interest, which Done only puts away: nothing got done."""
    return pulse_store.done_items(
        since, _runtime.MAX_DONE, skip_kinds=_runtime.UNDONE_KINDS, skip_closer=learning.TOLD_BY
    )


def closed_how(closed_by: Any) -> str:
    """Who or what closed a done item, in a few words for the report."""
    closed_by = closed_by if isinstance(closed_by, str) else ""
    if closed_by == learning.DONE_BY:
        return "the user marked it done on the Pulse screen"
    if closed_by == learning.ACT_DONE_BY:
        return "done in its chat after the user tapped Do it"
    if closed_by in (learning.HELD_DONE_BY, learning.RESTED_DONE_BY):
        return "a chat showed it done"
    for pattern, how in (
        (_CHAT_CLOSE, "a chat showed it done"),
        (_INBOX_CLOSE, "the phone logged it done"),
        (_CHECK_CLOSE, "Pulse's check found it done"),
    ):
        said = pattern.fullmatch(closed_by)
        if said:
            words = _runtime._clip(said.group(1), 160)
            return f'{how}: "{words}"' if pattern is not _CHECK_CLOSE else f"{how}: {words}"
    return "closed as done"


def done_section(items: Sequence[dict], zone: tzinfo) -> tuple[str, dict[int, dict]]:
    """The report's "Done since the last report" for ``items``
    (``done_items``), each with its #number, what it was and how it got
    done, and the items it lists by id (not one past DONE_BUDGET); "" and
    {} for none."""
    lines, listed, used = [], {}, 0
    for item in items:
        where = f", profile {item['profile']}" if item["profile"] else ""
        line = (
            f"- #{item['id']} [{item['kind']}] {_runtime._clip(item['text'], 160)} ({pulse_memory.said_where(item)} "
            f"{_runtime._local(item['valid_from'], zone)}{where}): done {_runtime._local(item['closed_at'], zone)}, "
            f"{closed_how(item['closed_by'])}"
        )
        if used + len(line) > _runtime.DONE_BUDGET:
            break
        lines.append(line)
        listed[item["id"]] = item
        used += len(line) + 1
    return (_runtime.DONE_TITLE + "\n" + "\n".join(lines), listed) if lines else ("", {})


def after_done_section(
    home: Path, items: Sequence[dict], zone: tzinfo, others: Sequence[tuple[str, Path]] = ()
) -> str:
    """For each of ``items`` (``done_section``'s), the newest lines the
    chat that showed it done (and the sessions it continued into) said after
    the line that did; for one done another way (Done on its card, Do it,
    Pulse's checks), its own chat's after the line it came from. At most
    AFTER_DONE_ROWS within AFTER_DONE_PER_ITEM each; "" when none has any.
    So a next step can see the work that came after a done step, which
    memory read and the report's chats leave out. Another profile's only
    from ``others``, the profiles the report reads. Rows written at or
    before the anchor line are left out: compression copies a chat's tail
    into the session it continues in, with new ids and the old times."""
    homes: dict[str, Path] = {"": Path(home), **dict(others)}
    out, used = [], 0
    for item in items:
        closed = _CHAT_CLOSED_AT.match(
            item["closed_by"] if isinstance(item["closed_by"], str) else ""
        )
        chat_id, after_id = (
            (closed.group(1), int(closed.group(2)))
            if closed
            else (item["chat_id"], item["message_id"])
        )
        if not chat_id:
            continue  # from the Shortcuts inbox: no chat
        # Memory can close an item from another profile's chat: the closing
        # chat is in whichever home the report reads holds that row.
        wheres = [homes[item["profile"]]] if item["profile"] in homes else []
        if closed:
            wheres += [path for path in homes.values() if path not in wheres]
        found = None
        for where in wheres:
            try:
                said_at = hermes.row_time(
                    where, chat_id=chat_id, row_id=after_id
                )  # compaction leaves it inactive
                if said_at is not None:
                    found = (
                        where,
                        said_at,
                        hermes.chain_messages(
                            where,
                            chat_id=chat_id,
                            after_id=after_id,
                            max_chars=_runtime.PER_MESSAGE,
                            limit=_runtime.AFTER_DONE_SCAN,
                            said=True,
                        ),
                    )
                    break
            except hermes.HermesUnreadable:
                continue
        if found is None:
            continue
        where, said_at, rows = found
        rows = [
            row
            for row in rows
            if row["timestamp"] > said_at and _runtime._clip(row["content"], _runtime.PER_MESSAGE)
        ][-_runtime.AFTER_DONE_ROWS :]
        lines, size = [], 0
        for row in reversed(rows):  # the newest that fit
            text = _runtime._clip(row["content"], _runtime.PER_MESSAGE)
            line = f"[{_runtime._local(row['timestamp'], zone)}] {'User' if row['role'] == 'user' else 'Hermes'}: {text}"
            if size + len(line) > _runtime.AFTER_DONE_PER_ITEM:
                break
            lines.append(line)
            size += len(line) + 1
        if not lines:
            continue
        block = f"#{item['id']}:\n" + "\n".join(reversed(lines))
        if used + len(block) > _runtime.AFTER_DONE_BUDGET:
            continue
        out.append(block)
        used += len(block) + 1
    return _runtime.AFTER_DONE_TITLE + "\n" + "\n".join(out) if out else ""


def _instant(text: Any) -> float | None:
    """An event's ISO time (phone_store keeps its offset) as an instant;
    None when it can't be read."""
    text = str(text or "").strip()
    try:
        when = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo else None


def ended_events(home: Path, since: float, now: float) -> list[dict]:
    """The timed events on the phone's calendar that ended between ``since``
    and ``now`` (not all-day, cancelled or declined), in the order they
    ended, at most the last MAX_ENDED. None when Conduit shares no calendar
    or it can't be read: the phone's own section says so."""
    try:
        from ...phone_store import store_for as phone_store_for  # ty: ignore[import-not-found]

        phone = phone_store_for(home)[0]
        if not phone.exists():
            return []
        with phone.reader("events") as opened:
            if opened is None:
                return []
            db, device = opened
            return phone.ended_events(db, device["id"], since, now, _runtime.MAX_ENDED)
    except Exception:
        return []


def ended_section(
    pulse_store: store.PulseStore, events: Sequence[dict], zone: tzinfo, now: float
) -> tuple[str, dict[str, dict]]:
    """The report's "Events that ended since the last report" for
    ``events`` (``ended_events``), each with a key (e1, e2...), its time,
    place and people, and what Pulse remembers that relates to it
    (pulse_places.Memories.related, as the morning brief finds it); and
    each key's event. "" and {} for none."""
    if not events:
        return "", {}
    from . import pulse_places as places

    found = places.memories(pulse_store, now) if pulse_store.get("memory") else None
    lines, keys, used, taken = [], {}, 0, set()
    for n, event in enumerate(events, 1):
        key = f"e{n}"
        start, end = _instant(event.get("start")), _instant(event.get("end"))
        when = (
            f"{_runtime._local(start, zone)}\u2013{datetime.fromtimestamp(end, zone):%H:%M}"
            if start is not None and end is not None
            else ""
        )
        # Where it was set, when its own clock differs from the report's (notifier#1159).
        made_in = (
            pulse_dates.elsewhere(
                event.get("start"),
                pulse_dates.in_zone(event.get("start"), zone),
                event.get("time_zone"),
            )
            if when
            else ""
        )
        when += f"; event set in {made_in}" if made_in else ""
        people = [
            str(person.get("name") or "").strip()
            for person in event.get("attendees") or []
            if isinstance(person, dict)
        ]
        people = [name for name in people if name][:6]
        line = (
            f"- {key} {_runtime._clip(event.get('title'), 100) or 'Untitled'}"
            + (f" ({when})" if when else "")
            + (f", at {_runtime._clip(event.get('location'), 80)}" if event.get("location") else "")
            + (f", with {', '.join(_runtime._clip(name, 40) for name in people)}" if people else "")
        )
        related = (
            found.related(*places.event_keys(event), exclude=taken, limit=2)
            if found is not None
            else []
        )
        for item in related:
            taken.add(item["id"])
            line += f"\n  Pulse remembers: #{item['id']} [{item['kind']}] {_runtime._clip(item['text'], 160)}"
        if used + len(line) > _runtime.ENDED_BUDGET:
            break
        lines.append(line)
        keys[key] = event
        used += len(line) + 1
    return (_runtime.ENDED_TITLE + "\n" + "\n".join(lines), keys) if lines else ("", {})


def failed_calls(pulse_store: store.PulseStore, since: float, zone: tzinfo) -> str:
    """Tool calls that failed since ``since``, leaving out the ones nothing
    went wrong in: a command whose non-zero exit it expected, with nothing wrong
    in its output (pulse_ledger.harmless_exit), a call to an app the user hasn't
    connected (pulse_ledger.unset_source), a command the sandbox stopped before
    it ran (pulse_ledger.blocked_by_sandbox), and a call that later went through
    as the very same call (same tool and arguments)."""
    recent = [row for row in pulse_store.recent_outcomes(500) if row["at"] >= since]
    went_through: dict[tuple[str, str], float] = {}
    for row in recent:
        if row["status"] == "ok" and row.get("args_digest"):
            key = (row["tool"], row["args_digest"])
            went_through[key] = max(went_through.get(key, 0.0), row["at"])
    rows = [
        row
        for row in recent
        if row["status"] == "error"
        and not ledger.harmless_exit(row)
        and not ledger.unset_source(row)
        and not ledger.blocked_by_sandbox(row)
        and went_through.get((row["tool"], row.get("args_digest") or ""), 0.0) <= row["at"]
    ]
    if not rows:
        return ""
    lines = [f"- {ledger.line(row)}" for row in rows[: _runtime.MAX_FAILURES]]
    more = (
        f"\n(and {len(rows) - _runtime.MAX_FAILURES} more)"
        if len(rows) > _runtime.MAX_FAILURES
        else ""
    )
    return (
        f"## Tool calls that failed since {_runtime._local(since, zone)}\n"
        + "\n".join(lines)
        + more
    )
