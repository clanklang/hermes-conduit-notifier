"""Read recent conversations and phone events for Pulse reports."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Sequence
from datetime import tzinfo
from pathlib import Path
from typing import Any

from . import pulse_dates, pulse_memory
from . import pulse_hermes as hermes
from . import pulse_report as _runtime
from . import pulse_store as store
from .report_schedule import zone_for

INBOX_BUDGET = 2_000

CHATS_BUDGET = 12_000


def profile_homes(home: Path) -> list[tuple[str, Path]]:
    """Every Hermes profile beside ``home`` that has chats, as (name, home):
    the default profile is the root, named ones live in its profiles/
    folder. Bot Mode's bots are profiles, so this is where their chats are."""
    home = Path(home)
    root = home.parent.parent if home.parent.name == "profiles" else home
    try:
        named = sorted(path for path in (root / "profiles").iterdir() if path.is_dir())
    except OSError:
        named = []
    found, seen = [], {home.resolve()}
    for name, path in [("default", root)] + [(path.name, path) for path in named]:
        if path.resolve() not in seen and (path / hermes.STATE_DB).exists():
            seen.add(path.resolve())
            found.append((_runtime._clip(name, 40), path))  # a folder name goes into the context
    return found


def read_homes(
    pulse_store: store.PulseStore,
    home: Path,
    profiles: str | None = None,
    left_out: Sequence[str] | None = None,
) -> list[tuple[str, Path]]:
    """The other profiles Pulse reads, as (name, home): none when it reads
    only its own (`report_profiles` "this"), else every one `profile_homes`
    finds but those left out by name (`report_excluded`, issue 3241).
    ``profiles`` and ``left_out`` stand in for the two settings, for a
    caller that read them already."""
    if (pulse_store.get("report_profiles") if profiles is None else profiles) != "all":
        return []
    without = set(pulse_store.excluded_profiles() if left_out is None else left_out)
    return [(name, path) for name, path in profile_homes(home) if name not in without]


def their_home_chat(home: Path) -> str:
    """Another profile's own Pulse home chat, so its reports aren't read
    as chats: the one its store names, else the one titled like Pulse's.
    "" when it has none."""
    try:
        if (Path(home) / store.DB_NAME).exists():
            theirs = store.open_store(home)
            chosen, title = theirs.get("home_session_key"), theirs.get("home_title") or "Pulse"
        else:
            chosen, title = "", store.DEFAULTS["home_title"]
        if chosen:
            return chosen
        chats = hermes.find_home_chat(home, title)
    except (hermes.HermesUnreadable, sqlite3.Error):
        return ""
    return chats[0].chat_id if chats else ""


def recent_chats(
    home: Path,
    *,
    home_chat_id: str,
    since: float,
    zone: tzinfo,
    others: Sequence[tuple[str, Path]] = (),
    budget: int = CHATS_BUDGET,
    read: dict[tuple[str, str], int] | None = None,
    read_since: float = 0.0,
    keys: dict[str, tuple[str, str]] | None = None,
    handoffs: Sequence[tuple[float, str]] = (),
) -> str:
    """User and assistant text since ``since``, per chat, most recent chat
    first. Not the home chat, cron runs or hidden rows. Chats from ``others``
    (other profiles) are labelled with the profile's name. Rows after
    ``read_since`` up to a chat's ``read`` mark are left out: memory read them.
    With ``keys``, each chat shown gets a short key after its title ("c1"),
    filled in as key -> (profile, chat id), so a model can say where
    something came from. A reminder from Pulse the user sent on with Do it,
    and Hermes's answer to it, are marked as memory marks them
    (pulse_memory.handoffs_in over ``handoffs``)."""
    chats: dict[tuple[str, str], dict[str, Any]] = {}
    sources = [("", home, home_chat_id)] + [
        (name, path, their_home_chat(path)) for name, path in others
    ]
    for profile, path, exclude in sources:
        try:
            rows = hermes.recent_messages(path, exclude_chat=exclude, since=since)
            by_chat: dict[str, list[Any]] = {}
            for row in rows:
                by_chat.setdefault(row["chat_id"], []).append(row)
            # Over every row, memory's too, so an answer left in keeps the
            # mark of a reminder left out.
            marks = {
                chat_id: pulse_memory.handoffs_in(path, chat_id, chat_rows, handoffs)
                for chat_id, chat_rows in by_chat.items()
            }
        except hermes.HermesUnreadable:
            if not profile:
                raise
            continue  # another profile's chats are a bonus, not a reason to fail
        for row in rows:
            if (
                read
                and row["timestamp"] > read_since
                and row["id"] <= read.get((profile, row["chat_id"]), 0)
            ):
                continue  # memory read it (or gave up on it after failed reads): out of the report
            title = row["title"] or "Untitled chat"
            chat = chats.setdefault(
                (profile, row["chat_id"]),
                {
                    "title": f"[{profile}] {title}" if profile else title,
                    "rows": [],
                    "lines": [],
                    "last": 0.0,
                    "marked": marks[row["chat_id"]],
                },
            )
            chat["rows"].append(row)
    for chat in chats.values():
        marked = chat["marked"]
        for row in chat["rows"]:
            text = _runtime._clip(row["content"], _runtime.PER_MESSAGE)
            if not text:
                continue
            who = "User" if row["role"] == "user" else "Hermes"
            if row["id"] in marked:
                who += (
                    " (Pulse's reminder)"
                    if row["role"] == "user"
                    else " (answering Pulse's reminder)"
                )
            chat["lines"].append(f"[{_runtime._local(row['timestamp'], zone)}] {who}: {text}")
            chat["last"] = max(chat["last"], row["timestamp"])
    chats = {where: chat for where, chat in chats.items() if chat["lines"]}
    out, used = [], 0
    for where, chat in sorted(chats.items(), key=lambda entry: entry[1]["last"], reverse=True):
        key = f"c{len(out) + 1}"
        title = (
            f"### {_runtime._clip(chat['title'], 80)}{f' ({key})' if keys is not None else ''}\n"
        )
        # The chat's own budget, or what's left when that's less, so the
        # last chat that gets in keeps its newest lines.
        room = min(_runtime.PER_CHAT_BUDGET, budget - used - len(title))
        lines, size = [], 0
        for line in reversed(chat["lines"]):  # the newest that fit
            if size + len(line) > room:
                break
            lines.append(line)
            size += len(line) + 1
        if not lines:
            continue  # this chat's newest line doesn't fit; an older chat's may
        block = title + "\n".join(reversed(lines))
        out.append(block)
        if keys is not None:
            keys[key] = where
        used += len(block) + 2  # with the blank line that joins it to the next
    if chats and not out:
        return "(Chats left out: no room in this report.)"
    return "\n\n".join(out)


def phone_context(
    home: Path,
    now: float,
    *,
    reminders: dict[str, dict] | None = None,
    events: dict[str, dict] | None = None,
    upcoming: list[dict] | None = None,
    leave_out: Callable[[str, list[dict]], Collection[int]] | None = None,
    zone: tzinfo | None = None,
) -> tuple[str, str | None]:
    """Calendar and open reminders from the phone sync, and the phone's time
    zone. Empty when Conduit shares neither. Each entry's start is told in
    ``zone`` (the zone the report's own times use; the phone's when not given),
    not in the zone the event was made in.  ``leave_out`` ("event" or
    "reminder", and those read) gives which of them to leave out, by their
    place in that list, as on cards already (ON_CARDS says how many). With ``reminders``, each open
    reminder gets a key ("r1"), and ``reminders`` maps it to the reminder;
    with ``events``, each calendar entry listed gets one ("v1") the same
    way. ``upcoming`` gains every entry in the next EVENT_MATCH_DAYS, listed
    or not."""
    try:
        from ...phone_store import store_for as phone_store_for  # ty: ignore[import-not-found]
    except Exception:
        return "", None
    phone = phone_store_for(home)[0]
    if not phone.exists():
        return "", None
    parts, zone_name = [], None
    try:
        with phone.reader("events") as opened:
            if opened is not None:
                db, device = opened
                zone_name = device.get("time_zone")
                into = zone or (zone_for(zone_name) if zone_name else None)
                found, _ = phone.events(
                    db,
                    device["id"],
                    int(now),
                    int(now + _runtime.EVENTS_DAYS * 86400),
                    limit=_runtime.MAX_EVENTS,
                )
                if upcoming is not None:
                    upcoming += [
                        e
                        for e in phone.events(
                            db,
                            device["id"],
                            int(now),
                            int(now + _runtime.EVENT_MATCH_DAYS * 86400),
                            limit=_runtime.MAX_MATCHED,
                        )[0]
                        if e.get("id")
                        and e.get("status") != "canceled"
                        and e.get("my_status") != "declined"
                    ]
                synced = device.get("last_seen")
                lines = []
                found = [
                    e
                    for e in found
                    if e.get("status") != "canceled" and e.get("my_status") != "declined"
                ]
                gone = _left_out(leave_out, "event", found)
                for n, e in enumerate(found):
                    if n in gone:
                        continue
                    key = ""
                    if events is not None and e.get("id"):
                        key = f"v{len(events) + 1} "
                        events[key.strip()] = e
                    calendar = _runtime._clip(e.get("calendar"), 60)
                    moment = None if e.get("all_day") else pulse_dates.in_zone(e.get("start"), into)
                    made_in = pulse_dates.elsewhere(e.get("start"), moment, e.get("time_zone"))
                    lines.append(
                        f"- {key}{_runtime._clip(e.get('title'), 100)} "
                        f"({moment.isoformat() if moment else e.get('start') or ''}"
                        f"{', all day' if e.get('all_day') else ''}"
                        f"{f'; event set in {made_in}' if made_in else ''}"
                        f"{f'; {calendar} calendar' if calendar else ''})"
                    )
                lines += [ON_CARDS.format(count=len(gone))] if gone else []
                parts.append(
                    f"## Calendar, the next {_runtime.EVENTS_DAYS} days (phone synced {_ago(synced, now)})\n"
                    + ("\n".join(lines) or "Nothing on the calendar.")
                )
        with phone.reader("reminders") as opened:
            if opened is not None:
                db, device = opened
                zone_name = zone_name or device.get("time_zone")
                into = zone or (zone_for(zone_name) if zone_name else None)
                found, more = phone.reminders(db, device["id"], limit=_runtime.MAX_REMINDERS)
                lines = []
                gone = _left_out(leave_out, "reminder", found)
                for number, r in enumerate(found, 1):
                    if number - 1 in gone:
                        continue
                    key = ""
                    if reminders is not None and r.get("id"):
                        key = f"r{number} "
                        reminders[key.strip()] = r
                    # A timed due is told in the report's zone, as event starts are, and says
                    # where it was set when that differs (notifier#1159); a date stays as written.
                    moment = (
                        None if r.get("due_all_day") else pulse_dates.in_zone(r.get("due"), into)
                    )
                    made_in = pulse_dates.elsewhere(r.get("due"), moment, None)
                    due = (
                        (
                            f" (due {moment.isoformat() if moment else r['due']}"
                            f"{f'; set in {made_in}' if made_in else ''})"
                        )
                        if r.get("due")
                        else ""
                    )
                    lines.append(f"- {key}{_runtime._clip(r.get('title'), 100)}{due}")
                lines += [ON_CARDS.format(count=len(gone))] if gone else []
                parts.append(
                    "## Open reminders\n"
                    + ("\n".join(lines) or "None.")
                    + ("\n(and more)" if more else "")
                )
    except Exception as error:
        parts.append(f"## Phone\nCouldn't read the phone sync ({type(error).__name__}).")
    return "\n\n".join(parts), zone_name


# Said where phone_context left entries out (the morning brief: their cards say them).
ON_CARDS = "- ({count} more already on cards on the Pulse screen)"


def _left_out(
    leave_out: Callable[[str, list[dict]], Collection[int]] | None, what: str, found: list[dict]
) -> set[int]:
    """Which of ``found``, by place, ``leave_out`` gives for ``what``."""
    return set() if leave_out is None else set(leave_out(what, found)) & set(range(len(found)))


def inbox_context(
    home: Path,
    since: float,
    *,
    title: str = "",
    query: str | None = None,
    budget: int = INBOX_BUDGET,
) -> str:
    """What the phone's Shortcuts automations logged since ``since``
    (a notification, a message, an email, a payment...), newest first, in at
    most ``budget`` characters. Empty when nothing was logged. Other
    people's words: the report's fence already marks them as data."""
    try:
        from ...inbox_store import InboxStore  # ty: ignore[import-not-found]
    except Exception:
        return ""
    inbox = InboxStore(home)
    if not inbox.exists():
        return ""
    try:
        events, more = inbox.events(since=since, query=query, limit=_runtime.MAX_INBOX)
    except Exception as error:
        return f"## Logged on the phone\nCouldn't read the inbox ({type(error).__name__})."
    if not events:
        return ""
    heading = title or "## Logged on the phone by Shortcuts automations (newest first)"
    lines, size = [], len(heading)
    for event in events:
        parts = [event.get("source"), event.get("title"), event.get("text"), event.get("amount")]
        what = _runtime._clip(
            " · ".join(str(part) for part in parts if part), _runtime.INBOX_PER_EVENT
        )
        line = f"- [{event.get('at', '')}] {event['kind']}: {what}"
        if size + len(line) + 1 > budget:
            more = True
            break
        lines.append(line)
        size += len(line) + 1
    return heading + "\n" + "\n".join(lines) + ("\n(and more)" if more else "")


def _ago(epoch: Any, now: float) -> str:
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool):
        return "at an unknown time"
    minutes = max(0, int((now - epoch) // 60))
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago"
