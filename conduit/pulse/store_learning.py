"""Ratings, lessons and preference statistics."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, cast

from . import pulse_prefs as prefs
from .store_file import (
    StoreFile,
)
from .store_records import (
    LESSON_COLUMNS,
    RESET,
    WRONG_TIME,
    _check_columns,
)
from .store_signal_rows import (
    LEARNED_FOR_S,
    _learned,
    _lock,
    _put_signal,
)


class LearningStore(StoreFile):
    def rate_card(self, card: dict, *, rating: str, reason: str, now: float) -> bool:
        """Rates ``card`` only if its rating is still the one read (another
        process may have rated it since), with its thumb signal in the same
        write; whether it did. The same thumb again (with or without a
        reason) leaves the signal as it was, so the vote fades from when it
        was first given. "Wrong time" says only the timing was wrong: no
        thumb signal, and one the card had goes."""
        counts = reason != WRONG_TIME
        counted = card["rating"] in ("up", "down") and card["reason"] != WRONG_TIME
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rated = bool(
                    conn.execute(
                        "UPDATE cards SET rating=?, reason=?, rated_at=?, seen_at=COALESCE(seen_at, ?) "
                        "WHERE id=? AND rating=? AND reason=?",
                        (rating, reason, now, now, card["id"], card["rating"], card["reason"]),
                    ).rowcount
                )
                if rated and counts and (rating != card["rating"] or not counted):
                    _put_signal(
                        conn,
                        card["id"],
                        prefs.THUMB,
                        at=now,
                        useful=1.0 if rating == "up" else 0.0,
                        weight=1.0,
                    )
                elif rated and not counts and counted:
                    conn.execute(
                        "DELETE FROM signals WHERE card_id=? AND what=?", (card["id"], prefs.THUMB)
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return rated

    def add_lesson(
        self,
        row: dict[str, Any],
        *,
        unless: Sequence[str] = (),
        limit: int = 0,
        changes_from: str | None = None,
    ) -> int | None:
        """Adds a lesson; with ``limit``, only while fewer than that many in
        force match its kind, what and the ``unless`` columns; with
        ``changes_from`` (the value when none is in force), only when the
        newest in force of its kind and what has another value. All are
        checked in the same transaction, so two writers at once can't both
        add one."""
        _check_columns(row, LESSON_COLUMNS)
        _check_columns(dict.fromkeys(unless), tuple(row))
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if limit:
                match = ["kind", "what", *unless]
                count = conn.execute(
                    "SELECT COUNT(*) FROM lessons WHERE undone_at IS NULL AND "
                    + " AND ".join(f"{column}=?" for column in match),
                    tuple(row[column] for column in match),
                ).fetchone()[0]
                if count >= limit:
                    conn.execute("ROLLBACK")
                    return None
            if changes_from is not None:
                newest = conn.execute(
                    "SELECT value FROM lessons WHERE undone_at IS NULL AND kind=? AND what=? "
                    "ORDER BY id DESC LIMIT 1",
                    (row["kind"], row["what"]),
                ).fetchone()
                current = newest["value"] if newest else changes_from
                if current == row["value"]:
                    conn.execute("ROLLBACK")
                    return None
            columns = ", ".join(row)
            lesson_id = int(
                cast(
                    int,
                    conn.execute(
                        f"INSERT INTO lessons({columns}) VALUES({', '.join('?' * len(row))})",
                        tuple(row.values()),
                    ).lastrowid,
                )
            )
            conn.execute("COMMIT")
        return lesson_id

    def lessons(self, kind: str | None = None, what: str | None = None) -> list[dict]:
        """The lessons still in force, oldest first."""
        query, args = "SELECT * FROM lessons WHERE undone_at IS NULL", []
        if kind is not None:
            query, args = query + " AND kind=?", [*args, kind]
        if what is not None:
            query, args = query + " AND what=?", [*args, what]
        with self._connect() as conn:
            rows = conn.execute(query + " ORDER BY id", args).fetchall()
        return [dict(row) for row in rows]

    def undo_lesson(self, lesson_id: int, now: float) -> bool:
        with _lock, self._connect() as conn:
            return bool(
                conn.execute(
                    "UPDATE lessons SET undone_at=? WHERE id=? AND undone_at IS NULL",
                    (now, lesson_id),
                ).rowcount
            )

    def bump_counts(self, key: str, day: str, names: Sequence[str], keep_days: int = 14) -> None:
        """Adds one to each of ``names`` under ``day`` in the setting ``key``
        ({day: {name: n}}), in one write, keeping the newest ``keep_days`` days."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute(
                    "SELECT value_json FROM settings WHERE key=?", (key,)
                ).fetchone()
                try:
                    days = json.loads(found["value_json"]) if found else {}
                except ValueError:
                    days = {}
                days = days if isinstance(days, dict) else {}
                today = days.get(day)
                today = today if isinstance(today, dict) else {}
                for name in names:
                    held = today.get(name)
                    today[name] = (
                        held if isinstance(held, int) and not isinstance(held, bool) else 0
                    ) + 1
                days[day] = today
                days = {d: days[d] for d in sorted(days)[-keep_days:]}
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (key, json.dumps(days)),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def signals(self, since: float = 0.0) -> list[dict]:
        """The signals from ``since`` on, oldest first."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM signals WHERE at >= ? ORDER BY at, card_id, what", (since,)
                )
            ]

    def learned(self, now: float) -> prefs.Learned:
        """What the signals add up to at ``now`` (pulse_prefs.learn), without
        what the resets in force forgot, fitted again only once either
        changes or LEARNED_FOR_S goes by: the tick asks every half minute
        while a follow-up waits to go out."""
        since = now - prefs.KEEP_S
        with self._connect() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM signals WHERE at >= ? ORDER BY at, card_id, what", (since,)
                )
            ]
            resets = tuple(
                (row["kind"], row["value"], float(row["created_at"]))
                for row in conn.execute(
                    "SELECT kind, value, created_at FROM lessons WHERE what=? AND undone_at IS NULL ORDER BY id",
                    (RESET,),
                )
            )
        if not rows and not resets:
            # Nothing to fit and nothing to keep. A host that never turned
            # Pulse on reads through a scratch store with a path of its
            # own, which would leave the cache an entry heavier per read.
            return prefs.learn(rows, now, resets)
        # From the rows just read, not read again: the fit and what the
        # cache says it was fitted from are then the same signals.
        totals = (
            len(rows),
            sum(row["at"] or 0 for row in rows),
            sum(row["useful"] or 0 for row in rows),
            sum(row["weight"] or 0 for row in rows),
        )
        kept = _learned.get(str(self.path))
        if kept is not None and kept[0] == (totals, resets) and 0 <= now - kept[1] < LEARNED_FOR_S:
            return kept[2]
        fitted = prefs.learn(rows, now, resets)
        _learned[str(self.path)] = ((totals, resets), now, fitted)
        return fitted

    def prune_signals(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM signals WHERE at < ?", (before,)).rowcount
