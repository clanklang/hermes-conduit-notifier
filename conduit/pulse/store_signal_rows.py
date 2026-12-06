"""Pulse card signals and reconciliation of signals from older processes."""

from __future__ import annotations

import sqlite3
import threading
from typing import Any

from . import pulse_prefs as prefs
from .store_records import NOTICED, USER, WRONG_TIME

# The setting that says a store's signals were first filled in from the
# ratings, Do its and Dones it had before signals were kept (_sync_signals),
# and its two-thumb steps retired: before learning, two net thumbs moved a
# kind a step along the loudness ladder as a lesson with one of
# STEPPED_CAUSES; those thumbs are signals now, so the steps are undone
# once, and the old running score (OLD_SCORES) goes.
SIGNALS_BACKFILLED = "signals_backfilled"


STEPPED_CAUSES = ("2 thumbs up", "2 thumbs down")


OLD_SCORES = "rating_scores"


_lock = threading.Lock()


# What each store's signals added up to when last fitted (``learned``): its
# path's (the signals' totals, when, the fit). Fitted again once the signals
# change, or after LEARNED_FOR_S, over which fading changes next to nothing.
_learned: dict[str, tuple[tuple, float, prefs.Learned]] = {}


LEARNED_FOR_S = 600.0


def _signal_attrs(conn: sqlite3.Connection, card_id: int) -> dict[str, Any] | None:
    """What a card's signals carry: its kind, place and band as it came up
    (from its candidate when the journal still has it, else as the card's
    earlier signals had them, else as the card kept them), and when it was
    pushed, if it was. None for a card that takes none (a report or brief as
    a whole)."""
    card = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
    if card is None or card["kind"] not in ("followup", NOTICED):
        return None
    pushed = float(card["created_at"]) if card["level"] == "push" else None
    found = conn.execute(
        "SELECT * FROM candidates WHERE card_id=? ORDER BY id DESC LIMIT 1", (card_id,)
    ).fetchone()
    if found is not None:
        return {
            "kind": found["kind"],
            "pushed": pushed,
            "place": found["place"]
            or prefs.place(found["profile"], found["chat_id"], found["area"], found["source"]),
            "band": found["band"] or prefs.band(found["due_at"], float(found["created_at"])),
        }
    # The journal keeps thirty days: a Done weeks after a thumb counts for what the thumb did.
    kept = conn.execute(
        "SELECT kind, place, band FROM signals WHERE card_id=? LIMIT 1", (card_id,)
    ).fetchone()
    if kept is not None:
        return {
            "kind": kept["kind"],
            "place": kept["place"],
            "band": kept["band"],
            "pushed": pushed,
        }
    if card["band"]:
        # Kept on the card as it came up (0.84.0), for a first signal after the journal let its candidate go.
        return {
            "kind": "followup" if card["kind"] == "followup" else card["topic"] or "other",
            "place": card["place"],
            "band": card["band"],
            "pushed": pushed,
        }
    item = (
        conn.execute("SELECT due_at FROM items WHERE id=?", (card["item_id"],)).fetchone()
        if card["item_id"] is not None
        else None
    )
    band = prefs.band(item["due_at"], float(card["created_at"])) if item is not None else ""
    if card["kind"] == "followup":
        return {
            "kind": "followup",
            "place": prefs.place(card["profile"], card["chat_id"]),
            "band": band,
            "pushed": pushed,
        }
    # A report item whose candidate the journal no longer has, or never had: its chat when it's about
    # something remembered or was found in one (it points there, with no message of Pulse's turn).
    in_chat = card["item_id"] is not None or (bool(card["chat_id"]) and card["message_id"] is None)
    return {
        "kind": card["topic"] or "other",
        "band": band,
        "pushed": pushed,
        "place": prefs.place(card["profile"], card["chat_id"]) if in_chat else "",
    }


def _put_signal(
    conn: sqlite3.Connection, card_id: int, what: str, *, at: float, useful: float, weight: float
) -> None:
    """Keeps a card's signal of one kind: a thumb or Done replaces the one
    before; Do it keeps the furthest it got and when it was first done.
    Nothing for a card that takes none."""
    attrs = _signal_attrs(conn, card_id)
    if attrs is None:
        return
    keep = (
        "at=MIN(at, excluded.at), weight=MAX(weight, excluded.weight)"
        if what == prefs.ACT
        else "at=excluded.at, useful=excluded.useful, weight=excluded.weight"
    )
    conn.execute(
        "INSERT INTO signals(card_id, what, at, useful, weight, kind, place, band, pushed) "
        f"VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(card_id, what) DO UPDATE SET {keep}",
        (
            card_id,
            what,
            at,
            useful,
            weight,
            attrs["kind"],
            attrs["place"],
            attrs["band"],
            attrs["pushed"],
        ),
    )


def _signal_gaps(conn: sqlite3.Connection, since: float) -> dict[str, list[sqlite3.Row]]:
    """Where the signals of the cards the store still has differ from what
    the cards say, from ``since`` on: a store from before signals were kept,
    or a process from before still running, writes ratings, Do its, Dones
    and Undos without them. "thumb": cards rated without their thumb (or
    with the other one), but for "wrong time", which keeps none; "act": Do
    its without theirs; "done": the user's Dones without theirs; "undone":
    Done signals whose Done was undone; "unmarked": Do its kept as done,
    though the mark Pulse made of it was undone. Only cards that take
    signals (follow-ups and report items)."""
    kinds = ("followup", NOTICED)
    return {
        "thumb": conn.execute(
            "SELECT c.id, c.rating, COALESCE(c.rated_at, c.created_at) AS at FROM cards c "
            "LEFT JOIN signals s ON s.card_id=c.id AND s.what=? WHERE c.kind IN (?, ?) "
            "AND c.rating IN ('up', 'down') AND c.reason != ? AND COALESCE(c.rated_at, c.created_at) >= ? "
            "AND (s.card_id IS NULL OR s.useful != (CASE c.rating WHEN 'up' THEN 1.0 ELSE 0.0 END))",
            (prefs.THUMB, *kinds, WRONG_TIME, since),
        ).fetchall(),
        "act": conn.execute(
            "SELECT a.* FROM card_acts a JOIN cards c ON c.id=a.card_id "
            "LEFT JOIN signals s ON s.card_id=a.card_id AND s.what=? "
            "WHERE c.kind IN (?, ?) AND a.acted_at >= ? AND s.card_id IS NULL",
            (prefs.ACT, *kinds, since),
        ).fetchall(),
        "done": conn.execute(
            "SELECT d.card_id, d.done_at FROM card_done d JOIN cards c ON c.id=d.card_id "
            "LEFT JOIN signals s ON s.card_id=d.card_id AND s.what=? "
            "WHERE d.done_by=? AND c.kind IN (?, ?) AND d.done_at >= ? AND s.card_id IS NULL",
            (prefs.DONE, USER, *kinds, since),
        ).fetchall(),
        "undone": conn.execute(
            "SELECT s.card_id FROM signals s JOIN cards c ON c.id=s.card_id WHERE s.what=? "
            "AND NOT EXISTS (SELECT 1 FROM card_done d WHERE d.card_id=s.card_id AND d.done_by=?)",
            (prefs.DONE, USER),
        ).fetchall(),
        "unmarked": conn.execute(
            "SELECT s.card_id FROM signals s JOIN card_acts a ON a.card_id=s.card_id "
            "WHERE s.what=? AND s.weight > ? AND a.outcome='done' "
            "AND NOT EXISTS (SELECT 1 FROM card_done d WHERE d.card_id=s.card_id)",
            (prefs.ACT, prefs.ACT_SENT),
        ).fetchall(),
    }


def _sync_signals(conn: sqlite3.Connection, gaps: dict[str, list[sqlite3.Row]]) -> None:
    """Closes ``_signal_gaps``: a rating, Do it or Done without its signal
    gets it, as it would have then; an undone Done's signal goes, and a Do
    it Pulse saw done whose mark was undone goes back to something sent, as
    Undo does now (``unmark_done``). A Do it counts by how far its check got:
    done while Pulse's mark of it stands, something sent once a check ran or
    the chat kept going, else opened."""
    for card in gaps["thumb"]:
        _put_signal(
            conn,
            card["id"],
            prefs.THUMB,
            at=float(card["at"]),
            useful=1.0 if card["rating"] == "up" else 0.0,
            weight=1.0,
        )
    marked = {
        row["card_id"]
        for row in conn.execute("SELECT card_id FROM card_done WHERE done_by != ?", (USER,))
    }
    for act in gaps["act"]:
        stage = (
            prefs.ACT_DONE
            if act["outcome"] == "done" and act["card_id"] in marked
            else prefs.ACT_SENT
            if act["checks"] or act["why"] == "the chat kept going"
            else prefs.ACT_OPENED
        )
        _put_signal(
            conn, act["card_id"], prefs.ACT, at=float(act["acted_at"]), useful=1.0, weight=stage
        )
    for done in gaps["done"]:
        _put_signal(
            conn,
            done["card_id"],
            prefs.DONE,
            at=float(done["done_at"]),
            useful=1.0,
            weight=prefs.DONE_WEIGHT,
        )
    for row in gaps["undone"]:
        conn.execute("DELETE FROM signals WHERE card_id=? AND what=?", (row["card_id"], prefs.DONE))
    for row in gaps["unmarked"]:
        conn.execute(
            "UPDATE signals SET weight=? WHERE card_id=? AND what=?",
            (prefs.ACT_SENT, row["card_id"], prefs.ACT),
        )
