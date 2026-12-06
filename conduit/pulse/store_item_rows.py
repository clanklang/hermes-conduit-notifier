"""Pulse memory insertion, supersession and card completion."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import Any, cast

from .store_records import ITEM_COLUMNS, LATE_BY, NOTICED, PULSE

# How far a replacement follows earlier replacements to the item still current.
MAX_CHAIN = 20


def _keep(
    conn: sqlite3.Connection,
    profile: str,
    chat_id: str,
    items: Sequence[dict[str, Any]],
    closed: Sequence[dict[str, Any]],
    closer: Callable[[dict[str, Any]], str],
) -> list[int]:
    """What ``advance`` and ``keep_inbox`` write, inside their transaction:
    the new items, the ones they repeat or replace, and the ones they close
    (``closer`` says what closed each); the new items' ids. A new item is
    ``profile``'s; the ones it repeats, replaces or closes may be any
    profile's (remembered_items)."""
    live = "status='open' AND superseded_at IS NULL"
    now, ids = time.time(), []
    for item in items:
        item = {
            "every_year": "",
            "occasion": "",
            "from_inbox": "",
            "sender": "",
            "place_words": "",
            "place_on": "",
            **item,
        }
        if item.get("same_as"):
            # A repeat of an item replaced since it was shown repeats its successor;
            # one of an item closed since is already on record.
            target = _current(conn, item["same_as"])
            if (
                target is None
                or conn.execute(
                    # A date said again, or a later one, moves the item's date. A
                    # yearly one (a fact's) is kept as said this time, and takes the
                    # place of a due date, so the fact no longer expires; a fact
                    # already yearly takes no due date from a repeat. A place said
                    # again is where it waits now (pulse_followup.schedule).
                    f"UPDATE items SET mentioned_at=MAX(mentioned_at, ?), "
                    f"due=CASE WHEN ?!='' THEN '' "
                    f"WHEN every_year='' AND ? IS NOT NULL AND (due_at IS NULL OR ? > due_at) THEN ? "
                    f"ELSE due END, "
                    f"due_at=CASE WHEN ?!='' THEN NULL "
                    f"WHEN every_year='' AND ? IS NOT NULL AND (due_at IS NULL OR ? > due_at) THEN ? "
                    f"ELSE due_at END, "
                    f"every_year=CASE WHEN ?!='' THEN ? ELSE every_year END, "
                    f"occasion=CASE WHEN ?!='' THEN ? ELSE occasion END, "
                    f"place_on=CASE WHEN ?!='' THEN ? ELSE place_on END, "
                    f"place_words=CASE WHEN ?!='' THEN ? ELSE place_words END "
                    f"WHERE id=? AND {live}",
                    (
                        item["mentioned_at"],
                        item["every_year"],
                        item["due_at"],
                        item["due_at"],
                        item["due"],
                        item["every_year"],
                        item["due_at"],
                        item["due_at"],
                        item["due_at"],
                        item["every_year"],
                        item["every_year"],
                        item["every_year"],
                        item["occasion"],
                        item["place_words"],
                        item["place_on"],
                        item["place_words"],
                        item["place_words"],
                        target,
                    ),
                ).rowcount
            ):
                continue
        row = {
            **item,
            "profile": profile,
            "chat_id": chat_id,
            "recorded_at": now,
            "valid_from": item["mentioned_at"],
        }
        new_id = conn.execute(
            f"INSERT INTO items({', '.join(ITEM_COLUMNS)}) VALUES({','.join('?' * len(ITEM_COLUMNS))})",
            tuple(row[column] for column in ITEM_COLUMNS),
        ).lastrowid
        ids.append(new_id)
        if item.get("late"):  # learned after its time had passed: too late to remind
            conn.execute(
                "UPDATE items SET status='expired', closed_by=?, closed_at=? WHERE id=?",
                (LATE_BY, now, new_id),
            )
        # Already replaced (by an earlier chunk): replace its successor.
        target = _current(conn, item["replaces"]) if item.get("replaces") else None
        if target is not None and target != new_id:
            conn.execute(
                f"UPDATE items SET superseded_at=?, superseded_by=?, valid_to=? WHERE id=? AND {live}",
                (now, new_id, item["mentioned_at"], target),
            )
    for entry in closed:  # an item replaced since closes through its successor
        target = _current(conn, entry["id"], reminded=True)
        if target is None:
            continue
        said = closer(entry)
        prior = _prior(conn, target)
        if conn.execute(
            "UPDATE items SET status=?, closed_by=?, closed_at=? WHERE id=? "
            "AND status IN ('open', 'reminded') AND superseded_at IS NULL",
            (entry["status"], said, now, target),
        ).rowcount:
            # Undo puts the item back while this close still holds it,
            # from a card about an item it replaced too.
            _mark_cards_done(conn, target, prior={**prior, "closer": said, "item": target}, now=now)
    return ids


def _current(conn: sqlite3.Connection, item_id: int | str, *, reminded: bool = False) -> int | None:
    """The item still standing for ``item_id``: itself, or what replaced
    it; None once it's closed. With ``reminded``,
    a commitment whose reminder went out still stands: a chat can close it."""
    standing = ("open", "reminded") if reminded else ("open",)
    for _ in range(MAX_CHAIN):
        row = conn.execute(
            "SELECT status, superseded_by FROM items WHERE id=?", (item_id,)
        ).fetchone()
        if row is None or row["status"] not in standing:
            return None
        if row["superseded_by"] is None:
            return cast(int, item_id)
        item_id = row["superseded_by"]
    return None


def _prior(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    """What an item and its checks are now, for a done mark's Undo."""
    item = conn.execute(
        "SELECT status, closed_by, closed_at FROM items WHERE id=?", (item_id,)
    ).fetchone()
    check = conn.execute(
        "SELECT decision, next_check_at FROM followups WHERE item_id=?", (item_id,)
    ).fetchone()
    return {**(dict(item) if item else {}), **(dict(check) if check else {})}


def _mark_cards_done(
    conn: sqlite3.Connection, item_id: int, *, prior: dict[str, Any], now: float
) -> list[int]:
    """Pulse's done mark, as mark_done makes it, on the cards Done takes
    (follow-ups and report items) about ``item_id`` or an item it replaced
    that aren't marked yet, each keeping ``prior`` for Undo; their ids."""
    ids = [
        row["id"]
        for row in conn.execute(
            "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT items.id FROM items JOIN chain "
            "ON items.superseded_by=chain.id) SELECT id FROM cards WHERE item_id IN (SELECT id FROM chain) "
            "AND kind IN ('followup', ?) AND id NOT IN (SELECT card_id FROM card_done) ORDER BY id",
            (item_id, NOTICED),
        )
    ]
    for card_id in ids:
        conn.execute(
            "INSERT INTO card_done(card_id, done_at, done_by, prior_json) VALUES(?,?,?,?)",
            (card_id, now, PULSE, json.dumps(prior)),
        )
        conn.execute("UPDATE card_acts SET check_at=NULL WHERE card_id=?", (card_id,))
        conn.execute("UPDATE cards SET seen_at=COALESCE(seen_at, ?) WHERE id=?", (now, card_id))
    return ids
