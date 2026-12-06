"""Pulse card completion, user actions and timing."""

from __future__ import annotations

import json
from collections.abc import Sequence

from . import pulse_prefs as prefs
from .store_file import (
    StoreFile,
)
from .store_item_rows import _prior
from .store_records import (
    INCIDENT,
    PULSE,
    USER,
    WRONG_TIME,
)
from .store_signal_rows import (
    _lock,
    _put_signal,
)


class CardActionStore(StoreFile):
    def mark_done(
        self, card_id: int, item_id: int | None, *, closed_by: str, now: float, by: str = "user"
    ) -> bool:
        """Marks a card done in one transaction: keeps what its item and
        checks were (for Undo), closes an open, reminded or expired item as
        done by ``closed_by`` (not a fact about a yearly date), stops its
        checks and marks the card seen. A card with no item (a report item
        Pulse found on its own) is only marked. False when it was marked
        already."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM card_done WHERE card_id=?", (card_id,)).fetchone():
                conn.execute("ROLLBACK")
                return False
            prior = _prior(conn, item_id) if item_id is not None else {}
            conn.execute(
                "INSERT INTO card_done(card_id, done_at, done_by, prior_json) VALUES(?,?,?,?)",
                (card_id, now, by, json.dumps(prior)),
            )
            conn.execute("UPDATE card_acts SET check_at=NULL WHERE card_id=?", (card_id,))
            if item_id is not None:
                # A fact about a yearly date stays: Done on a card drawn from it
                # is about this year's, and the date comes round again.
                conn.execute(
                    "UPDATE items SET status='done', closed_by=?, closed_at=? WHERE id=? "
                    "AND status IN ('open', 'reminded', 'expired') AND superseded_at IS NULL "
                    "AND NOT (kind='fact' AND every_year!='')",
                    (closed_by, now, item_id),
                )
                conn.execute(
                    "UPDATE followups SET next_check_at=NULL, decision='closed', updated_at=? "
                    "WHERE item_id=? AND next_check_at IS NOT NULL",
                    (now, item_id),
                )
            conn.execute("UPDATE cards SET seen_at=COALESCE(seen_at, ?) WHERE id=?", (now, card_id))
            if by == USER:
                _put_signal(conn, card_id, prefs.DONE, at=now, useful=1.0, weight=prefs.DONE_WEIGHT)
            conn.execute("COMMIT")
        return True

    def unmark_done(
        self, card_id: int, item_id: int | None, *, closed_by: Sequence[str], now: float
    ) -> bool:
        """Undo, in one transaction: takes the mark off and puts the item
        back as it was while one of ``closed_by``, or the chat's close the
        mark came with (its ``closer``, on the ``item`` it closed), still
        holds it closed, and its checks back where the mark stopped them.
        What the mark taught goes with it: the user's Done signal, and a Do
        it Pulse saw done goes back to something sent (all the check saw
        before it). A mark Pulse made, taken off, keeps the card as the user
        left it: put_back_at. False with no mark."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT done_by, prior_json FROM card_done WHERE card_id=?", (card_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            conn.execute("DELETE FROM card_done WHERE card_id=?", (card_id,))
            if row["done_by"] in (PULSE, INCIDENT):
                conn.execute("UPDATE cards SET put_back_at=? WHERE id=?", (now, card_id))
            conn.execute("DELETE FROM signals WHERE card_id=? AND what=?", (card_id, prefs.DONE))
            conn.execute(
                "UPDATE signals SET weight=MIN(weight, ?) WHERE card_id=? AND what=?",
                (prefs.ACT_SENT, card_id, prefs.ACT),
            )
            try:
                prior = json.loads(row["prior_json"])
            except ValueError:
                prior = {}
            prior = prior if isinstance(prior, dict) else {}
            closers = [
                *closed_by,
                *([prior["closer"]] if isinstance(prior.get("closer"), str) else []),
            ]
            if isinstance(prior.get("item"), int) and not isinstance(prior["item"], bool):
                item_id = prior[
                    "item"
                ]  # the item a chat's close closed: the card's, or what replaced it
            if isinstance(prior.get("status"), str):
                conn.execute(
                    "UPDATE items SET status=?, closed_by=?, closed_at=? WHERE id=? "
                    f"AND closed_by IN ({','.join('?' * len(closers))})",
                    (
                        prior["status"],
                        str(prior.get("closed_by") or ""),
                        prior.get("closed_at"),
                        item_id,
                        *closers,
                    ),
                )
            if isinstance(prior.get("decision"), str) and prior["decision"] != "closed":
                due = prior.get("next_check_at")
                conn.execute(
                    "UPDATE followups SET decision=?, next_check_at=?, updated_at=? "
                    "WHERE item_id=? AND decision='closed'",
                    (
                        prior["decision"],
                        max(float(due), now) if isinstance(due, (int, float)) else None,
                        now,
                        item_id,
                    ),
                )
            conn.execute("COMMIT")
        return True

    def done_marks(self, ids: list[int]) -> dict[int, dict]:
        """Each of these cards' done mark ({done_at, done_by}), for the ones
        marked."""
        if not ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT card_id, done_at, done_by FROM card_done "
                f"WHERE card_id IN ({','.join('?' * len(ids))})",
                tuple(ids),
            ).fetchall()
        return {
            int(row["card_id"]): {"done_at": float(row["done_at"]), "done_by": row["done_by"]}
            for row in rows
        }

    def acted_at(self, ids: list[int]) -> dict[int, float]:
        """When Do it was last tapped on each of these cards, for the ones
        whose Do it is still being followed (notifier issue 1234: the card
        stays up, in progress). One whose checks ended (done, not done,
        given up, or its item closed) isn't in progress any more: a done
        mark or a come-back says what happened, and otherwise the card shows
        as before. Nor is one put away, or one back from a rest since the
        tap: it came back as new."""
        if not ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT a.card_id, a.acted_at FROM card_acts a JOIN cards c ON c.id = a.card_id "
                "WHERE a.check_at IS NOT NULL AND c.dismissed_at IS NULL AND a.acted_at >= c.created_at "
                f"AND a.card_id IN ({','.join('?' * len(ids))})",
                tuple(ids),
            ).fetchall()
        return {int(row["card_id"]): float(row["acted_at"]) for row in rows}

    def act_on_card(
        self,
        card_id: int,
        *,
        now: float,
        check_at: float,
        chat: tuple[str, str] | None = None,
        new_chat: bool = False,
    ) -> None:
        """Do it on a card: a check of its chat at ``check_at`` (a second Do it
        starts over), and its signal, opened (one that got further keeps
        how far it got). ``chat``: (profile, chat id) of the chat Do it used
        in place of the card's own, when the app named one; ``new_chat``: Do
        it opened a new chat in place of the card's own chat, found by its
        subject. A second Do it without them goes back to the card's chat,
        or the search by subject."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                profile, chat_id = chat if chat else (None, "")
                conn.execute(
                    "INSERT INTO card_acts(card_id, acted_at, check_at, chat_profile, chat_id, new_chat) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(card_id) DO UPDATE SET acted_at=excluded.acted_at, "
                    "check_at=excluded.check_at, checks=0, outcome='', why='', "
                    "chat_profile=excluded.chat_profile, chat_id=excluded.chat_id, "
                    "new_chat=excluded.new_chat",
                    (card_id, now, check_at, profile, chat_id, int(bool(new_chat and not chat))),
                )
                _put_signal(conn, card_id, prefs.ACT, at=now, useful=1.0, weight=prefs.ACT_OPENED)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def due_acts(self, now: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM card_acts WHERE check_at IS NOT NULL AND check_at <= ? "
                "ORDER BY check_at",
                (now,),
            ).fetchall()
        return [dict(row) for row in rows]

    def act(self, card_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM card_acts WHERE card_id=?", (card_id,)).fetchone()
        return dict(row) if row else None

    def decide_act(
        self,
        card_id: int,
        *,
        acted_at: float,
        check_at: float | None,
        checks: int,
        outcome: str,
        why: str,
        stage: float | None = None,
    ) -> bool:
        """Only while the act is the one read (a new Do it meanwhile starts
        over); whether it was. ``stage``: how far Do it got
        (pulse_prefs.ACT_SENT, ACT_DONE), raised on its signal, never
        lowered."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "UPDATE card_acts SET check_at=?, checks=?, outcome=?, why=? "
                    "WHERE card_id=? AND acted_at=?",
                    (check_at, checks, outcome, why, card_id, acted_at),
                ).rowcount
                if changed and stage is not None:
                    _put_signal(conn, card_id, prefs.ACT, at=acted_at, useful=1.0, weight=stage)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return changed > 0

    def bring_back(
        self, card_id: int, *, level: str, back: str, acted_at: float, why: str, now: float
    ) -> bool:
        """A card whose Do it stalled, back as new at the top of the list
        (pulse_followup.come_back): at ``level``, "brief" holding it for the
        morning brief, its Why? now ``why``; whether it came back. Once: never
        a card back before, nor one marked done, swiped away or rated down
        since ("wrong time" aside: that's about timing, not usefulness)."""
        held = level == "brief"
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET back=?, back_acted_at=?, why=?, level=?, seen_at=NULL, created_at=?, "
                    "briefed_at=CASE WHEN ? THEN NULL ELSE briefed_at END, brief=CASE WHEN ? THEN '' ELSE brief END "
                    "WHERE id=? AND back='' AND dismissed_at IS NULL AND NOT (rating='down' AND reason!=?) "
                    "AND id NOT IN (SELECT card_id FROM card_done)",
                    (back, acted_at, why, level, now, held, held, card_id, WRONG_TIME),
                ).rowcount
                > 0
            )

    def brief_cards(self, ids: list[int], now: float, brief: str = "") -> None:
        """Stamps held cards as gone out in the brief ``brief``; one put away
        or marked done while the brief was out stays held, so putting it back
        brings it to the next brief."""
        if not ids:
            return
        with _lock, self._connect() as conn:
            conn.execute(
                f"UPDATE cards SET briefed_at=?, brief=? WHERE briefed_at IS NULL AND dismissed_at IS NULL "
                f"AND id NOT IN (SELECT card_id FROM card_done) "
                f"AND id IN ({','.join('?' * len(ids))})",
                (now, brief, *ids),
            )

    def dismiss_card(
        self, card_id: int, dismissed: bool, now: float, rest_until: float | None = None
    ) -> bool:
        """Swipes a card away (and marks it seen), until ``rest_until`` when
        one is given, or puts it back; whether it changed."""
        with _lock, self._connect() as conn:
            if dismissed:
                return (
                    conn.execute(
                        "UPDATE cards SET dismissed_at=?, rest_until=?, seen_at=COALESCE(seen_at, ?) "
                        "WHERE id=? AND dismissed_at IS NULL",
                        (now, rest_until, now, card_id),
                    ).rowcount
                    > 0
                )
            return (
                conn.execute(
                    "UPDATE cards SET dismissed_at=NULL, rest_until=NULL "
                    "WHERE id=? AND dismissed_at IS NOT NULL",
                    (card_id,),
                ).rowcount
                > 0
            )

    def rested_cards(self, now: float) -> list[dict]:
        """Cards swiped away until a time that has come, the earliest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cards WHERE dismissed_at IS NOT NULL AND rest_until IS NOT NULL "
                "AND rest_until <= ? ORDER BY rest_until, id",
                (now,),
            ).fetchall()
        return [dict(row) for row in rows]

    def return_card(self, card_id: int, now: float, rest_until: float | None) -> bool:
        """A card swiped away comes back as new, at the top of the list;
        whether it did. Only while ``rest_until`` is still its time: one put
        back and swiped away again meanwhile keeps its new rest. Never one
        marked done meanwhile: end_rest brings that one back as it is."""
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET dismissed_at=NULL, rest_until=NULL, seen_at=NULL, created_at=? "
                    "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ? "
                    "AND id NOT IN (SELECT card_id FROM card_done)",
                    (now, card_id, rest_until),
                ).rowcount
                > 0
            )

    def end_rest(self, card_id: int, rest_until: float | None) -> bool:
        """A card swiped away until a time is back on the list as it was
        (for one marked done meanwhile); whether it changed. Only while
        ``rest_until`` is still its time, as return_card."""
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET dismissed_at=NULL, rest_until=NULL "
                    "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ?",
                    (card_id, rest_until),
                ).rowcount
                > 0
            )

    def stay_away(self, card_id: int, rest_until: float | None) -> bool:
        """A card swiped away until a time stays away for good instead (a
        whole report found out of date, which Done and Undo don't take:
        Put back still brings it back); whether it changed. Only while
        ``rest_until`` is still its time, as return_card."""
        with _lock, self._connect() as conn:
            return (
                conn.execute(
                    "UPDATE cards SET rest_until=NULL "
                    "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ?",
                    (card_id, rest_until),
                ).rowcount
                > 0
            )

    def resting_items(self, now: float, rest_s: float) -> dict[int, float]:
        """Remembered items a card of was swiped away and still rests: while
        the card is away until a time (it comes back as new at that time,
        or, its chat read first, a little after: return_card, end_rest), or
        for ``rest_s`` after a Not now with no time; and when it was swiped
        away (the latest)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT item_id, MAX(dismissed_at) AS at FROM cards WHERE item_id IS NOT NULL "
                "AND dismissed_at IS NOT NULL AND ((rest_until IS NULL AND dismissed_at >= ?) "
                "OR rest_until IS NOT NULL) GROUP BY item_id",
                (now - rest_s,),
            ).fetchall()
        return {int(row["item_id"]): float(row["at"]) for row in rows}
