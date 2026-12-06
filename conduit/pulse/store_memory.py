"""Pulse memory rows, claims and per-chat watermarks."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any

from .store_file import StoreFile
from .store_item_rows import MAX_CHAIN, _current, _keep
from .store_records import (
    _check_marks,
    close_time,
)
from .store_settings import (
    INBOX_MARK,
    INBOX_SETTING,
)
from .store_signal_rows import (
    _lock,
)


class MemoryStore(StoreFile):
    def watermark(self, profile: str, chat_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watermarks WHERE profile=? AND chat_id=?", (profile, chat_id)
            ).fetchone()
        return dict(row) if row else None

    def watermarks(self, marks: str = "watermarks", window: float | None = None) -> list[dict]:
        """Where each chat was read to; with ``window``, only that backfill window's marks."""
        _check_marks(marks)
        with self._connect() as conn:
            if marks == "backfill_marks" and window is not None:
                rows = conn.execute(
                    "SELECT * FROM backfill_marks WHERE window_from=?", (window,)
                ).fetchall()
            else:
                rows = conn.execute(f"SELECT * FROM {marks}").fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _mark(conn: Any, marks: str, profile: str, chat_id: str, window: float) -> Any | None:
        row = conn.execute(
            f"SELECT * FROM {marks} WHERE profile=? AND chat_id=?", (profile, chat_id)
        ).fetchone()
        if row is not None and marks == "backfill_marks" and row["window_from"] != window:
            conn.execute(
                "DELETE FROM backfill_marks WHERE profile=? AND chat_id=?", (profile, chat_id)
            )
            return None  # another window's mark
        return row

    def clear_backfill_marks(self, keep_window: float | None = None) -> None:
        """Drops backfill marks; with ``keep_window``, all but that window's."""
        with _lock, self._connect() as conn:
            if keep_window is None:
                conn.execute("DELETE FROM backfill_marks")
            else:
                conn.execute("DELETE FROM backfill_marks WHERE window_from!=?", (keep_window,))

    def advance(
        self,
        profile: str,
        chat_id: str,
        *,
        message_id: int,
        at: float,
        items: Sequence[dict[str, Any]] = (),
        closed: Sequence[dict[str, Any]] = (),
        claims: Sequence[dict[str, Any]] = (),
        after_id: int = 0,
        marks: str = "watermarks",
        window: float = 0.0,
    ) -> list[int] | None:
        """Records a read chunk: its items, the remembered items it repeats,
        replaces or closes, Hermes's claims in it (pulse_claims.judge: one
        kept before stays as it was), and the chat read up to row ``message_id``
        (written at ``at``), in one transaction, so a chunk is never half
        kept. Only if the chat was still read up to ``after_id``, so a chunk
        two processes read is kept once. Returns the new items' ids, or None
        when another reader got there first.

        An item with ``same_as`` only brings that item's last mention (and a
        due date it lacked, or the yearly date a fact said again gives) up to
        date; one with ``replaces`` supersedes the
        old item, which is kept with when and by what it stopped being true.
        Nothing is deleted. ``marks`` names the table that says where the
        chat was read to (MARKS), and ``window`` the backfill window's start.
        A new item marked ``late`` (pulse_memory.LATE_S) is kept as expired.
        An item ``closed`` closes whether open or reminded, and its cards get
        Pulse's done mark in the same write (_mark_cards_done), so none is
        left open behind it."""
        _check_marks(marks)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._mark(conn, marks, profile, chat_id, window)
            if (row["message_id"] if row else 0) != after_id:
                conn.execute("ROLLBACK")
                return None
            ids = _keep(
                conn,
                profile,
                chat_id,
                items,
                closed,
                lambda entry: f"chat {chat_id} message {entry['message_id']}: {entry['evidence']}",
            )
            conn.executemany(
                "INSERT OR IGNORE INTO claims(chat_id, message_id, action, text, evidence, said_at, turn_from, "
                "turn_to, backed_by, calls_json, kept_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        chat_id,
                        claim["message_id"],
                        claim["action"],
                        claim["text"],
                        claim["evidence"],
                        claim["said_at"],
                        claim["turn_from"],
                        claim["turn_to"],
                        claim["backed_by"],
                        claim["calls_json"],
                        claim["kept_at"],
                    )
                    for claim in claims
                ],
            )
            conn.execute(
                f"INSERT INTO {marks}(profile, chat_id, message_id, at) VALUES(?,?,?,?) "
                "ON CONFLICT(profile, chat_id) DO UPDATE SET message_id=excluded.message_id, at=excluded.at, "
                "failures=0, retry_at=0",
                (profile, chat_id, message_id, at),
            )
            if marks == "backfill_marks":
                conn.execute(
                    "UPDATE backfill_marks SET window_from=? WHERE profile=? AND chat_id=?",
                    (window, profile, chat_id),
                )
            conn.execute("COMMIT")
        return ids

    def claims(self, limit: int = 50, *, unbacked: bool = False) -> list[dict]:
        """Hermes's claims kept to judge (pulse_claims), the latest said
        first; with ``unbacked``, only the ones no call backed."""
        where = "WHERE backed_by='' " if unbacked else ""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM claims {where}ORDER BY said_at DESC, id DESC LIMIT ?", (limit,)
                )
            ]

    def prune_claims(self, before: float) -> int:
        """Forgets the claims kept before ``before``."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM claims WHERE kept_at < ?", (before,)).rowcount

    def keep_inbox(
        self,
        *,
        mark: list,
        after: list | None,
        items: Sequence[dict[str, Any]] = (),
        closed: Sequence[dict[str, Any]] = (),
    ) -> list[int] | None:
        """Records a read batch of the Shortcuts inbox (pulse_memory.read_inbox)
        as ``advance`` records a chunk: its deadlines, the ones it repeats,
        replaces or closes, and the inbox read up to ``mark`` (INBOX_MARK),
        in one transaction, only if it was still read up to ``after`` and
        the inbox is still read (INBOX_SETTING). Its items are this
        profile's, with no chat. Returns the new items' ids, or None when
        another reader got there first, or it was turned off meanwhile."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            stored = {
                row["key"]: row["value_json"]
                for row in conn.execute(
                    "SELECT key, value_json FROM settings WHERE key IN (?, ?)",
                    (INBOX_MARK, INBOX_SETTING),
                )
            }
            try:
                current = json.loads(stored[INBOX_MARK]) if INBOX_MARK in stored else None
            except ValueError:
                current = None
            try:
                reading = json.loads(stored[INBOX_SETTING]) if INBOX_SETTING in stored else True
            except ValueError:
                reading = True
            if current != after or reading is False:
                conn.execute("ROLLBACK")
                return None
            ids = _keep(
                conn,
                "",
                "",
                items,
                closed,
                lambda entry: f"inbox {entry['event']}: {entry['evidence']}",
            )
            conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                (INBOX_MARK, json.dumps(mark)),
            )
            conn.execute("COMMIT")
        return ids

    def chunk_failed(
        self,
        profile: str,
        chat_id: str,
        *,
        retry_at: float,
        after_id: int = 0,
        now: float = 0.0,
        marks: str = "watermarks",
        window: float = 0.0,
    ) -> int:
        """Counts a failed read of the chat's next chunk, unless another
        reader moved the chat past ``after_id`` or already counted a failure
        that is still waiting for its retry; returns the count, or 0 when
        it didn't count this one."""
        _check_marks(marks)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._mark(conn, marks, profile, chat_id, window)
            if (row["message_id"] if row else 0) != after_id:
                conn.execute("ROLLBACK")
                return 0
            if row and row["failures"] and row["retry_at"] > now:
                conn.execute("ROLLBACK")
                return 0  # another reader already counted this round's failure
            conn.execute(
                f"INSERT INTO {marks}(profile, chat_id, message_id, at, failures, retry_at) VALUES(?,?,0,0,1,?) "
                "ON CONFLICT(profile, chat_id) DO UPDATE SET failures=failures+1, retry_at=excluded.retry_at",
                (profile, chat_id, retry_at),
            )
            if marks == "backfill_marks":
                conn.execute(
                    "UPDATE backfill_marks SET window_from=? WHERE profile=? AND chat_id=?",
                    (window, profile, chat_id),
                )
            failures = conn.execute(
                f"SELECT failures FROM {marks} WHERE profile=? AND chat_id=?", (profile, chat_id)
            ).fetchone()["failures"]
            conn.execute("COMMIT")
        return failures

    def open_items(
        self,
        kind: str = "",
        limit: int = -1,
        *,
        profile: str | None = None,
        soonest: bool = False,
        stale_before: float | None = None,
    ) -> list[dict]:
        """Open items, most recently mentioned first, or with ``soonest``
        dated ones soonest due first and then the rest. With ``stale_before``,
        not the ones ``expire_items(due_before=stale_before)`` would close."""
        where, params = "", []
        if stale_before is not None:
            where, params = (
                where + "AND NOT (due_at IS NOT NULL AND due_at < ? AND mentioned_at < ?) ",
                [*params, stale_before, stale_before],
            )
        if kind:
            where, params = where + "AND kind=? ", [*params, kind]
        if profile is not None:
            where, params = where + "AND profile=? ", [*params, profile]
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM items WHERE status='open' AND superseded_at IS NULL {where}"
                f"ORDER BY {'due_at IS NULL, due_at, ' if soonest else ''}mentioned_at DESC, id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def done_items(
        self,
        since: float,
        limit: int = 50,
        *,
        skip_kinds: Sequence[str] = (),
        skip_closer: str = "",
    ) -> list[dict]:
        """Items closed as done at ``since`` or later and still current,
        latest closed first (a close time stored as text, which SQLite
        sorts after every number, isn't counted: it would be "since" for
        ever): none of ``skip_kinds``, nor one ``skip_closer``
        closed (it alone, or with a note after it: "told (…)")."""
        kinds = ",".join("?" * len(skip_kinds))
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM items WHERE status='done' AND typeof(closed_at) IN ('integer', 'real') "
                    "AND closed_at>=? AND superseded_at IS NULL "
                    f"AND kind NOT IN ({kinds}) AND (?='' OR (closed_by IS NOT ? AND substr(closed_by, 1, ?) IS NOT ?)) "
                    "ORDER BY closed_at DESC, id DESC LIMIT ?",
                    (
                        since,
                        *skip_kinds,
                        skip_closer,
                        skip_closer,
                        len(skip_closer) + 2,
                        f"{skip_closer} (",
                        limit,
                    ),
                )
            ]

    def yearly_facts(
        self, *, profile: str | None = None, without: Sequence[str] = ()
    ) -> list[dict]:
        """Open facts about a date that comes back every year (pulse_dates),
        of ``profile``, or every profile's when None, but for the ones named
        in ``without``; oldest first."""
        where, params = ("AND profile=? ", [profile]) if profile is not None else ("", [])
        if without:
            where, params = (
                where + f"AND profile NOT IN ({','.join('?' * len(without))}) ",
                params + list(without),
            )
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM items WHERE status='open' AND superseded_at IS NULL AND kind='fact' "
                    f"AND every_year!='' {where}ORDER BY id",
                    params,
                )
            ]

    def deadlines(self) -> list[dict]:
        """Open deadlines memory found in the Shortcuts inbox, soonest first."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM items WHERE status='open' AND superseded_at IS NULL AND from_inbox!='' "
                    "ORDER BY due_at, id"
                )
            ]

    def inbox_items(self) -> list[dict]:
        """Every item memory found in the Shortcuts inbox, whatever became of
        it, for pulse_memory.forget_inbox."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT id, from_inbox, status, closed_at, superseded_at, superseded_by, valid_from FROM items "
                    "WHERE from_inbox!='' ORDER BY id"
                )
            ]

    def items_from_inbox(
        self, device: str | None = None, events: Sequence[str] | None = None
    ) -> list[int]:
        """The items memory found in Shortcuts inbox events: ``events`` of
        ``device``'s, all of ``device``'s, or every one (no device)."""
        with self._connect() as conn:
            if device is None:
                rows = conn.execute("SELECT id FROM items WHERE from_inbox!=''").fetchall()
            elif events is None:
                rows = conn.execute(
                    "SELECT id FROM items WHERE substr(from_inbox, 1, ?)=?",
                    (len(device) + 1, f"{device}/"),
                ).fetchall()
            else:
                rows = []
                refs = [f"{device}/{event}" for event in events]
                for start in range(0, len(refs), 400):  # within SQLite's bound parameters
                    chunk = refs[start : start + 400]
                    rows += conn.execute(
                        f"SELECT id FROM items WHERE from_inbox IN ({','.join('?' * len(chunk))})",
                        chunk,
                    ).fetchall()
        return sorted(row["id"] for row in rows)

    def delete_items(self, ids: Sequence[int]) -> int:
        """Deletes items memory found in the Shortcuts inbox, and their
        follow-up rows (pulse_memory.forget_inbox); never an item from a
        chat. The cards made from them stay, as what Pulse already said."""
        gone = 0
        for start in range(0, len(ids), 400):  # within SQLite's bound parameters
            chunk = tuple(ids[start : start + 400])
            marks = ",".join("?" * len(chunk))
            with _lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                found = [
                    row["id"]
                    for row in conn.execute(
                        f"SELECT id FROM items WHERE id IN ({marks}) AND from_inbox!=''", chunk
                    )
                ]
                if found:
                    held = ",".join("?" * len(found))
                    conn.execute(f"DELETE FROM followups WHERE item_id IN ({held})", found)
                    conn.execute(f"DELETE FROM items WHERE id IN ({held})", found)
                conn.execute("COMMIT")
            gone += len(found)
        return gone

    def remembered_items(self, *, limit: int | None, reminded_since: float) -> list[dict]:
        """What memory reads a chat beside: the open items, and the
        commitments reminded since ``reminded_since``, which a chat can still
        show done; most recently mentioned first. Every profile's: memory is
        the user's, whichever profile's chat said it, and the report reads
        it whole, so a thing said in two profiles' chats is one item
        (notifier #550). ``limit`` None reads them all."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM items WHERE superseded_at IS NULL AND (status='open' "
                "OR (status='reminded' AND typeof(closed_at) IN ('integer', 'real') AND closed_at >= ?)) "
                "ORDER BY mentioned_at DESC, id DESC LIMIT ?",
                (reminded_since, -1 if limit is None else limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def expire_items(self, *, due_before: float, now: float) -> int:
        """Open items due before ``due_before`` and not mentioned since."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE items SET status='expired', closed_by='expiry', closed_at=? WHERE status='open' "
                "AND superseded_at IS NULL AND due_at IS NOT NULL AND due_at < ? AND mentioned_at < ?",
                (now, due_before, due_before),
            ).rowcount

    def close_item(self, item_id: int, *, status: str, closed_by: str) -> bool:
        with _lock, self._connect() as conn:
            changed = conn.execute(
                "UPDATE items SET status=?, closed_by=?, closed_at=? WHERE id=? AND status='open' "
                "AND superseded_at IS NULL",
                (status, closed_by, time.time(), item_id),
            ).rowcount
        return bool(changed)

    def current_item(self, item_id: int) -> int | None:
        """The open item standing for ``item_id`` now: itself, or what
        replaced it; None once it's closed."""
        with self._connect() as conn:
            return _current(conn, item_id)

    def item(self, item_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def closed_since(self, item_id: int, since: float) -> bool:
        """Whether ``item_id``, or what replaced it, closed at ``since`` or
        later: done, cancelled or expired then (one closed before, a promise
        Pulse told the user, say, doesn't count)."""
        with self._connect() as conn:
            for _ in range(MAX_CHAIN):
                row = conn.execute(
                    "SELECT status, closed_at, superseded_by FROM items WHERE id=?", (item_id,)
                ).fetchone()
                if row is None:
                    return False
                if row["status"] not in ("open", "reminded"):
                    return close_time(row["closed_at"]) >= since
                if row["superseded_by"] is None:
                    return False
                item_id = row["superseded_by"]
        return False
