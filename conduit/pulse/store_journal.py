"""Candidate runs and related-card lookups."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any, cast

from .store_candidate_rows import (
    _brought_rows,
    _came_up,
    _came_up_rows,
    _card_open,
    _insert_candidates,
    _thing_since,
    things,
)
from .store_file import (
    StoreFile,
)
from .store_records import (
    CANDIDATE_COLUMNS,
    CARD_COLUMNS,
    NOTICED,
    _check_columns,
)
from .store_signal_rows import (
    _lock,
)


class JournalStore(StoreFile):
    def add_candidates(
        self, run_id: str, rows: Sequence[dict[str, Any]], *, now: float
    ) -> list[int]:
        """Journals a run's candidates; their ids, in order."""
        for row in rows:
            _check_columns(row, CANDIDATE_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ids = _insert_candidates(conn, run_id, rows, now)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return ids

    def finish_run(
        self, key: str, run: dict, rows: Sequence[dict[str, Any]], done: dict, *, now: float
    ) -> bool:
        """Journals a run's candidates and sets ``key`` to ``done``, in one
        write and only while ``key`` still holds ``run``: a run given up on
        meanwhile journals nothing."""
        for row in rows:
            _check_columns(row, CANDIDATE_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute(
                    "SELECT value_json FROM settings WHERE key=?", (key,)
                ).fetchone()
                try:
                    current = json.loads(found["value_json"]) if found else None
                except ValueError:
                    current = None
                if current != run:
                    conn.execute("ROLLBACK")
                    return False
                _insert_candidates(conn, run["id"], rows, now)
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (key, json.dumps(done)),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return True

    def card_candidate(self, card_id: int) -> dict | None:
        """The journaled candidate a report card came from, while the journal
        keeps it; None for one from before candidate lists, or pruned."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM candidates WHERE card_id=? ORDER BY id DESC LIMIT 1", (card_id,)
            ).fetchone()
        return dict(row) if row else None

    def left_out(self, since: float, limit: int, on_the_way: str = "") -> list[dict]:
        """The candidates journaled from ``since`` on that didn't come up,
        newest first, each with the thing it is about (``things``) as
        ``thing``, whether that thing came up (``_came_up_rows``, with what
        report run ``on_the_way`` picked) in the same run or later as
        ``later``, and as ``card_id`` the card it was brought up as
        (``bring_up``), or another candidate about the same thing was,
        however long ago (``_brought_rows``). A card that has been pruned
        isn't named, since bringing the thing up would make another."""
        with self._connect() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM candidates WHERE created_at >= ? AND decision!='surfaced' "
                    "ORDER BY created_at DESC, id LIMIT ?",
                    (since, limit),
                )
            ]
            came = _came_up_rows(conn, since, on_the_way)
            held = _brought_rows(conn)
        thing = things([*rows, *came, *held])
        came_up = _came_up(came, thing)
        kept = {row["card_id"] for row in held}
        brought: dict[Any, int] = {}
        for row in held:
            key = thing(row)
            if key is not None:
                brought.setdefault(key, row["card_id"])
        for row in rows:
            row["thing"] = thing(row)
            if row["card_id"] not in kept:
                row["card_id"] = brought.get(row["thing"])
            row["later"] = came_up.get(row["thing"], -math.inf) >= row["created_at"]
        return rows

    def latest_candidate_at(self) -> float | None:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(created_at) FROM candidates").fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def candidate(self, candidate_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        return dict(row) if row else None

    def bring_up(
        self, candidate_id: int, row: dict[str, Any], since: float, on_the_way: str = ""
    ) -> int | None:
        """Makes a card of a candidate that didn't come up (``row``, its
        columns) and notes it on the candidate, in one write: its signals
        carry the candidate's kind, place and band. The card it already has,
        if another tap made one first (and it's still kept), or that another
        candidate about the same thing was brought up as, however long ago,
        which ``left_out`` names; None when the journal no longer has the
        candidate, or the thing came up meanwhile, read as ``left_out``
        reads it from ``since`` (and ``on_the_way``): it hides what came up,
        but a list read before still offers it."""
        _check_columns(row, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute(
                    "SELECT item_id, text, created_at, card_id, "
                    "EXISTS(SELECT 1 FROM cards WHERE cards.id=candidates.card_id) "
                    "AS kept FROM candidates WHERE id=?",
                    (candidate_id,),
                ).fetchone()
                if found is None or (found["card_id"] is not None and found["kept"]):
                    conn.execute("ROLLBACK")
                    return None if found is None else int(found["card_id"])
                came_up, made = _thing_since(conn, found, since, on_the_way)
                if came_up or made is not None:
                    conn.execute("ROLLBACK")
                    return made
                card_id = int(
                    cast(
                        int,
                        conn.execute(
                            f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                            tuple(row.values()),
                        ).lastrowid,
                    )
                )
                conn.execute("UPDATE candidates SET card_id=? WHERE id=?", (card_id, candidate_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return card_id

    def card_chat_title(self, profile: str, chat_id: str) -> str:
        """The title the newest card from this chat gave it; "" for none."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT chat_title FROM cards WHERE profile=? AND chat_id=? AND chat_title!='' "
                "ORDER BY id DESC LIMIT 1",
                (profile, chat_id),
            ).fetchone()
        return row["chat_title"] if row else ""

    def run_candidates(self, run_id: str) -> list[dict]:
        """A run's candidates: its picks in their order, then the rest as listed."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM candidates WHERE run_id=? ORDER BY rank IS NULL, rank, id",
                    (run_id,),
                )
            ]

    def candidate_runs(self, limit: int) -> list[str]:
        """The runs with candidates journaled, newest first."""
        with self._connect() as conn:
            return [
                row["run_id"]
                for row in conn.execute(
                    "SELECT run_id FROM candidates GROUP BY run_id ORDER BY MAX(id) DESC LIMIT ?",
                    (limit,),
                )
            ]

    def add_run(
        self,
        run_id: str,
        rows: Sequence[dict[str, Any]],
        cards: dict[int, dict[str, Any]],
        *,
        now: float,
    ) -> list[int]:
        """Journals a run's candidates and adds the cards its picks became
        (``cards``: a row's place in ``rows``, its card), each linked to its
        candidate, in one write: a look ahead (pulse_ahead) never journals a
        pick without its card, or a card without its journal. The cards'
        ids, in their rows' order."""
        for row in rows:
            _check_columns(row, CANDIDATE_COLUMNS)
        for card in cards.values():
            _check_columns(card, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ids = _insert_candidates(conn, run_id, rows, now)
                made = []
                for n in sorted(cards):
                    card = cards[n]
                    card_id = int(
                        cast(
                            int,
                            conn.execute(
                                f"INSERT INTO cards({', '.join(card)}) "
                                f"VALUES({', '.join('?' * len(card))})",
                                tuple(card.values()),
                            ).lastrowid,
                        )
                    )
                    conn.execute("UPDATE candidates SET card_id=? WHERE id=?", (card_id, ids[n]))
                    made.append(card_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return made

    def ref_cards(self, refs: Sequence[str]) -> list[dict]:
        """The cards candidates with one of ``refs`` made, each with its
        candidate's ``ref``."""
        refs = [ref for ref in dict.fromkeys(refs) if ref]
        if not refs:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cards.*, candidates.ref AS ref FROM candidates JOIN cards ON cards.id=candidates.card_id "
                f"WHERE candidates.ref IN ({','.join('?' * len(refs))})",
                refs,
            ).fetchall()
        return [dict(row) for row in rows]

    def open_cards_about(
        self, item_ids: Sequence[int], refs: Sequence[str], kinds: Sequence[str]
    ) -> list[dict]:
        """The cards of ``kinds`` about any of ``item_ids`` (the card's item)
        or ``refs`` (its candidate's) that are still open: not marked done,
        not put away for good (one resting with Not now comes back) and not
        rated not useful ("wrong time" only puts it off). Each with its
        candidate's ``ref`` (None for none)."""
        item_ids = list(dict.fromkeys(item_ids))
        refs = [ref for ref in dict.fromkeys(refs) if ref]
        if not (item_ids or refs) or not kinds:
            return []
        about = " OR ".join(
            clause
            for clause in (
                f"cards.item_id IN ({','.join('?' * len(item_ids))})" if item_ids else "",
                f"candidates.ref IN ({','.join('?' * len(refs))})" if refs else "",
            )
            if clause
        )
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cards.*, candidates.ref AS ref FROM cards LEFT JOIN candidates ON candidates.card_id=cards.id "
                f"WHERE ({about}) AND cards.kind IN ({','.join('?' * len(kinds))}) "
                "AND cards.id NOT IN (SELECT card_id FROM card_done) "
                "AND (cards.dismissed_at IS NULL OR cards.rest_until IS NOT NULL) "
                "AND NOT (coalesce(cards.rating, '')='down' AND coalesce(cards.reason, '')!='wrong_time')",
                (*item_ids, *refs, *kinds),
            ).fetchall()
        return [dict(row) for row in rows]

    def open_cards_on(self, topics: Sequence[str], since: float) -> list[dict]:
        """The "noticed" cards on any of ``topics`` made since ``since`` that
        are still open, as open_cards_about counts it, each with its
        candidate's ``ref`` (None for none)."""
        topics = [topic for topic in dict.fromkeys(topics) if topic]
        if not topics:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cards.*, candidates.ref AS ref FROM cards LEFT JOIN candidates ON candidates.card_id=cards.id "
                "WHERE cards.kind=? AND cards.created_at>=? "
                f"AND cards.topic IN ({','.join('?' * len(topics))}) "
                "AND cards.id NOT IN (SELECT card_id FROM card_done) "
                "AND (cards.dismissed_at IS NULL OR cards.rest_until IS NOT NULL) "
                "AND NOT (coalesce(cards.rating, '')='down' AND coalesce(cards.reason, '')!='wrong_time')",
                (NOTICED, since, *topics),
            ).fetchall()
        return [dict(row) for row in rows]

    def open_cards_with(self, subjects: Sequence[str], since: float) -> list[dict]:
        """The open cards (follow-ups and report items) about any of
        ``subjects`` (pulse_picks) made or updated since ``since``, newest first."""
        subjects = [subject for subject in dict.fromkeys(subjects) if subject]
        if not subjects:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cards WHERE kind IN ('followup', ?) "
                f"AND subject IN ({','.join('?' * len(subjects))}) AND max(coalesce(updated_at, 0), created_at)>=? "
                "AND id NOT IN (SELECT card_id FROM card_done) "
                "AND (dismissed_at IS NULL OR rest_until IS NOT NULL) "
                "AND NOT (coalesce(rating, '')='down' AND coalesce(reason, '')!='wrong_time') "
                "ORDER BY max(coalesce(updated_at, 0), created_at) DESC, id DESC",
                (NOTICED, *subjects, since),
            ).fetchall()
        return [dict(row) for row in rows]

    def card_open(self, card_id: int) -> bool:
        with self._connect() as conn:
            return _card_open(conn, card_id)

    def closed_cards_on(self, topics: Sequence[str], since: float) -> list[dict]:
        """The "noticed" cards on any of ``topics`` the user closed since
        ``since`` (however old the card): marked done, put away for good, or
        rated not useful ("wrong time" only puts it off); each with its
        candidate's ``ref``."""
        topics = [topic for topic in dict.fromkeys(topics) if topic]
        if not topics:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cards.*, candidates.ref AS ref FROM cards LEFT JOIN candidates ON candidates.card_id=cards.id "
                "WHERE cards.kind=? "
                f"AND cards.topic IN ({','.join('?' * len(topics))}) "
                "AND (cards.id IN (SELECT card_id FROM card_done WHERE done_at>=? AND done_by!='incident') "
                "OR (cards.dismissed_at IS NOT NULL AND cards.rest_until IS NULL AND cards.dismissed_at>=?) "
                "OR (coalesce(cards.rating, '')='down' AND coalesce(cards.reason, '')!='wrong_time' "
                "AND coalesce(cards.rated_at, cards.created_at)>=?))",
                (NOTICED, *topics, since, since, since),
            ).fetchall()
        return [dict(row) for row in rows]

    def away_refs(self, prefix: str) -> set[str]:
        """The refs starting with ``prefix`` whose candidates made a card the
        user put away for good (dismissed with no rest) or rated not
        useful ("wrong time" only puts it off)."""
        with self._connect() as conn:
            return {
                row["ref"]
                for row in conn.execute(
                    "SELECT DISTINCT candidates.ref AS ref FROM candidates JOIN cards ON cards.id=candidates.card_id "
                    "WHERE substr(candidates.ref, 1, ?)=? AND ((cards.rating='down' AND cards.reason!='wrong_time') OR "
                    "(cards.dismissed_at IS NOT NULL AND cards.rest_until IS NULL))",
                    (len(prefix), prefix),
                )
            }

    def journaled_refs(self, refs: Sequence[str]) -> set[str]:
        """Which of ``refs`` a candidate in the journal carries."""
        refs = [ref for ref in dict.fromkeys(refs) if ref]
        if not refs:
            return set()
        with self._connect() as conn:
            return {
                row["ref"]
                for row in conn.execute(
                    f"SELECT DISTINCT ref FROM candidates WHERE ref IN ({','.join('?' * len(refs))})",
                    refs,
                )
            }

    def release_held(self, run_prefix: str, before: float) -> int:
        """Puts on the screen (level ``screen``) the cards held for the
        morning brief that runs whose id starts with ``run_prefix`` made
        before ``before`` and no brief took: a look ahead's are for that
        day's brief only. How many."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE cards SET level='screen' WHERE level='brief' AND briefed_at IS NULL AND created_at < ? "
                "AND id IN (SELECT card_id FROM candidates WHERE card_id IS NOT NULL AND substr(run_id, 1, ?)=?)",
                (before, len(run_prefix), run_prefix),
            ).rowcount

    def prune_candidates(self, before: float) -> int:
        """Drops the candidates journaled before ``before``; how many went."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM candidates WHERE created_at < ?", (before,)).rowcount

    def item_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS n FROM items WHERE status='open' AND superseded_at IS NULL "
                "GROUP BY kind"
            ).fetchall()
        return {row["kind"]: row["n"] for row in rows}
