"""SQLite connection, settings and leader lease for the Pulse store."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import pulse_prefs as prefs
from .store_records import (
    FINAL,
    NOTICED,
    UNKNOWN_DIGEST,
    _same_host,
    text_digest,
)
from .store_schema import _ADDED_COLUMNS, _SCHEMA, _columns
from .store_settings import (
    BUSY_TIMEOUT_S,
    DEFAULTS,
    LEADER,
)
from .store_signal_rows import (
    OLD_SCORES,
    SIGNALS_BACKFILLED,
    STEPPED_CAUSES,
    _lock,
    _signal_gaps,
    _sync_signals,
)

# What report cards said for Why? before a candidate's reason did (an item's card,
# never shown; a whole report's card), and the setting that says a store has
# cleared them.
_STOCK_NOTICED_WHY = (
    "From your Pulse report: something Hermes noticed in your chats, calendar or notes."
)


_STOCK_REPORT_WHY = "Your Pulse report: what Hermes saw in your chats since the last one."


STOCK_WHY_CLEARED = "stock_noticed_why_cleared"


class _Closing:
    """A connection that closes when its ``with`` block ends (sqlite3's own
    context manager only commits)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *exc: Any) -> None:
        self._conn.close()


class StoreFile:
    def __init__(self, path: Path, busy_timeout_s: float = BUSY_TIMEOUT_S) -> None:
        self.path = Path(path)
        self.busy_timeout_s = busy_timeout_s
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # A store from before a table had these.
            for table, column, kind in _ADDED_COLUMNS:
                if column in _columns(conn, table):
                    continue
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError:
                    # Another process opening the same store added it first.
                    if column not in _columns(conn, table):
                        raise
            conn.execute("CREATE INDEX IF NOT EXISTS cards_subject ON cards(subject)")
            # Attempts from before text_sha: a whole text gets its digest; one
            # trim_finished may have cut already (finished, of a kind it cuts, one
            # line) gets UNKNOWN_DIGEST, so no message is taken for it by its first line.
            for attempt_id, kind, state, text in conn.execute(
                "SELECT attempt_id, kind, state, text FROM attempts WHERE text_sha=''"
            ).fetchall():
                # trim_finished keeps only a first line, so a text with a line
                # break is still whole.
                cut = state in FINAL and kind != "probe" and "\n" not in (text or "")
                conn.execute(
                    "UPDATE attempts SET text_sha=? WHERE attempt_id=? AND text_sha=''",
                    (UNKNOWN_DIGEST if cut else text_digest(text or ""), attempt_id),
                )
            # A report card's why is now its candidate's reason, or nothing: the stock
            # lines from before (an item's, a whole report's) would show behind Why? as
            # if they were one. Cleared once,
            # with its marker in the same transaction, so a store from before candidate
            # lists, or one a process stopped with midway, is cleared too.
            if (
                conn.execute("SELECT 1 FROM settings WHERE key=?", (STOCK_WHY_CLEARED,)).fetchone()
                is None
            ):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if (
                        conn.execute(
                            "SELECT 1 FROM settings WHERE key=?", (STOCK_WHY_CLEARED,)
                        ).fetchone()
                        is None
                    ):
                        conn.execute(
                            "UPDATE cards SET why='' WHERE kind=? AND why=?",
                            (NOTICED, _STOCK_NOTICED_WHY),
                        )
                        conn.execute(
                            "UPDATE cards SET why='' WHERE kind='report' AND why=?",
                            (_STOCK_REPORT_WHY,),
                        )
                        conn.execute(
                            "INSERT INTO settings(key, value_json) VALUES(?, 'true')",
                            (STOCK_WHY_CLEARED,),
                        )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            # Signals as the cards say: each card's rating, Do it and Done, so what Pulse
            # learns starts from what the store already knows, and takes in (or back) what
            # a process from before signals, still running, wrote without them. The
            # two-thumb steps retire once.
            since = time.time() - prefs.KEEP_S
            first = (
                conn.execute("SELECT 1 FROM settings WHERE key=?", (SIGNALS_BACKFILLED,)).fetchone()
                is None
            )
            if first or any(_signal_gaps(conn, since).values()):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _sync_signals(conn, _signal_gaps(conn, since))
                    if (
                        conn.execute(
                            "SELECT 1 FROM settings WHERE key=?", (SIGNALS_BACKFILLED,)
                        ).fetchone()
                        is None
                    ):
                        conn.execute(
                            f"UPDATE lessons SET undone_at=? WHERE what='level' AND undone_at IS NULL "
                            f"AND cause IN ({', '.join('?' * len(STEPPED_CAUSES))})",
                            (time.time(), *STEPPED_CAUSES),
                        )
                        conn.execute("DELETE FROM settings WHERE key=?", (OLD_SCORES,))
                        conn.execute(
                            "INSERT INTO settings(key, value_json) VALUES(?, 'true')",
                            (SIGNALS_BACKFILLED,),
                        )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def _connect(self) -> _Closing:
        conn = sqlite3.connect(str(self.path), timeout=self.busy_timeout_s, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return _Closing(conn)

    def get(self, key: str) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return DEFAULTS.get(key)
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return DEFAULTS.get(key)

    def set(self, key: str, value: Any) -> None:
        with _lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                (key, json.dumps(value)),
            )

    def excluded_profiles(self) -> list[str]:
        """The other profiles `report_excluded` leaves out, by name (as
        pulse_report.profile_homes names them)."""
        kept = self.get("report_excluded")
        return (
            [name for name in kept if isinstance(name, str) and name]
            if isinstance(kept, list)
            else []
        )

    def swap(self, key: str, old: Any, new: Any) -> bool:
        """Sets ``key`` to ``new`` only if it still holds ``old`` (another
        process may have changed it since it was read)."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
            try:
                current = json.loads(row["value_json"]) if row else DEFAULTS.get(key)
            except ValueError:
                current = DEFAULTS.get(key)
            if current != old:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                (key, json.dumps(new)),
            )
            conn.execute("COMMIT")
        return True

    def take_probe_request(self) -> bool:
        """Whether a probe was asked for (``pulse probe``), clearing the ask."""
        return self.take_request("probe_requested")

    def take_request(self, key: str) -> bool:
        """Whether the flag ``key`` was set (a CLI ask), clearing it."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
            try:
                asked = bool(row and json.loads(row["value_json"]))
            except ValueError:
                asked = False
            if asked:
                conn.execute("UPDATE settings SET value_json='false' WHERE key=?", (key,))
            conn.execute("COMMIT")
        return asked

    def claim_leader(self, owner: str, ttl_s: float, now: float, build: str = "") -> bool:
        """Whether ``owner`` runs the loop until ``now + ttl_s``: the lease is
        its own, free, expired, or held on another build. Two processes
        hosting sessions for the same Hermes home never both send.

        A process stops running the loop once a newer build is installed over
        it (pulse.tick), so a lease stamped with another build than the
        claimer's is left by a process that no longer ticks: the dashboard a
        plugin update restarted takes over at once, rather than reading as
        an older copy until that lease runs out. Only on the same host: a
        process elsewhere has its own install, so its own build stamp."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value_json FROM settings WHERE key=?", (LEADER,)).fetchone()
            try:
                lease = json.loads(row["value_json"]) if row else None
            except ValueError:
                lease = None
            held = (
                isinstance(lease, dict)
                and lease.get("owner") != owner
                and isinstance(lease.get("until"), (int, float))
                and lease["until"] > now
                and not (
                    build
                    and isinstance(lease.get("build"), str)
                    and lease["build"]
                    and lease["build"] != build
                    and _same_host(lease.get("owner"), owner)
                )
            )
            if not held:
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (LEADER, json.dumps({"owner": owner, "until": now + ttl_s, "build": build})),
                )
            conn.execute("COMMIT")
        return not held
