"""Candidate journal queries and matching records about the same subject."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any, cast


def same_text(text: str) -> str:
    """A candidate's text spaced and cased alike, so the same thing found
    twice reads as one."""
    return " ".join(text.split()).casefold()


def same_thing(row: Any) -> list[tuple[str, Any]]:
    """What a candidate is about: its remembered item, and its text."""
    keys: list[tuple[str, Any]] = [("item", row["item_id"])] if row["item_id"] is not None else []
    text = same_text(row["text"] or "")
    return [*keys, ("text", text)] if text else keys


def things(rows: Sequence[Any]) -> Callable[[Any], tuple[str, Any] | None]:
    """The thing each of ``rows`` is about, as a key its rows share (None for
    a row with neither item nor text): rows sharing a remembered item or a
    text (``same_thing``) are one thing, and so is every row joined to them
    that way, so an item whose words changed between reports, and words a
    report found on their own, are still the one thing."""
    parent: dict[tuple[str, Any], tuple[str, Any]] = {}

    def root(key: tuple[str, Any]) -> tuple[str, Any]:
        while parent.setdefault(key, key) != key:
            parent[key] = key = parent[parent[key]]
        return key

    for row in rows:
        keys = same_thing(row)
        for key in keys[1:]:
            parent[root(key)] = root(keys[0])

    def thing(row: Any) -> tuple[str, Any] | None:
        keys = same_thing(row)
        return root(keys[0]) if keys else None

    return thing


def _came_up(
    came: Sequence[Any], thing: Callable[[Any], tuple[str, Any] | None]
) -> dict[Any, float]:
    """When each thing last came up, by what came up (``_came_up_rows``)."""
    came_up: dict[Any, float] = {}
    for row in came:
        key = thing(row)
        if key is not None:
            came_up[key] = max(came_up.get(key, row["created_at"]), row["created_at"])
    return came_up


def _came_up_rows(conn: sqlite3.Connection, since: float, on_the_way: str) -> list[Any]:
    """What came up from ``since`` on, as rows ``things`` reads: the
    candidates reports brought up as cards, and those report run
    ``on_the_way`` picked, whose cards are on their way (what a report that
    was dropped, or that Hermes refused, picked never came up), and the
    cards no candidate made (a report sent without its candidate list, a
    follow-up), by their item and words."""
    return [
        *conn.execute(
            "SELECT item_id, text, created_at FROM candidates WHERE created_at >= ? "
            "AND decision='surfaced' AND (card_id IS NOT NULL OR run_id=?)",
            (since, on_the_way),
        ),
        *conn.execute(
            "SELECT item_id, news AS text, created_at FROM cards WHERE created_at >= ? AND id NOT IN "
            "(SELECT card_id FROM candidates WHERE card_id IS NOT NULL)",
            (since,),
        ),
    ]


def _brought_rows(conn: sqlite3.Connection) -> list[Any]:
    """The candidates brought up (``bring_up``) as a card Pulse still keeps,
    newest first, as far back as the journal goes: a thing brought up from
    an older report's list is still that card when the latest leaves it out
    again."""
    return conn.execute(
        "SELECT item_id, text, card_id FROM candidates WHERE decision!='surfaced' "
        "AND card_id IN (SELECT id FROM cards) ORDER BY created_at DESC, id"
    ).fetchall()


def _thing_since(
    conn: sqlite3.Connection, found: Any, since: float, on_the_way: str
) -> tuple[bool, int | None]:
    """For the thing candidate ``found`` is about, read from ``since`` (or
    from ``found``, if older) as ``left_out`` reads it: whether it came up in
    ``found``'s own run or later, which ``left_out`` leaves out as ``later``,
    and the kept card another candidate about it was brought up as, however
    long ago."""
    since = min(since, found["created_at"])
    rows = conn.execute(
        "SELECT item_id, text FROM candidates WHERE created_at >= ? AND decision!='surfaced'",
        (since,),
    ).fetchall()
    came = _came_up_rows(conn, since, on_the_way)
    held = _brought_rows(conn)
    thing = things([*rows, *came, *held, found])
    key = thing(found)
    if key is None:
        return False, None
    if _came_up(came, thing).get(key, -math.inf) >= found["created_at"]:
        return True, None
    return False, next((int(row["card_id"]) for row in held if thing(row) == key), None)


def _insert_candidates(
    conn: sqlite3.Connection, run_id: str, rows: Sequence[dict[str, Any]], now: float
) -> list[int]:
    return [
        int(
            cast(
                int,
                conn.execute(
                    f"INSERT INTO candidates(run_id, created_at, {', '.join(row)}) "
                    f"VALUES(?, ?, {', '.join('?' * len(row))})",
                    (run_id, now, *row.values()),
                ).lastrowid,
            )
        )
        for row in rows
    ]


def _card_open(conn: sqlite3.Connection, card_id: int) -> bool:
    """Whether a card is still open, as open_cards_about counts it: there,
    not marked done, not put away for good, not rated not useful."""
    return (
        conn.execute(
            "SELECT 1 FROM cards WHERE id=? AND id NOT IN (SELECT card_id FROM card_done) "
            "AND (dismissed_at IS NULL OR rest_until IS NOT NULL) "
            "AND NOT (coalesce(rating, '')='down' AND coalesce(reason, '')!='wrong_time')",
            (card_id,),
        ).fetchone()
        is not None
    )
