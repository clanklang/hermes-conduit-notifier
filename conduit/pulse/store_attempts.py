"""Pulse delivery attempts, report ratings and outcomes."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .store_file import StoreFile
from .store_records import (
    DELIVERED,
    FINAL,
    IN_FLIGHT,
    SUBMITTED,
    _listed,
    looked_labels,
    text_digest,
)
from .store_settings import (
    SPLIT_ITEMS,
    SPLIT_REPORTS,
)
from .store_signal_rows import (
    _lock,
)


def in_flight_attempts(path: Path, busy_timeout_s: float = 1.0) -> list[tuple[str, float, str]]:
    """Each attempt in flight as (home chat, when it was made, detail):
    read-only, without the schema setup opening the store does, as Pulse's
    tool hook asks this for every call in every chat."""
    marks = ",".join("?" * len(IN_FLIGHT))
    conn = sqlite3.connect(
        f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=busy_timeout_s
    )
    try:
        rows = conn.execute(
            f"SELECT session_key, created_at, detail FROM attempts WHERE state IN ({marks})",
            IN_FLIGHT,
        ).fetchall()
    finally:
        conn.close()
    return [(key or "", float(made or 0.0), detail or "") for key, made, detail in rows]


class AttemptStore(StoreFile):
    def add_attempt(
        self,
        *,
        attempt_id: str,
        item_id: str,
        attempt: int,
        kind: str,
        tag: str,
        text: str,
        session_key: str,
    ) -> None:
        """Written before inject_message is called, so a crash right after the
        call still leaves a record for the reconciler to look up."""
        now = time.time()
        with _lock, self._connect() as conn:
            # The whole text's digest outlives trim_finished: the memory guard
            # (room_memory) still tells the turn from the user's once the text is cut.
            conn.execute(
                "INSERT INTO attempts(attempt_id, item_id, attempt, kind, tag, text, session_key, state, "
                "created_at, updated_at, text_sha) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt_id,
                    item_id,
                    attempt,
                    kind,
                    tag,
                    text,
                    session_key,
                    SUBMITTED,
                    now,
                    now,
                    text_digest(text),
                ),
            )

    def update_attempt(
        self,
        attempt_id: str,
        *,
        state: str | None = None,
        detail: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        sets = ["updated_at=?"]
        values: list[float | str] = [time.time()]
        for column, value in (("state", state), ("detail", detail), ("turn_id", turn_id)):
            if value is not None:
                sets.append(f"{column}=?")
                values.append(value)
        with _lock, self._connect() as conn:
            conn.execute(
                f"UPDATE attempts SET {', '.join(sets)} WHERE attempt_id=?", (*values, attempt_id)
            )

    def attempt_by_tag(self, tag: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM attempts WHERE tag=?", (tag,)).fetchone()
        return dict(row) if row else None

    def attempt(self, attempt_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
        return dict(row) if row else None

    def note_looked(self, attempt_id: str, labels: Sequence[str]) -> None:
        """Adds what a Pulse turn looked up (pulse_tools labels) to its
        attempt, each once, in the order first used: its cards' Why?."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT looked FROM attempts WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
                if row is not None:
                    looked = looked_labels(row["looked"])
                    looked += [label for label in dict.fromkeys(labels) if label not in looked]
                    conn.execute(
                        "UPDATE attempts SET looked=? WHERE attempt_id=?",
                        (json.dumps(looked), attempt_id),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def in_flight(self) -> list[dict]:
        marks = ",".join("?" * len(IN_FLIGHT))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM attempts WHERE state IN ({marks}) ORDER BY created_at", IN_FLIGHT
            ).fetchall()
        return [dict(row) for row in rows]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def looked_attempts(self, limit: int = 20) -> list[dict]:
        """The latest attempts whose turn looked something up, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE looked != '' ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def failing_streak(self, limit: int = 100) -> list[dict]:
        """The attempts that finished since the last one Hermes delivered
        finished, newest first, at most ``limit`` (``pulse.turn_trouble``):
        every one of them failed, was refused or was never admitted. Counted
        from when each finished, so a report that sat queued and was
        delivered after them still clears them."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(updated_at) AS at FROM attempts WHERE state=?", (DELIVERED,)
            ).fetchone()
            after = row["at"] if row and row["at"] is not None else -math.inf
            rows = conn.execute(
                f"SELECT * FROM attempts WHERE updated_at>? AND state IN ({','.join('?' * len(FINAL))}) "
                "ORDER BY updated_at DESC LIMIT ?",
                (after, *FINAL, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_delivered_at(self) -> float | None:
        """When the newest attempt Hermes delivered, of any kind, was delivered."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(updated_at) AS at FROM attempts WHERE state=?", (DELIVERED,)
            ).fetchone()
        return row["at"] if row and row["at"] is not None else None

    def last_attempt_at(self, kind: str) -> float | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(created_at) AS at FROM attempts WHERE kind=?", (kind,)
            ).fetchone()
        return row["at"] if row and row["at"] is not None else None

    def trim_finished(self, kind: str) -> None:
        """Cuts finished attempts of ``kind`` down to their first line: the
        full text was only kept to recognise the turn, and Hermes's own
        transcript has it."""
        marks = ",".join("?" * len(FINAL))
        with _lock, self._connect() as conn:
            conn.execute(
                f"UPDATE attempts SET text = substr(text, 1, instr(text || char(10), char(10)) - 1) "
                f"WHERE kind=? AND state IN ({marks}) AND instr(text, char(10)) > 0",
                (kind, *FINAL),
            )

    def attempts_for_suffix(self, suffix: str) -> list[dict]:
        """Attempts whose item id ends with ``suffix`` (a follow-up's attempts
        each get a fresh id ending with its item), oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE substr(item_id, -?) = ? ORDER BY created_at, attempt",
                (len(suffix), suffix),
            ).fetchall()
        return [dict(row) for row in rows]

    def retire_attempts(self, suffix: str) -> None:
        """Moves an item's attempts out of ``attempts_for_suffix``'s reach: a
        follow-up's next news is sent and settled on its own attempts."""
        with _lock, self._connect() as conn:
            conn.execute(
                "UPDATE attempts SET item_id = item_id || '-done' WHERE substr(item_id, -?) = ?",
                (len(suffix), suffix),
            )

    def attempts_since(self, kind: str, since: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE kind=? AND created_at >= ? ORDER BY created_at",
                (kind, since),
            ).fetchall()
        return [dict(row) for row in rows]

    def counts(self, kind: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM attempts WHERE kind=? GROUP BY state", (kind,)
            ).fetchall()
        return {row["state"]: row["n"] for row in rows}

    def set_ratings(self, attempt_id: str, items_json: str, ratings_json: str) -> bool:
        """Stores a report's items and ratings; True when they changed. A
        report split into cards takes none: it's rated on its cards."""
        with _lock, self._connect() as conn:
            if str(attempt_id) in _listed(conn, SPLIT_REPORTS):
                return False
            row = conn.execute(
                "SELECT items_json, ratings_json FROM report_ratings WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is not None and row["items_json"] == SPLIT_ITEMS:
                return False
            if row is not None and (row["items_json"], row["ratings_json"]) == (
                items_json,
                ratings_json,
            ):
                return False
            conn.execute(
                "INSERT INTO report_ratings(attempt_id, items_json, ratings_json, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(attempt_id) DO UPDATE SET items_json=excluded.items_json, "
                "ratings_json=excluded.ratings_json, updated_at=excluded.updated_at",
                (attempt_id, items_json, ratings_json, time.time()),
            )
        return True

    def all_ratings(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM report_ratings ORDER BY attempt_id").fetchall()
        return [dict(row) for row in rows]

    def add_outcome(self, row: dict[str, Any]) -> None:
        columns = (
            "at",
            "session_id",
            "turn_id",
            "task_id",
            "tool_call_id",
            "tool",
            "action",
            "label",
            "args_digest",
            "status",
            "error_type",
            "error",
            "ids_json",
            "duration_ms",
        )
        with _lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO outcomes({', '.join(columns)}) VALUES({','.join('?' * len(columns))})",
                tuple(row[column] for column in columns),
            )

    def recent_outcomes(self, limit: int = 20, *, session_id: str | None = None) -> list[dict]:
        where, params = ("WHERE session_id=? ", (session_id,)) if session_id else ("", ())
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM outcomes {where}ORDER BY id DESC LIMIT ?", (*params, limit)
            ).fetchall()
        return [dict(row) for row in rows]

    def outcomes_between(
        self, session_id: str, start: float, end: float, limit: int = 50
    ) -> list[dict]:
        with self._connect() as conn:
            # The latest win a cut: they sit nearest the rows they're shown with.
            rows = conn.execute(
                "SELECT * FROM outcomes WHERE session_id=? AND at >= ? AND at <= ? ORDER BY at DESC "
                "LIMIT ?",
                (session_id, start, end, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def outcome_counts(self, since: float) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM outcomes WHERE at >= ? GROUP BY status", (since,)
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def prune_outcomes(self, *, before: float, keep: int) -> int:
        """Drops outcomes older than ``before``, and the oldest past ``keep``."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            removed = conn.execute("DELETE FROM outcomes WHERE at < ?", (before,)).rowcount
            removed += conn.execute(
                "DELETE FROM outcomes WHERE id <= (SELECT id FROM outcomes ORDER BY id DESC "
                "LIMIT 1 OFFSET ?)",
                (keep,),
            ).rowcount
            conn.execute("COMMIT")
        return removed
