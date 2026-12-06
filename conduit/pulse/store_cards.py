"""Pulse card creation, visibility and retention."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any, cast

from .store_candidate_rows import (
    _card_open,
)
from .store_file import (
    StoreFile,
)
from .store_records import (
    CARD_COLUMNS,
    INCIDENT,
    MOMENT,
    NOTICED,
    WRONG_TIME,
    _check_columns,
    _listed,
)
from .store_settings import (
    SPLIT_ITEMS,
    SPLIT_REPORTS,
)
from .store_signal_rows import (
    _lock,
)


class CardStore(StoreFile):
    def add_card(self, row: dict[str, Any]) -> int:
        _check_columns(row, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            columns = ", ".join(row)
            return int(
                cast(
                    int,
                    conn.execute(
                        f"INSERT INTO cards({columns}) VALUES({', '.join('?' * len(row))})",
                        tuple(row.values()),
                    ).lastrowid,
                )
            )

    def add_cards(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        attempt: str = "",
        marks: Sequence[str] = (),
        keep: int = 50,
        links: Sequence[int] = (),
        updates: Sequence[tuple[int, dict[str, Any]]] = (),
        closes: Sequence[int] = (),
        now: float | None = None,
    ) -> list[int]:
        """Adds these cards in one transaction, all or none. With ``attempt``,
        it's appended to each list setting in ``marks`` (the last ``keep``)
        in the same write, so the mark can't be lost apart from the cards;
        and an attempt any of them already holds adds nothing (another
        process got there first). A report split into cards (SPLIT_REPORTS in
        ``marks``) loses its typed ratings in the same write: it's rated on
        its cards from then on, so an item counts once. ``links`` are the
        journaled candidates the cards come from, one per row, noted on each
        in the same write (pulse_candidates).

        ``updates`` and ``closes`` are what picks did to open cards
        (pulse_picks), in the same write: each update is a card id, the
        columns it rewrites and, under "fallback", the row (and under
        "link", the candidate) to add instead when that card closed
        meanwhile; each close is a card id, marked done by INCIDENT unless
        it's marked already. Ids returned: the added cards, then each
        update's card, in order (the fallback's when it took its place)."""
        for row in rows:
            _check_columns(row, CARD_COLUMNS)
        for _, change in updates:
            _check_columns(
                {k: v for k, v in change.items() if k not in ("fallback", "link")}, CARD_COLUMNS
            )
            _check_columns(change["fallback"], CARD_COLUMNS)
        if links and len(links) != len(rows):
            raise ValueError(f"{len(links)} candidate links for {len(rows)} cards")
        now = time.time() if now is None else now
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                lists = {key: _listed(conn, key) for key in (marks if attempt else ())}
                if marks and attempt and any(attempt in listed for listed in lists.values()):
                    conn.execute("ROLLBACK")
                    return []
                ids = [
                    int(
                        cast(
                            int,
                            conn.execute(
                                f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                                tuple(row.values()),
                            ).lastrowid,
                        )
                    )
                    for row in rows
                ]
                conn.executemany(
                    "UPDATE candidates SET card_id=? WHERE id=?",
                    list(zip(ids, links, strict=False)),
                )
                for card_id, change in updates:
                    fields = {k: v for k, v in change.items() if k not in ("fallback", "link")}
                    if _card_open(conn, card_id):
                        conn.execute(
                            f"UPDATE cards SET {', '.join(f'{k}=?' for k in fields)}, updated_at=?, "
                            "seen_at=NULL WHERE id=?",
                            (*fields.values(), now, card_id),
                        )
                    else:
                        row = change["fallback"]
                        card_id = int(
                            cast(
                                int,
                                conn.execute(
                                    f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                                    tuple(row.values()),
                                ).lastrowid,
                            )
                        )
                    if change.get("link") is not None:
                        conn.execute(
                            "UPDATE candidates SET card_id=? WHERE id=?", (card_id, change["link"])
                        )
                    ids.append(card_id)
                for card_id in closes:
                    if _card_open(conn, card_id):
                        conn.execute(
                            "INSERT INTO card_done(card_id, done_at, done_by, prior_json) VALUES(?,?,?,'{}')",
                            (card_id, now, INCIDENT),
                        )
                        conn.execute(
                            "UPDATE card_acts SET check_at=NULL WHERE card_id=?", (card_id,)
                        )
                if SPLIT_REPORTS in lists:
                    # Its typed ratings go, and the row stays as a mark that
                    # outlasts the trimmed list, so none are read back later.
                    conn.execute(
                        "INSERT INTO report_ratings(attempt_id, items_json, ratings_json, updated_at) "
                        "VALUES(?, ?, '[]', ?) ON CONFLICT(attempt_id) DO UPDATE SET "
                        "items_json=excluded.items_json, ratings_json='[]', updated_at=excluded.updated_at",
                        (attempt, SPLIT_ITEMS, time.time()),
                    )
                for key, value in lists.items():
                    conn.execute(
                        "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                        (key, json.dumps(([*value, attempt])[-keep:])),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return ids

    def rated_cards(self, kind: str) -> list[dict]:
        """``kind``'s cards the user rated useful or not: not "wrong time",
        which rates when a card came, not the card."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT item_id, topic, rating, rated_at FROM cards WHERE kind=? AND rating!='' AND reason!=?",
                    (kind, WRONG_TIME),
                )
            ]

    def card(self, card_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        return dict(row) if row else None

    def touched_cards(self, limit: int) -> list[dict]:
        """The cards made or last updated most recently (pulse_picks), newest
        first, but those held for a moment."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cards WHERE level!=? ORDER BY max(coalesce(updated_at, 0), created_at) DESC, "
                "id DESC LIMIT ?",
                (MOMENT, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def cards(self, limit: int = 100, without: Sequence[str] = ()) -> list[dict]:
        """The newest cards, but those of the kinds in ``without`` and those
        held for a moment (``moment_cards``), newest first: newest by their
        last word, so one a pick updated lately is among them however old
        (pulse_picks), listed by when it was made."""
        clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM (SELECT * FROM cards WHERE level!=?{clause} "
                "ORDER BY max(coalesce(updated_at, 0), created_at) DESC, id DESC LIMIT ?) "
                "ORDER BY created_at DESC, id DESC",
                (MOMENT, *without, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def unseen_cards(self, without: Sequence[str] = ()) -> int:
        clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
        with self._connect() as conn:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM cards WHERE seen_at IS NULL AND level!=?{clause}",
                    (MOMENT, *without),
                ).fetchone()[0]
            )

    def see_cards(self, ids: list[int] | None, now: float, without: Sequence[str] = ()) -> int:
        """Marks cards seen: these, or every one ``cards`` gives but those
        of the kinds in ``without`` when ``ids`` is None."""
        with _lock, self._connect() as conn:
            if ids is None:
                clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
                return conn.execute(
                    f"UPDATE cards SET seen_at=? WHERE seen_at IS NULL AND level!=?{clause}",
                    (now, MOMENT, *without),
                ).rowcount
            if not ids:
                return 0
            return conn.execute(
                f"UPDATE cards SET seen_at=? WHERE seen_at IS NULL AND id IN ({','.join('?' * len(ids))})",
                (now, *ids),
            ).rowcount

    def card_for(self, kind: str, item_id: int, news: str) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM cards WHERE kind=? AND item_id=? AND news=?", (kind, item_id, news)
            ).fetchone()
        return int(row["id"]) if row else None

    def card_for_message(self, kind: str, chat_id: str, message_id: int) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM cards WHERE kind=? AND chat_id=? AND message_id=?",
                (kind, chat_id, message_id),
            ).fetchone()
        return int(row["id"]) if row else None

    def brought_by(self, brief: str) -> int:
        """How many held cards the brief ``brief`` brought (stamped once it
        was delivered: pulse_brief.settle)."""
        with self._connect() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE brief=? AND kind!='brief'", (brief,)
                ).fetchone()[0]
            )

    def held_count(self) -> int:
        with self._connect() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE level='brief' AND briefed_at IS NULL "
                    "AND dismissed_at IS NULL "
                    "AND id NOT IN (SELECT card_id FROM card_done)"
                ).fetchone()[0]
            )

    def held_cards(self, limit: int) -> list[dict]:
        """Cards waiting for the morning brief, oldest first (not one the
        user already marked done or swiped away)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cards WHERE level='brief' AND briefed_at IS NULL "
                "AND dismissed_at IS NULL AND id NOT IN (SELECT card_id FROM card_done) "
                "ORDER BY created_at, id LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def moment_cards(self) -> list[dict]:
        """The cards held for a moment (pulse_places), oldest first, each
        with ``done``: marked done while it waited (pulse_followup.
        check_held)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT *, id IN (SELECT card_id FROM card_done) AS done FROM cards WHERE level=? "
                "ORDER BY created_at, id",
                (MOMENT,),
            ).fetchall()
        return [{**dict(row), "done": bool(row["done"])} for row in rows]

    def swap_card_moment(self, card_id: int, old: str, new: str) -> bool:
        """Sets what a held card waits for (its ``moment``, JSON) if it's still
        held and still ``old``; whether it did."""
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET moment=? WHERE id=? AND level=? AND moment=?",
                    (new, card_id, MOMENT, old),
                ).rowcount
                > 0
            )

    def release_card(
        self,
        card_id: int,
        *,
        level: str,
        now: float,
        why: str,
        news: str | None = None,
        looked: str | None = None,
        fresh: bool = True,
    ) -> bool:
        """Puts a card held for a moment on the screen at ``level``, its Why?
        now ``why``, with ``news`` and ``looked`` when given (the turn that
        brought it up said it); ``fresh``: as new, at the top of the list,
        else where it was made, seen. What it waited for goes, so no place
        or time the user was there stays on it. Whether it was still held."""
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET level=?, why=?, news=COALESCE(?, news), looked=COALESCE(?, looked), moment='', "
                    "created_at=CASE WHEN ? THEN ? ELSE created_at END, "
                    "seen_at=CASE WHEN ? THEN NULL ELSE COALESCE(seen_at, ?) END WHERE id=? AND level=?",
                    (level, why, news, looked, fresh, now, fresh, now, card_id, MOMENT),
                ).rowcount
                > 0
            )

    def found_cards(self, since: float) -> list[dict]:
        """Report items Pulse found on its own (nothing remembered behind
        them) since ``since`` that are on the screen: not held for the brief,
        put away, rated not useful (Wrong time is only about when) or marked
        done, and not tapped Do it on (its check reads the chat) or put back
        with Undo after Pulse marked it; oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cards WHERE kind=? AND item_id IS NULL AND created_at > ? "
                "AND NOT (level='brief' AND briefed_at IS NULL) AND level!='moment' "
                "AND dismissed_at IS NULL "
                "AND NOT (rating='down' AND reason!=?) AND id NOT IN (SELECT card_id FROM card_done) "
                "AND id NOT IN (SELECT card_id FROM card_acts) AND put_back_at IS NULL "
                "ORDER BY created_at, id",
                (NOTICED, since, WRONG_TIME),
            ).fetchall()
        return [dict(row) for row in rows]

    def turn_cards(self, kind: str | None = None) -> list[dict]:
        """Each card's id, kind and news: ``kind``'s, or every card's."""
        with self._connect() as conn:
            if kind is None:
                return [dict(row) for row in conn.execute("SELECT id, kind, news FROM cards")]
            return [
                dict(row)
                for row in conn.execute("SELECT id, kind, news FROM cards WHERE kind=?", (kind,))
            ]

    def drop_cards(self, ids: Sequence[int]) -> int:
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with _lock, self._connect() as conn:
            dropped = conn.execute(f"DELETE FROM cards WHERE id IN ({marks})", tuple(ids)).rowcount
            conn.execute(f"DELETE FROM card_done WHERE card_id IN ({marks})", tuple(ids))
            conn.execute(f"DELETE FROM card_acts WHERE card_id IN ({marks})", tuple(ids))
            return dropped

    def prune_cards(self, keep: int, held_before: float = 0.0) -> int:
        """Drops the oldest cards past ``keep``, but not one still held for the
        brief or a moment unless it was made before ``held_before`` (no brief
        for weeks). A card put away with Not now is no longer held."""
        with _lock, self._connect() as conn:
            dropped = conn.execute(
                "DELETE FROM cards WHERE (NOT ((level='brief' AND briefed_at IS NULL AND dismissed_at IS NULL "
                "AND id NOT IN (SELECT card_id FROM card_done)) OR level='moment') OR created_at < ?) AND id NOT IN "
                "(SELECT id FROM cards ORDER BY max(coalesce(updated_at, 0), created_at) DESC, id DESC LIMIT ?)",
                (held_before, keep),
            ).rowcount
            conn.execute("DELETE FROM card_done WHERE card_id NOT IN (SELECT id FROM cards)")
            conn.execute("DELETE FROM card_acts WHERE card_id NOT IN (SELECT id FROM cards)")
            return dropped
