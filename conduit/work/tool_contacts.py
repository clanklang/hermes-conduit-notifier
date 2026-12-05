"""Resolve local bot targets for coordinator messages."""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType
from typing import Any

from ... import directory_tool  # ty: ignore[import-not-found]
from . import work_broker, work_store
from .work_text import _ago, _cut


def _ask_bot(work: work_store.Work) -> str:
    """The other bot of an ask, by the name it had when the ask was made."""
    other = work.executor if work.kind == "ask_out" else work.requested_by
    other = other if isinstance(other, dict) else {}
    return str(other.get("name") or other.get("bot") or "another bot")


def _bots(runtime: ModuleType, home: Path) -> list[tuple[str, Path, str]]:
    """The user's other bots on this host: (profile, home, name)."""
    from ... import location_profiles  # ty: ignore[import-not-found]

    return [
        (profile, path, runtime._bot_name(path))
        for profile, path in location_profiles.profile_homes(Path(home))
    ]


def _here(runtime: ModuleType, home: Path) -> directory_tool.Here:
    """This bot as the resource directory sees it: its profile and name, and the user's other bots here."""
    return runtime.directory_tool.Here(
        home=Path(home),
        me=work_broker.profile_of(home),
        name=runtime._bot_name(home),
        bots=_bots(runtime, home),
        off=lambda other: runtime.policy(other) == "off",
        ago=_ago,
    )


def _find_bot(runtime: ModuleType, home: Path, wanted: Any) -> tuple[str, Path, str] | None:
    """The other bot ``wanted`` names, by its name or its profile, else None."""
    key = " ".join(str(wanted or "").split()).casefold()
    if not key:
        return None
    bots = _bots(runtime, home)
    for found in bots:
        if key in (found[2].casefold(), found[0].casefold()):
            return found
    return None


def _home_of(home: Path, profile: Any) -> Path | None:
    """The home of a profile on this host (this bot's own included)."""
    if not isinstance(profile, str) or not profile:
        return None
    if profile == work_broker.profile_of(home):
        return Path(home)
    from ... import location_profiles  # ty: ignore[import-not-found]

    return next(
        (path for name, path in location_profiles.profile_homes(Path(home)) if name == profile),
        None,
    )


def _bot_chat_of(home: Path) -> str:
    """A bot's Bot Chat, found by its title as Hermes' relay finds it (its
    hidden one first), or '' when it has none or its store can't be read."""
    import sqlite3

    from ... import session_titles  # ty: ignore[import-not-found]

    path = Path(home) / "state.db"
    if not path.exists():
        return ""
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return ""
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        hidden = "(hidden = 1) DESC, " if "hidden" in columns else ""
        row = db.execute(
            f"SELECT id FROM sessions WHERE title = ? ORDER BY {hidden}rowid DESC LIMIT 1",
            (session_titles.BOT_CHAT_TITLE,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        db.close()
    return str(row[0]) if row and row[0] else ""


def _chain(store: work_store.Store, me: str) -> list[str]:
    """The bots an ask from this one passes through: this bot, then every
    bot already waiting on an ask this one hasn't answered."""
    chain = [me]
    for asked in store.list(active_only=True, limit=500):
        if asked.kind != "ask_in":
            continue
        for bot in (asked.requested_by or {}).get("chain") or []:
            if isinstance(bot, str) and bot not in chain:
                chain.append(bot)
    return chain


def _other_bot(
    runtime: ModuleType, home: Path, args: dict, what: str
) -> tuple[tuple[str, Path, str, str] | None, dict]:
    """The bot an ask or a note goes to: (profile, home, name, its Bot
    Chat), or the refusal that says why it can't take one."""
    target = _find_bot(runtime, home, args.get("bot"))
    if target is None:
        names = ", ".join(name for _, _, name in _bots(runtime, home)) or "none"
        return None, {
            "ok": False,
            "error": "no_such_bot",
            "note": f"There's no other bot called {_cut(args.get('bot') or 'that', 40)} on this Hermes. "
            f"The user's other bots here: {names}. Nothing was sent.",
        }
    profile, target_home, name = target
    if runtime.policy(target_home) == "off":
        reply = (
            ' (add "expects_reply": false, since a note needs no answer)' if what == "notes" else ""
        )
        return None, {
            "ok": False,
            "error": "bot_off",
            "note": runtime.BOT_OFF.format(name=name, what=what, profile=profile, reply=reply),
        }
    target_chat = runtime._bot_chat_of(target_home)
    if not target_chat:
        return None, {
            "ok": False,
            "error": "no_bot_chat",
            "note": f"{name} has no Bot Chat yet, so there's no one to take {what}. Nothing was sent.",
        }
    return (profile, target_home, name, target_chat), {}


def _to_bots_off(runtime: ModuleType, home: Path, args: Any) -> bool:
    """Whether a message_agent call goes only to the user's bots on this
    Hermes whose workstreams are off: they take no work_ask, so Hermes' own
    message is how they're reached (notifier#799). A target the plugin
    can't name (a peer, another machine, an alias) stays with work_ask."""
    target = args.get("target") if isinstance(args, dict) else None
    if not isinstance(target, str):
        return False
    whole = _find_bot(runtime, home, target.strip().lstrip("@"))
    parts = [target] if whole is not None else [part for part in target.split(",") if part.strip()]
    if not parts:
        return False
    for part in parts:
        found = whole or _find_bot(runtime, home, part.strip().lstrip("@"))
        if found is None or runtime.policy(found[1]) != "off":
            return False
    return True


def _pair_count(runtime: ModuleType, store: work_store.Store, profile: str) -> int:
    """Asks and notes this bot sent that bot in the last hour."""
    since = time.time() - 3600
    asks = [
        asked
        for asked in store.asks_since("ask_out", since)
        if (asked.executor or {}).get("bot") == profile
    ]
    return len(asks) + store.outbox_count_since(runtime.TELL_KIND, profile, since)


def _busy_note(runtime: ModuleType, target_home: Path, target_chat: str, name: str) -> str:
    """Said when the other Bot Chat is in a turn: it hears this only once
    that turn ends, however long it runs (issue 2395)."""
    if not runtime._coordinator_busy(target_home, target_chat):
        return ""
    return (
        f" {name}'s Bot Chat is in the middle of a turn, so it gets this when that turn ends; long work there "
        "holds up everything sent to it."
    )
