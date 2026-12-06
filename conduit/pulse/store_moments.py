"""Moment and spot event persistence."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .store_file import (
    StoreFile,
)
from .store_signal_rows import (
    _lock,
)


class MomentStore(StoreFile):
    def add_moments(self, moments: Sequence[dict[str, Any]], now: float) -> list[str]:
        """Keeps the arrivals and departures the location store passed on,
        each once (a batch sent again adds nothing); the new ones' ids."""
        added = []
        with _lock, self._connect() as conn:
            for moment in moments:
                if conn.execute(
                    "INSERT OR IGNORE INTO moments(id, place_id, place, kind, event, at, received_at, "
                    "keep, reach) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        moment["id"],
                        moment["place_id"],
                        moment["place"],
                        moment["kind"],
                        moment["on"],
                        moment["at"],
                        now,
                        1 if moment["keep"] else 0,
                        moment.get("reach") or "",
                    ),
                ).rowcount:
                    added.append(moment["id"])
        return added

    def new_moments(self) -> list[dict]:
        """The moments not handled yet, oldest first."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM moments WHERE handled_at IS NULL ORDER BY at, id"
                ).fetchall()
            ]

    def moment_handled(self, moment_id: str, outcome: dict[str, Any], now: float) -> bool:
        """Records what a moment did; False when it was handled already. One
        from a phone that keeps no history keeps only its id and when, so
        the same batch sent again adds nothing."""
        with _lock, self._connect() as conn:
            return bool(
                conn.execute(
                    "UPDATE moments SET handled_at=?, outcome=CASE WHEN keep THEN ? ELSE '' END, "
                    "place_id=CASE WHEN keep THEN place_id ELSE '' END, place=CASE WHEN keep THEN place ELSE '' END, "
                    "kind=CASE WHEN keep THEN kind ELSE '' END WHERE id=? AND handled_at IS NULL",
                    (now, json.dumps(outcome, sort_keys=True), moment_id),
                ).rowcount
            )

    def moments(self, since: float = 0.0, limit: int = 50) -> list[dict]:
        """The moments kept that came at ``since`` or later, newest first
        (`pulse where`)."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM moments WHERE place!='' AND received_at>=? ORDER BY at DESC, id DESC LIMIT ?",
                    (since, limit),
                ).fetchall()
            ]

    def prune_moments(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM moments WHERE received_at < ?", (before,)).rowcount

    def clear_moments(self, device: str | None = None) -> int:
        """Deletes every moment and shop walked into (Pulse or Where you are
        turned off, or the location shared here wiped), or one device's
        (that device wiped)."""
        with _lock, self._connect() as conn:
            if device is None:
                conn.execute("DELETE FROM spot_entries")
                return conn.execute("DELETE FROM moments").rowcount
            conn.execute("DELETE FROM spot_entries WHERE device=?", (device,))
            prefix = f"{device}/"
            return conn.execute(
                "DELETE FROM moments WHERE substr(id, 1, ?) = ?", (len(prefix), prefix)
            ).rowcount

    def add_spot_entry(self, entry: dict[str, Any]) -> bool:
        """Keeps a shop the phone said the user walked into, once (a batch
        sent again adds nothing); whether it was new."""
        with _lock, self._connect() as conn:
            return bool(
                conn.execute(
                    "INSERT OR IGNORE INTO spot_entries(id, device, watch, query, name, at, received_at, distance_m, "
                    "accuracy_m, speed_mps, radius_m, depth_m, late_s, intent, confirmed, moment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuple(
                        entry.get(key)
                        for key in (
                            "id",
                            "device",
                            "watch",
                            "query",
                            "name",
                            "at",
                            "received_at",
                            "distance_m",
                            "accuracy_m",
                            "speed_mps",
                            "radius_m",
                            "depth_m",
                            "late_s",
                            "intent",
                            "confirmed",
                            "moment",
                        )
                    ),
                ).rowcount
            )

    def spot_entries(self, limit: int = 50) -> list[dict]:
        """The shops walked into, newest first (`pulse spots`)."""
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM spot_entries ORDER BY at DESC, id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]

    def clear_spot_entries(self) -> int:
        """Forgets every shop come near (walking past turned off)."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM spot_entries").rowcount

    def prune_spot_entries(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute(
                "DELETE FROM spot_entries WHERE received_at < ?", (before,)
            ).rowcount
