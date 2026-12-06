"""Pulse proposal state and its card delivery transaction."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, cast

from .store_file import StoreFile
from .store_records import (
    _PROPOSAL_MOVES,
    CARD_COLUMNS,
    _check_columns,
    _proposal,
)
from .store_signal_rows import (
    _lock,
)


class ProposalStore(StoreFile):
    def add_proposal(
        self, row: dict[str, Any], *, per_turn: int, per_day: int, day_from: float
    ) -> int | None:
        """Keeps a suggestion (pulse_proposals), unless its turn already has
        ``per_turn`` of them or ``per_day`` were made since ``day_from``:
        checked and written in one transaction. Its id, or None."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                turn = conn.execute(
                    "SELECT COUNT(*) FROM proposals WHERE attempt_id=?", (row["attempt_id"],)
                ).fetchone()[0]
                day = conn.execute(
                    "SELECT COUNT(*) FROM proposals WHERE created_at>=?", (day_from,)
                ).fetchone()[0]
                if turn >= per_turn or day >= per_day:
                    conn.execute("ROLLBACK")
                    return None
                proposal_id = int(
                    cast(
                        int,
                        conn.execute(
                            "INSERT INTO proposals(attempt_id, kind, fields, device, profile, line, created_at, expires_at) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                row["attempt_id"],
                                row["kind"],
                                json.dumps(row["fields"]),
                                row["device"],
                                row["profile"],
                                row["line"],
                                row["created_at"],
                                row["expires_at"],
                            ),
                        ).lastrowid,
                    )
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return proposal_id

    def proposal_counts(self, attempt_id: str, day_from: float) -> tuple[int, int]:
        """Suggestions made on this attempt's turn, and since ``day_from``."""
        with self._connect() as conn:
            turn = conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE attempt_id=?", (attempt_id,)
            ).fetchone()[0]
            day = conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE created_at>=?", (day_from,)
            ).fetchone()[0]
        return int(turn), int(day)

    def proposal(self, proposal_id: Any) -> dict | None:
        if isinstance(proposal_id, bool) or not isinstance(proposal_id, int):
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        return _proposal(row) if row else None

    def proposals(
        self, *, state: str | None = None, uncarded: bool = False, limit: int = 100
    ) -> list[dict]:
        """Suggestions, newest first: in ``state``, and without a card yet."""
        where, values = [], []
        if state is not None:
            where.append("state=?")
            values.append(state)
        if uncarded:
            where.append("card_id IS NULL")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM proposals{clause} ORDER BY created_at DESC, id DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [_proposal(row) for row in rows]

    def swap_proposal(self, proposal_id: int, was: dict[str, Any], **values: Any) -> bool:
        """Sets ``values`` on a suggestion only while the columns in ``was``
        still hold what was read: one write, so of two taps at once, a
        retry or another device, one moves it and the other finds it moved.
        Whether it moved."""
        unknown = (set(was) | set(values)) - set(_PROPOSAL_MOVES)
        if unknown or not was or not values:  # named into SQL
            raise ValueError(f"unknown or missing columns {sorted(unknown)!r}")
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    f"UPDATE proposals SET {', '.join(f'{key}=?' for key in values)} "
                    f"WHERE id=? AND {' AND '.join(f'{key} IS ?' for key in was)}",
                    (*values.values(), proposal_id, *was.values()),
                ).rowcount
                > 0
            )

    def add_proposal_card(self, proposal_id: int, row: dict[str, Any]) -> int | None:
        """The suggestion's card, once: the card and the link in one write,
        and nothing when another process made it first. Its id, or None."""
        _check_columns(row, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                linked = conn.execute(
                    "SELECT card_id FROM proposals WHERE id=?", (proposal_id,)
                ).fetchone()
                if linked is None or linked[0] is not None:  # gone meanwhile, or carded
                    conn.execute("ROLLBACK")
                    return None
                card_id = int(
                    cast(
                        int,
                        conn.execute(
                            f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                            tuple(row.values()),
                        ).lastrowid,
                    )
                )
                conn.execute("UPDATE proposals SET card_id=? WHERE id=?", (card_id, proposal_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return card_id

    def expire_proposals(self, now: float, *, attempts: Sequence[str] = ()) -> int:
        """Waiting suggestions past their time, and those of ``attempts``
        (turns that ended without their message), become expired."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "UPDATE proposals SET state='expired', decided_at=? "
                    "WHERE state='waiting' AND expires_at<=?",
                    (now, now),
                ).rowcount
                if attempts:
                    changed += conn.execute(
                        f"UPDATE proposals SET state='expired', decided_at=? WHERE state='waiting' "
                        f"AND attempt_id IN ({','.join('?' * len(attempts))})",
                        (now, *attempts),
                    ).rowcount
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return changed

    def prune_proposals(self, before: float) -> int:
        """Drops suggestions made before ``before`` whose card is gone too."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "DELETE FROM proposals WHERE created_at<? AND (card_id IS NULL OR card_id NOT IN "
                "(SELECT id FROM cards))",
                (before,),
            ).rowcount
