"""Journal workstream steps and track delivery of outgoing work messages."""

from __future__ import annotations

import os
import time
import uuid
from typing import TYPE_CHECKING

from .store_records import STEP_SUMMARY_CHARS, _clip

if TYPE_CHECKING:
    from .work_store import Store


def step_started(
    self: Store,
    ref: str,
    session_id: str,
    tool: str,
    *,
    turn_id: str = "",
    tool_call_id: str = "",
    summary: str = "",
) -> int:
    with self._db() as con:
        cursor = con.execute(
            "INSERT INTO steps (ref, session_id, turn_id, tool_call_id, tool, summary, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ref,
                session_id,
                turn_id,
                tool_call_id,
                tool,
                _clip(summary, STEP_SUMMARY_CHARS),
                time.time(),
            ),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def step_ended(
    self: Store,
    ref: str,
    *,
    tool: str,
    tool_call_id: str = "",
    outcome: str = "ok",
    prefix: str = "",
) -> bool:
    """Closes the step: by its call id, else the oldest open step of that
    tool (or, with a prefix, journaled under a name that starts with it).
    False when no open step matched."""
    with self._db() as con:
        row = None
        if tool_call_id:
            row = con.execute(
                "SELECT id FROM steps WHERE ref = ? AND tool_call_id = ? AND ended_at = 0 "
                "ORDER BY id LIMIT 1",
                (ref, tool_call_id),
            ).fetchone()
        if row is None and prefix:
            row = con.execute(
                "SELECT id FROM steps WHERE ref = ? AND substr(tool, 1, ?) = ? AND ended_at = 0 "
                "ORDER BY id LIMIT 1",
                (ref, len(prefix), prefix),
            ).fetchone()
        if row is None:
            row = con.execute(
                "SELECT id FROM steps WHERE ref = ? AND tool = ? AND ended_at = 0 "
                "ORDER BY id LIMIT 1",
                (ref, tool),
            ).fetchone()
        if row is None:
            return False
        con.execute(
            "UPDATE steps SET ended_at = ?, outcome = ? WHERE id = ?",
            (time.time(), outcome, row["id"]),
        )
    return True


def close_open_steps(self: Store, ref: str, outcome: str) -> int:
    """Closes every step of the row still open (a restart cut them off)."""
    if not self.path.is_file():
        return 0
    with self._db() as con:
        return con.execute(
            "UPDATE steps SET ended_at = ?, outcome = ? WHERE ref = ? AND ended_at = 0",
            (time.time(), outcome, ref),
        ).rowcount


def steps(self: Store, ref: str, *, open_only: bool = False, limit: int = 50) -> list[dict]:
    if not self.path.is_file():
        return []
    query = "SELECT * FROM steps WHERE ref = ?" + (" AND ended_at = 0" if open_only else "")
    with self._db(write=False) as con:
        rows = con.execute(query + " ORDER BY id DESC LIMIT ?", (ref, limit)).fetchall()
    return [dict(row) for row in reversed(rows)]


def unsettled_steps(self: Store, ref: str, since: float) -> list[dict]:
    """Every step since then that's still open or timed out, however
    many steps came after it."""
    if not self.path.is_file():
        return []
    with self._db(write=False) as con:
        rows = con.execute(
            "SELECT * FROM steps WHERE ref = ? AND started_at >= ? AND "
            "(ended_at = 0 OR outcome = 'timed_out') ORDER BY id",
            (ref, since),
        ).fetchall()
    return [dict(row) for row in rows]


def outbox_add(self: Store, ref: str, kind: str, target: str, text: str, own: bool = False) -> str:
    """Written before Hermes is asked, so a send a restart cut off can be
    found and checked against the target's transcript. ``own``: sent
    from a turn the Bot Chat started itself. Its ``host`` is the process
    writing it, which settles it while it runs (notifier#744)."""
    item = f"out-{uuid.uuid4().hex[:16]}"
    with self._db() as con:
        con.execute(
            "INSERT INTO outbox (id, ref, kind, target, text, created_at, own, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (item, ref, kind, target, text, time.time(), 1 if own else 0, host_stamp()),
        )
    return item


def outbox_delivered(self: Store, item: str) -> None:
    """The send showed in its target's saved messages."""
    with self._db() as con:
        con.execute(
            "UPDATE outbox SET delivered_at = ? WHERE id = ? AND delivered_at = 0",
            (time.time(), item),
        )


def outbox_undelivered(self: Store, ref: str, since: float) -> list[dict]:
    """The sends Hermes took that haven't shown in the workstream's
    saved messages yet."""
    return self._read(
        "SELECT * FROM outbox WHERE ref = ? AND kind IN ('send', 'answer', 'user_send') AND "
        "accepted_at > 0 AND delivered_at = 0 AND created_at >= ? ORDER BY created_at",
        (ref, since),
    )


def outbox_states(self: Store, ref: str) -> dict[str, dict]:
    """Each send to the workstream by its id: its outcome and when it
    was delivered."""
    rows = self._read(
        "SELECT id, outcome, accepted_at, delivered_at FROM outbox WHERE ref = ? AND kind = 'send' "
        "ORDER BY created_at DESC LIMIT 50",
        (ref,),
    )
    return {row["id"]: row for row in rows}


def outbox_states_of(self: Store, ids: list[str]) -> dict[str, dict]:
    """The same for the sends with these ids, however many came since."""
    ids = [item for item in dict.fromkeys(ids) if item][:500]
    if not ids:
        return {}
    rows = self._read(
        "SELECT id, outcome, accepted_at, delivered_at FROM outbox WHERE kind = 'send' AND id IN "
        f"({', '.join('?' for _ in ids)})",
        tuple(ids),
    )
    return {row["id"]: row for row in rows}


def outbox_refs_of(self: Store, ids: list[str], kind: str) -> list[str]:
    """The refs the rows with these ids and this kind were written for."""
    ids = [item for item in dict.fromkeys(ids) if item][:500]
    if not ids:
        return []
    rows = self._read(
        f"SELECT ref FROM outbox WHERE kind = ? AND ref != '' AND id IN "
        f"({', '.join('?' for _ in ids)}) ORDER BY created_at",
        (kind, *ids),
    )
    return [row["ref"] for row in rows]


def outbox_texts_of(self: Store, ids: list[str], kind: str) -> list[tuple[str, str]]:
    """(ref, text) of the rows with these ids and this kind."""
    ids = [item for item in dict.fromkeys(ids) if item][:500]
    if not ids:
        return []
    rows = self._read(
        f"SELECT ref, text FROM outbox WHERE kind = ? AND ref != '' AND id IN "
        f"({', '.join('?' for _ in ids)}) ORDER BY created_at",
        (kind, *ids),
    )
    return [(row["ref"], row["text"]) for row in rows]


def outbox_count_since(self: Store, kind: str, target: str, since: float) -> int:
    rows = self._read(
        "SELECT COUNT(*) AS n FROM outbox WHERE kind = ? AND target = ? AND created_at >= ?",
        (kind, target, since),
    )
    return int(rows[0]["n"]) if rows else 0


def own_sends_since(self: Store, ref: str, since: float) -> int:
    rows = self._read(
        "SELECT COUNT(*) AS n FROM outbox WHERE ref = ? AND kind = 'send' AND own = 1 AND "
        "accepted_at > 0 AND created_at >= ?",
        (ref, since),
    )
    return int(rows[0]["n"]) if rows else 0


def outbox_done(self: Store, item: str, outcome: str) -> None:
    with self._db() as con:
        con.execute(
            "UPDATE outbox SET accepted_at = ?, outcome = ? WHERE id = ?",
            (time.time() if outcome in ("accepted", "queued") else 0.0, outcome, item),
        )


def outbox_drop(self: Store, item: str) -> None:
    """Forgets a row that never went out and is tried again as a new one
    (a work update held for a busy Bot Chat's turn), so the retries
    leave no trail of refused copies."""
    with self._db() as con:
        con.execute("DELETE FROM outbox WHERE id = ? AND accepted_at = 0", (item,))


def outbox_rows(self: Store, ref: str, kind: str) -> list[dict]:
    if not self.path.is_file():
        return []
    with self._db(write=False) as con:
        rows = con.execute(
            "SELECT * FROM outbox WHERE ref = ? AND kind = ? ORDER BY created_at", (ref, kind)
        ).fetchall()
    return [dict(row) for row in rows]


def outbox_pending(self: Store) -> list[dict]:
    """Rows nothing has been heard of yet: not taken, refused, lost or dropped."""
    if not self.path.is_file():
        return []
    with self._db(write=False) as con:
        rows = con.execute(
            "SELECT * FROM outbox WHERE accepted_at = 0 AND outcome = '' ORDER BY created_at"
        ).fetchall()
    return [dict(row) for row in rows]


def host_stamp() -> str:
    """This Hermes process, as a workstream's or a pending send's host:
    "pid:start time", the start time (psutil's, as Hermes' own session
    leases pair it) telling a reused pid apart; "pid:" when it can't be read."""
    try:
        import psutil  # a Hermes dependency

        started = f"{float(psutil.Process(os.getpid()).create_time()):.3f}"
    except Exception:
        started = ""
    return f"{os.getpid()}:{started}"
