"""Store coordination events and questions for a bot's workstreams."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .store_activity import host_stamp
from .store_records import STEP_SUMMARY_CHARS, _clip

if TYPE_CHECKING:
    from .work_store import Store

EVENT_CHARS = 600
EVENTS_KEEP_S = 14 * 24 * 3600.0


def event_add(
    self: Store,
    ref: str,
    kind: str,
    who: str,
    text: str,
    *,
    source: str = "",
    key: str = "",
    detail: str = "",
    at: float | None = None,
) -> bool:
    """One thing that happened in a workstream: what (``kind``), who
    said it (worker, user, coordinator or plugin) and where it was read
    from (``source``: a session, a saved message, an outbox row).
    ``key`` names it, so the same thing read twice is kept once: False
    then. Rows older than EVENTS_KEEP_S go as new ones come."""
    now = time.time()
    with self._db() as con:
        if key and con.execute("SELECT 1 FROM events WHERE key = ?", (key,)).fetchone():
            return False
        con.execute(
            "INSERT INTO events (ref, kind, who, source, text, detail, at, key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ref,
                kind,
                who,
                source,
                _clip(text, EVENT_CHARS),
                _clip(detail, STEP_SUMMARY_CHARS),
                now if at is None else at,
                key,
            ),
        )
        con.execute("DELETE FROM events WHERE at < ?", (now - EVENTS_KEEP_S,))
    return True


def event_by_key(self: Store, key: str) -> dict | None:
    """The event named ``key`` (event_add's), if it's kept."""
    rows = self._read("SELECT * FROM events WHERE key = ? LIMIT 1", (key,)) if key else []
    return rows[0] if rows else None


def events(
    self: Store,
    ref: str,
    *,
    since: float = 0.0,
    kinds: tuple[str, ...] | None = None,
    limit: int = 50,
) -> list[dict]:
    """A workstream's newest events, oldest first."""
    where, args = "ref = ? AND at >= ?", [ref, since]
    if kinds:
        where += f" AND kind IN ({', '.join('?' for _ in kinds)})"
        args.extend(kinds)
    rows = self._read(
        f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ?", (*args, limit)
    )
    return list(reversed(rows))


def ledger(
    self: Store,
    *,
    after_id: int = 0,
    since: float = 0.0,
    kinds: tuple[str, ...] | None = None,
    limit: int = 50,
    oldest: bool = False,
) -> list[dict]:
    """The newest events of every workstream of the bot (with ``oldest``
    the first of them, for a reader working through them), oldest first:
    those after an event (``after_id``) or a time (``since``)."""
    where = "id > ? AND at >= ?"
    args: list[int | float | str] = [after_id, since]
    if kinds:
        where += f" AND kind IN ({', '.join('?' for _ in kinds)})"
        args.extend(kinds)
    order = "ASC" if oldest else "DESC"
    rows = self._read(
        f"SELECT * FROM events WHERE {where} ORDER BY id {order} LIMIT ?", (*args, limit)
    )
    return rows if oldest else list(reversed(rows))


def sends_since(self: Store, since: float, *, kind: str = "send") -> list[dict]:
    """The outbox rows of one kind written since then, oldest first."""
    return self._read(
        "SELECT * FROM outbox WHERE kind = ? AND created_at >= ? ORDER BY created_at", (kind, since)
    )


def proposal_add(
    self: Store,
    refs: Any,
    text: str,
    new: str = "",
    *,
    chat: str = "",
    choices: list[str] | None = None,
    recommended: str = "",
    going_ahead: bool = False,
    source: str = "",
    source_id: str = "",
) -> str:
    """A question the Bot Chat asked the user, about the workstreams in
    ``refs`` (one ref, or a list; the first is ``ref``), or one another
    chat asked (``chat``, its session). ``choices`` are its options
    (none: a yes or no), ``recommended`` the one the bot would pick,
    and ``going_ahead`` that it does so until the user answers."""
    refs = [refs] if isinstance(refs, str) else list(refs or ())
    with self._db() as con:
        row = con.execute("SELECT value FROM meta WHERE key = 'next_P'").fetchone()
        number = int(row["value"]) if row else 1
        con.execute(
            "INSERT INTO meta (key, value) VALUES ('next_P', ?) ON CONFLICT(key) DO UPDATE SET value = ?",
            (str(number + 1), str(number + 1)),
        )
        con.execute(
            "INSERT INTO proposals (id, ref, also, text, new, created_at, chat, choices, recommended, "
            "going_ahead, source, source_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"P{number}",
                refs[0] if refs else "",
                " ".join(refs[1:]),
                text,
                new,
                time.time(),
                chat,
                json.dumps(list(choices or [])),
                recommended,
                int(bool(going_ahead)),
                source,
                source_id,
            ),
        )
    return f"P{number}"


def proposal_reword(
    self: Store,
    item: str,
    refs: list[str],
    text: str,
    new: str | None = None,
    *,
    choices: list[str],
    recommended: str = "",
    going_ahead: bool = False,
) -> dict | None:
    """An open question asked again with new wording (and evidence),
    about ``refs`` (the caller adds them to the ones it had), keeping
    its workstreams when none are given and its ``new`` when that is
    None ("" clears it); None when it isn't open. Its choices,
    recommended one and going ahead are as given (the caller passes the
    ones it had to keep them)."""
    with self._db() as con:
        changed = con.execute(
            "UPDATE proposals SET ref = CASE WHEN ? THEN ? ELSE ref END, "
            "also = CASE WHEN ? THEN ? ELSE also END, text = ?, "
            "new = CASE WHEN ? THEN ? ELSE new END, "
            "choices = ?, recommended = ?, going_ahead = ? "
            "WHERE id = ? AND status = 'open'",
            (
                bool(refs),
                refs[0] if refs else "",
                bool(refs),
                " ".join(refs[1:]),
                text,
                new is not None,
                new or "",
                json.dumps(choices or [], ensure_ascii=False),
                recommended or "",
                1 if going_ahead else 0,
                item,
            ),
        ).rowcount
        row = (
            con.execute("SELECT * FROM proposals WHERE id = ?", (item,)).fetchone()
            if changed
            else None
        )
    return dict(row) if row else None


def proposal(self: Store, item: str) -> dict | None:
    """One question by its id, answered or not."""
    if not self.path.is_file():
        return None
    rows = self._read("SELECT * FROM proposals WHERE id = ?", (item,))
    return rows[0] if rows else None


def proposal_about(
    self: Store, refs: list[str], *, status: str, since: float = 0.0, besides: str = ""
) -> dict | None:
    """The newest question in ``status`` about any of ``refs``, other than
    ``besides``: open ones whenever asked, answered ones answered since
    then."""
    if not refs or not self.path.is_file():
        return None
    rows = self._read(
        "SELECT * FROM proposals WHERE status = ? AND (status = 'open' OR answered_at >= ?) "
        "AND id != ? ORDER BY created_at DESC",
        (status, since, besides),
    )
    wanted = set(refs)
    return next((row for row in rows if wanted & set(proposal_refs(row))), None)


def proposal_answer(
    self: Store,
    item: str,
    status: str,
    answer: str = "",
    *,
    target: str = "",
    line: Callable[[dict], str] | None = None,
) -> dict | None:
    """The user's answer to an open proposal; None when it isn't open.
    With ``target`` and ``line`` (the answer's line for that Bot Chat's
    next work update), the line is in the outbox in the same write, as
    ``outbox`` on the row: an answer a restart catches before its update
    is queued still goes out (``line_answer``)."""
    if status not in ("approved", "declined", "answered", "dismissed"):
        raise ValueError(f"unknown answer {status}")
    with self._db() as con:
        changed = con.execute(
            "UPDATE proposals SET status = ?, answer = ?, answered_at = ? WHERE id = ? AND "
            "status = 'open'",
            (status, answer, time.time(), item),
        ).rowcount
        row = (
            con.execute("SELECT * FROM proposals WHERE id = ?", (item,)).fetchone()
            if changed
            else None
        )
        done = dict(row) if row else None
        if done is not None and target and line is not None:
            done["outbox"] = f"out-{uuid.uuid4().hex[:16]}"
            done["line"] = line(done)
            con.execute(
                "INSERT INTO outbox (id, ref, kind, target, text, created_at, own, host) "
                "VALUES (?, '', 'line_answer', ?, ?, ?, 0, ?)",
                (done["outbox"], target, done["line"], time.time(), host_stamp()),
            )
    return done


def proposals(
    self: Store, *, since: float = 0.0, limit: int = 20, chat: str | None = None
) -> list[dict]:
    """The open ones, and those the user answered since then, oldest
    first; only one chat's when ``chat`` is given ("" the Bot Chat's)."""
    where = "" if chat is None else " AND COALESCE(chat, '') = ?"
    rows = self._read(
        "SELECT * FROM proposals WHERE (status = 'open' OR (status != 'withdrawn' AND "
        f"answered_at >= ?)){where} ORDER BY status = 'open' DESC, created_at DESC LIMIT ?",
        (since, *(() if chat is None else (chat,)), limit),
    )
    return sorted(rows, key=lambda row: row["created_at"])


def proposals_answered(
    self: Store, *, since: float = 0.0, limit: int = 20, refused_in: str | None = None
) -> list[dict]:
    """The ``limit`` the user answered most recently since then (not
    withdrawn ones), oldest asked first: one asked long ago and
    answered last is among them. ``refused_in`` keeps only the ones
    they declined or dismissed in that chat, so other answers don't use
    up the limit."""
    where, args = "status NOT IN ('open', 'withdrawn')", [since]
    if refused_in is not None:
        where, args = (
            "status IN ('declined', 'dismissed') AND COALESCE(chat, '') = ?",
            [since, refused_in],
        )
    rows = self._read(
        f"SELECT * FROM proposals WHERE answered_at >= ? AND {where} "
        "ORDER BY answered_at DESC LIMIT ?",
        (*args, limit),
    )
    return sorted(rows, key=lambda row: row["created_at"])


def proposals_open(self: Store) -> list[dict]:
    """Every question still waiting on the user, oldest first."""
    if not self.path.is_file():
        return []
    return self._read("SELECT * FROM proposals WHERE status = 'open' ORDER BY created_at")


def proposals_withdraw(self: Store, items: list[str]) -> None:
    """Open questions that need no answer any more (their work was
    resolved): off the lists, and never the user's yes or no."""
    with self._db() as con:
        con.executemany(
            "UPDATE proposals SET status = 'withdrawn', answered_at = ? WHERE id = ? AND "
            "status = 'open'",
            [(time.time(), item) for item in items],
        )


def proposal_choices(row: dict) -> list[str]:
    """A question's options, as it was asked; none for a yes or no."""
    try:
        choices = json.loads(row.get("choices") or "[]")
    except (TypeError, ValueError):
        return []
    return (
        [str(choice) for choice in choices if isinstance(choice, str) and choice]
        if isinstance(choices, list)
        else []
    )


def proposal_refs(row: dict) -> list[str]:
    """The workstreams a question is about, first one first."""
    return [ref for ref in [row.get("ref") or "", *str(row.get("also") or "").split()] if ref]
