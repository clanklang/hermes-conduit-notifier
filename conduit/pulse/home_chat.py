"""Find the Pulse destination and explain unavailable routes."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from . import pulse as _runtime
from . import pulse_hermes as hermes
from . import pulse_proposals as proposals
from . import pulse_report as report
from . import pulse_store as store
from . import scheduler as _scheduler


def turn_trouble(pulse_store: store.PulseStore, zone: Any) -> dict[str, Any] | None:
    """When Pulse's turns keep failing: how many in a row since the last one
    Hermes delivered, when the first of them was made, and a line saying so
    for Settings > Pulse, the Pulse screen and `pulse status`; None while
    they get through. On Eric's host every turn failed for three days and
    nothing said so: no reports, no briefs, no warning (2026-12-03)."""
    streak = pulse_store.failing_streak(_runtime.TROUBLE_COUNTED)
    if len(streak) < _scheduler.TROUBLE_AFTER:
        return None
    since = min(float(row["created_at"]) for row in streak)
    detail = " ".join(str(streak[0].get("detail") or "").split())[:160]
    when = datetime.fromtimestamp(since, zone).strftime("%a %d %b %H:%M")
    count = (
        f"{len(streak)} or more" if len(streak) >= _runtime.TROUBLE_COUNTED else str(len(streak))
    )
    line = (
        f"Pulse's last {count} turns didn't get through, since {when}"
        + (f" ({detail.rstrip('.')})" if detail else "")
        + ". Pulse's messages aren't arriving; Hermes' log says why, often its compression or Pulse's model."
    )
    return {"failed": len(streak), "since": since, "detail": detail, "line": line}


def home_chat(
    pulse_store: store.PulseStore, home: Path, looks_elsewhere: bool = False
) -> tuple[hermes.HomeChat | None, str]:
    """The chat Pulse speaks in, and what's wrong when there's none.
    ``looks_elsewhere``: where the problem is shown (Settings > Pulse,
    ``pulse status``), a chat with its title in another profile is named;
    the loop's calls skip reading every profile's store."""
    try:
        chat_id = pulse_store.get("home_session_key")
        if chat_id:
            chat = hermes.chat_by_id(home, chat_id)
            return (chat, "") if chat else (None, f"no open chat has the id {chat_id}")
        title = pulse_store.get("home_title") or "Pulse"
        chats = hermes.find_home_chat(home, title)
    except hermes.HermesUnreadable as error:
        return None, f"can't read Hermes's state.db: {error}"
    if not chats:
        return None, _no_home_chat(home, title, looks_elsewhere)
    problem = ""
    if len(chats) > 1:
        problem = f'{len(chats)} chats are titled "{title}"; using the {"pinned" if chats[0].pinned else "latest"} one'
    elif not chats[0].pinned:
        problem = f"Pulse's chat \"{title}\" isn't pinned, so Hermes could prune it; pin it from Settings > Pulse"
    return chats[0], problem


def _no_home_chat(home: Path, title: str, looks_elsewhere: bool) -> str:
    """Why Pulse has no chat: none is titled ``title`` in its profile, and
    any other profile's chat with that title, which Pulse never reads, is
    named, so a chat made in the wrong profile is found (issue 1681)."""
    there = []
    for name, path in report.profile_homes(home) if looks_elsewhere else ():
        try:
            if hermes.find_home_chat(path, title):
                there.append(name)
        except hermes.HermesUnreadable as error:
            _runtime.logger.debug(
                "Pulse: couldn't look for its chat in profile %s: %s", name, error
            )
    if not there:
        return f'Pulse has no chat titled "{title}" yet; set it up in Settings > Pulse'
    profile = proposals.profile_name(home)
    where = " and ".join(f'"{name}"' for name in there)
    return (
        f'Pulse runs in profile "{profile}" and has no chat titled "{title}" there '
        f"({'profile' if len(there) == 1 else 'profiles'} {where} {'has' if len(there) == 1 else 'have'} one, which this Pulse doesn't read); "
        f"set it up in Settings > Pulse"
    )
