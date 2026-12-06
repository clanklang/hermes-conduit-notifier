"""Follow-up scheduling and decisions."""

from __future__ import annotations

import json
from typing import Any, cast

from .store_file import (
    StoreFile,
)
from .store_records import (
    ITEM_COLUMNS,
)
from .store_signal_rows import (
    _lock,
)


class FollowupStore(StoreFile):
    def add_asked_item(self, item: dict[str, Any], *, next_check_at: float, now: float) -> int:
        """Something the user asked Pulse to bring up (pulse_asks): an open
        commitment, said outright, with its check at ``next_check_at``, in
        one transaction so no schedule run sees it without one. Its id."""
        row = {
            "every_year": "",
            "occasion": "",
            "from_inbox": "",
            "sender": "",
            "place_words": "",
            "place_on": "",
            "explicit": 1,
            "recorded_at": now,
            "valid_from": item["mentioned_at"],
            **item,
        }
        columns = (*ITEM_COLUMNS, "asked")
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                item_id = int(
                    cast(
                        int,
                        conn.execute(
                            f"INSERT INTO items({', '.join(columns)}) VALUES({','.join('?' * len(columns))})",
                            tuple(row[column] for column in columns),
                        ).lastrowid,
                    )
                )
                conn.execute(
                    "INSERT INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                    "VALUES(?,?,'',?,?)",
                    (item_id, next_check_at, now, now),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return item_id

    def add_followup(
        self, item_id: int, *, next_check_at: float, now: float, decision: str = ""
    ) -> None:
        """A check schedule for an item that has none yet."""
        with _lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                "VALUES(?,?,?,?,?)",
                (item_id, next_check_at, decision, now, now),
            )

    def place_followup(
        self, item_id: int, *, next_check_at: float, now: float, decision: str
    ) -> None:
        """A check schedule waiting for the item's place (``decision``): a
        new one, or one still waiting for its first or next check (as
        sooner_followups brings closer), for an item a repeat named a place
        for since."""
        with _lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                "next_check_at=excluded.next_check_at, decision=excluded.decision, "
                "updated_at=excluded.updated_at WHERE followups.next_check_at IS NOT NULL "
                "AND followups.decision IN ('', 'wait', 'check failed')",
                (item_id, next_check_at, decision, now, now),
            )

    def end_followups(self, *, keep: set, now: float, only: int | None = None) -> None:
        """Stops checking items no longer open (``only``: just that one).
        A follow-up waiting to be told, told or undelivered keeps its row."""
        with _lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT item_id FROM followups WHERE next_check_at IS NOT NULL"
                + (" AND item_id=?" if only is not None else ""),
                (only,) if only is not None else (),
            ).fetchall()
            for row in rows:
                if row["item_id"] not in keep:
                    conn.execute(
                        "UPDATE followups SET next_check_at=NULL, decision='closed', updated_at=? "
                        "WHERE item_id=?",
                        (now, row["item_id"]),
                    )

    def sooner_followups(self, factor: float, now: float) -> None:
        """Brings every waiting check closer by ``factor`` (never before now).
        One the user asked Pulse to bring up (pulse_asks) keeps its time."""
        with _lock, self._connect() as conn:
            conn.execute(
                "UPDATE followups SET next_check_at = ? + (next_check_at - ?) * ?, updated_at=? "
                "WHERE next_check_at > ? AND decision IN ('', 'wait', 'check failed') "
                "AND item_id NOT IN (SELECT id FROM items WHERE asked != '')",
                (now, now, factor, now, now),
            )

    def followup(self, item_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM followups WHERE item_id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def due_followups(self, now: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM followups WHERE next_check_at IS NOT NULL AND next_check_at <= ? "
                "ORDER BY next_check_at",
                (now,),
            ).fetchall()
        return [dict(row) for row in rows]

    def decide_followup(
        self,
        item_id: int,
        *,
        decision: str,
        news: str,
        why: str,
        checks: int,
        next_check_at: float | None,
        now: float,
        failures: int = 0,
        timing: dict[str, Any] | None = None,
    ) -> None:
        """``failures``: checks failed in a row (any decision resets it).
        ``timing``: when its news may push (pulse_followup.followup_timing),
        kept as given; None clears it."""
        with _lock, self._connect() as conn:
            conn.execute(
                "UPDATE followups SET decision=?, news=?, why=?, checks=?, failures=?, next_check_at=?, "
                "updated_at=?, timing=? WHERE item_id=?",
                (
                    decision,
                    news,
                    why,
                    checks,
                    failures,
                    next_check_at,
                    now,
                    json.dumps(timing, sort_keys=True) if timing else "",
                    item_id,
                ),
            )

    def set_followup_pick(self, item_id: int, pick: str) -> None:
        """The pick (pulse_picks, JSON; "" for none) of the news a check
        just decided, which the follow-up's card keeps."""
        with _lock, self._connect() as conn:
            conn.execute("UPDATE followups SET pick=? WHERE item_id=?", (pick, item_id))

    def followups_to_tell(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM followups WHERE decision='tell' ORDER BY updated_at"
            ).fetchall()
        return [dict(row) for row in rows]

    def followups(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM followups ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def followup_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT decision, COUNT(*) AS n FROM followups GROUP BY decision"
            ).fetchall()
        return {(row["decision"] or "waiting"): row["n"] for row in rows}
