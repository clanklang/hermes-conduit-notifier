"""Persist linked-room posts and track their attribution."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

from . import room_identity

FILE_NAME = "posts.db"

# What Conduit's people read lists of a room's posts, the latest.
PEOPLE_POSTS = 500

# What the framing checks a room's lines against: its owner's latest posts in the room.
SENT_TEXTS = 200

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS posted (
        room_id TEXT NOT NULL, event_id TEXT NOT NULL, seq INTEGER NOT NULL, link TEXT NOT NULL,
        client_id TEXT NOT NULL, posted_at REAL NOT NULL, PRIMARY KEY (room_id, event_id))""",
    """CREATE TABLE IF NOT EXISTS sent (
        link TEXT NOT NULL, room_id TEXT NOT NULL, event_id TEXT NOT NULL, text TEXT NOT NULL,
        status TEXT NOT NULL, seq INTEGER, error TEXT, created_at REAL NOT NULL,
        PRIMARY KEY (link, room_id, event_id))""",
    # Which of the owner's posts each of their agents' sessions has seen in its prompt (by the prompt's digest):
    # a post answers for one message in each session, so the host saying it again later is the host's.
    """CREATE TABLE IF NOT EXISTS claimed (
        room_id TEXT NOT NULL, session_id TEXT NOT NULL, link TEXT NOT NULL, event_id TEXT NOT NULL,
        prompt TEXT NOT NULL, PRIMARY KEY (room_id, session_id, link, event_id))""",
)

_db_lock = threading.Lock()


def path(root: Any) -> Path:
    return Path(root) / room_identity.DIRECTORY / FILE_NAME


def by_event(root: Any, room_id: str, event_ids: Any) -> dict[str, str]:
    """The Link each of ``event_ids`` was posted for in the room, of those the plugin posted."""
    wanted = sorted(set(event_ids))
    found: dict[str, str] = {}
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        rows = _rows(
            path(root),
            f"SELECT event_id, link FROM posted WHERE room_id=? AND event_id IN "
            f"({','.join('?' * len(chunk))})",
            (room_id, *chunk),
        )
        found.update((row["event_id"], row["link"]) for row in rows)
    return found


def latest(root: Any, room_id: str, limit: int = PEOPLE_POSTS) -> list[dict[str, Any]]:
    """The room's latest posts the plugin made, oldest first: event id, seq and Link."""
    rows = _rows(
        path(root),
        "SELECT event_id, seq, link FROM posted WHERE room_id=? AND seq>0 "
        "ORDER BY seq DESC LIMIT ?",
        (room_id, limit),
    )
    return [
        {"event_id": row["event_id"], "seq": int(row["seq"]), "link": row["link"]}
        for row in reversed(rows)
    ]


# The owner's posts that are theirs in a prompt: those the home took, those on their way (a page can come before
# its answer), and those it answered unavailable for (its send may have written them).
_OWNED = (
    "room_id=? AND (status IN ('posted', 'sending') OR (status='refused' AND error='unavailable'))"
)


def sent_texts(root: Any, room_id: str) -> list[str]:
    """The texts this installation's owner posted in the room, the latest."""
    link, params = _link_filter(root, room_id)
    rows = _rows(
        path(root),
        f"SELECT text FROM sent WHERE {_OWNED}{link} ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (*params, SENT_TEXTS),
    )
    return [row["text"] for row in rows]


def own_posts(root: Any, room_id: str) -> tuple[set[int], set[str]]:
    """The seqs the home gave this installation's owner's posts in the room, and the texts of those still on their
    way to it (which a page can come before): a post with a seq is matched by it alone, and one the home answered
    without one isn't in the room."""
    link, params = _link_filter(root, room_id, strict=True)
    rows = _rows(path(root), f"SELECT seq, text, status FROM sent WHERE {_OWNED}{link}", params)
    return {int(row["seq"]) for row in rows if row["seq"]}, {
        row["text"] for row in rows if not row["seq"] and row["status"] == "sending"
    }


def forged_for(root: Any, room_id: str, session_id: str, name: str, prompt: Any) -> list[str]:
    """The messages of a room prompt that say they're the owner's (under ``name``) but aren't one of their posts,
    for one of their agents' sessions: a post answers for one message in the session's turns (a turn tried again
    with the same prompt is the same turn), so the host saying it again in a later turn is the host's."""
    from . import room_rules

    if not room_rules.is_room_prompt(prompt):
        return []
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    link, params = _link_filter(
        root, room_id, strict=True
    )  # unreadable: the turn's framing says so
    rows = _rows(
        path(root),
        f"SELECT link, event_id, text FROM sent WHERE {_OWNED}{link} AND NOT EXISTS ("
        "SELECT 1 FROM claimed WHERE claimed.room_id=sent.room_id AND claimed.session_id=? "
        "AND claimed.link=sent.link AND claimed.event_id=sent.event_id AND claimed.prompt!=?) "
        "ORDER BY created_at, rowid",
        (*params, session_id, digest),
    )
    found, used = room_rules.forged_keys(
        prompt, name, [((row["link"], row["event_id"]), row["text"]) for row in rows][-SENT_TEXTS:]
    )
    if used:
        with _db_lock, closing(_open(path(root))) as conn, conn:
            conn.executemany(
                "INSERT OR IGNORE INTO claimed VALUES (?, ?, ?, ?, ?)",
                [(room_id, session_id, link, event_id, digest) for link, event_id in used],
            )
    return found


def forget(root: Any, room_id: str) -> None:
    """What's kept of the room's posts, on either side."""
    file = path(root)
    if file.exists():
        with _db_lock, closing(_open(file)) as conn, conn:
            conn.execute("DELETE FROM posted WHERE room_id=?", (room_id,))
            conn.execute("DELETE FROM sent WHERE room_id=?", (room_id,))
            conn.execute("DELETE FROM claimed WHERE room_id=?", (room_id,))


def _in(invites: dict[str, Any], room_id: str) -> dict[str, Any] | None:
    """The invite a started room someone else hosts came with, while an agent of this installation's is in it, or
    its person is with Just me (room_invites.PERSON)."""
    return next(
        (
            invite
            for invite in invites.values()
            if invite["room_id"] == room_id
            and invite["status"] == "started"
            and (invite["joined"] or invite.get("just_me"))
        ),
        None,
    )


def _link_filter(root: Any, room_id: str, strict: bool = False) -> tuple[str, tuple]:
    """The SQL that keeps a room's sent posts to the Link its current invite came over (a room id is only unique
    per home: a re-join over a new Link is another room), with its parameters after the room's id."""
    try:
        invites = _invites_store(root).read()["invites"].values()
    except Exception:
        if strict:
            raise
        return "", (room_id,)
    current = current_invite(invites, room_id)
    return ("", (room_id,)) if current is None else (" AND link=?", (room_id, current["link"]))


def current_invite(invites: Iterable[dict[str, Any]], room_id: str) -> dict[str, Any] | None:
    """The invite a room hosted elsewhere is on now: the started one an agent of this installation's is in, else
    the one that started last (a room id is only unique per home, so a re-join over a new Link has its own)."""
    found = [
        invite
        for invite in invites
        if invite["room_id"] == room_id and invite["members"] is not None
    ]
    return next(
        (
            invite
            for invite in found
            if invite["status"] == "started" and (invite["joined"] or invite.get("just_me"))
        ),
        None,
    ) or max(found, key=lambda invite: invite.get("started_at") or 0, default=None)


def _invites_store(root: Any) -> Any:
    from . import room_invites

    return room_invites.Store(root)


def _open(file: Path) -> sqlite3.Connection:
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    file.parent.chmod(0o700)
    descriptor = os.open(file, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    file.chmod(0o600)
    conn = sqlite3.connect(file, timeout=5.0)
    conn.row_factory = sqlite3.Row
    for statement in _SCHEMA:
        conn.execute(statement)
    return conn


def _rows(file: Path, sql: str, params: tuple) -> list[sqlite3.Row]:
    if not file.exists():
        return []
    with closing(_open(file)) as conn:
        return conn.execute(sql, params).fetchall()
