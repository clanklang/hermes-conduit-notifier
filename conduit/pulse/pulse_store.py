"""Pulse's own state: its settings, every delivery attempt, the outcome ledger and memory.

Pulse (designs/proactivity.md) sends messages as turns in one home chat. This
store keeps what Pulse decided and tried; what Hermes actually did is read
back from Hermes's own state.db (``pulse_hermes``) and written here only as
the attempt's derived state. SQLite in the profile's Hermes home, so the
gateway process (hooks, the probe thread) and the CLI share it.

Never raises into a hook: callers wrap it. Off unless ``enabled`` is set.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from . import pulse_prefs as prefs
from .store_candidate_rows import _brought_rows as _brought_rows
from .store_candidate_rows import _came_up as _came_up
from .store_candidate_rows import _came_up_rows as _came_up_rows
from .store_candidate_rows import _card_open as _card_open
from .store_candidate_rows import _insert_candidates as _insert_candidates
from .store_candidate_rows import _thing_since as _thing_since
from .store_candidate_rows import same_text as same_text
from .store_candidate_rows import same_thing as same_thing
from .store_candidate_rows import things as things
from .store_item_rows import MAX_CHAIN as MAX_CHAIN
from .store_item_rows import _current as _current
from .store_item_rows import _keep as _keep
from .store_item_rows import _mark_cards_done as _mark_cards_done
from .store_item_rows import _prior as _prior
from .store_records import _PROPOSAL_MOVES as _PROPOSAL_MOVES
from .store_records import CANDIDATE_COLUMNS as CANDIDATE_COLUMNS
from .store_records import CARD_COLUMNS as CARD_COLUMNS
from .store_records import DELIVERED as DELIVERED
from .store_records import FAILED as FAILED
from .store_records import FINAL as FINAL
from .store_records import IN_FLIGHT as IN_FLIGHT
from .store_records import INCIDENT as INCIDENT
from .store_records import ITEM_COLUMNS as ITEM_COLUMNS
from .store_records import LATE_BY as LATE_BY
from .store_records import LESSON_COLUMNS as LESSON_COLUMNS
from .store_records import MARKS as MARKS
from .store_records import MOMENT as MOMENT
from .store_records import NOT_ADMITTED as NOT_ADMITTED
from .store_records import NOTICED as NOTICED
from .store_records import PULSE as PULSE
from .store_records import QUEUED as QUEUED
from .store_records import REFUSED as REFUSED
from .store_records import RESET as RESET
from .store_records import RUNNING as RUNNING
from .store_records import SUBMITTED as SUBMITTED
from .store_records import UNKNOWN_DIGEST as UNKNOWN_DIGEST
from .store_records import USER as USER
from .store_records import WRONG_TIME as WRONG_TIME
from .store_records import _check_columns as _check_columns
from .store_records import _check_marks as _check_marks
from .store_records import _listed as _listed
from .store_records import _proposal as _proposal
from .store_records import _same_host as _same_host
from .store_records import card_moment as card_moment
from .store_records import close_time as close_time
from .store_records import looked_labels as looked_labels
from .store_records import text_digest as text_digest
from .store_schema import _ADDED_COLUMNS as _ADDED_COLUMNS
from .store_schema import _SCHEMA as _SCHEMA
from .store_schema import _columns as _columns
from .store_settings import BUSY_TIMEOUT_S as BUSY_TIMEOUT_S
from .store_settings import DB_NAME as DB_NAME
from .store_settings import DEFAULTS as DEFAULTS
from .store_settings import INBOX_FORGET_S as INBOX_FORGET_S
from .store_settings import INBOX_MARK as INBOX_MARK
from .store_settings import INBOX_SETTING as INBOX_SETTING
from .store_settings import LEADER as LEADER
from .store_settings import LOOK_SETTING as LOOK_SETTING
from .store_settings import MOMENTS_KEEP_S as MOMENTS_KEEP_S
from .store_settings import SPLIT_ITEMS as SPLIT_ITEMS
from .store_settings import SPLIT_REPORTS as SPLIT_REPORTS
from .store_settings import WHERE_SETTING as WHERE_SETTING
from .store_signal_rows import LEARNED_FOR_S as LEARNED_FOR_S
from .store_signal_rows import OLD_SCORES as OLD_SCORES
from .store_signal_rows import SIGNALS_BACKFILLED as SIGNALS_BACKFILLED
from .store_signal_rows import STEPPED_CAUSES as STEPPED_CAUSES
from .store_signal_rows import _learned as _learned
from .store_signal_rows import _lock as _lock
from .store_signal_rows import _put_signal as _put_signal
from .store_signal_rows import _signal_attrs as _signal_attrs
from .store_signal_rows import _signal_gaps as _signal_gaps
from .store_signal_rows import _sync_signals as _sync_signals

# What report cards said for Why? before a candidate's reason did (an item's card,
# never shown; a whole report's card), and the setting that says a store has
# cleared them.
_STOCK_NOTICED_WHY = "From your Pulse report: something Hermes noticed in your chats, calendar or notes."
_STOCK_REPORT_WHY = "Your Pulse report: what Hermes saw in your chats since the last one."
STOCK_WHY_CLEARED = "stock_noticed_why_cleared"


class PulseStore:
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
                    "SELECT attempt_id, kind, state, text FROM attempts WHERE text_sha=''").fetchall():
                # trim_finished keeps only a first line, so a text with a line
                # break is still whole.
                cut = state in FINAL and kind != "probe" and "\n" not in (text or "")
                conn.execute("UPDATE attempts SET text_sha=? WHERE attempt_id=? AND text_sha=''",
                             (UNKNOWN_DIGEST if cut else text_digest(text or ""), attempt_id))
            # A report card's why is now its candidate's reason, or nothing: the stock
            # lines from before (an item's, a whole report's) would show behind Why? as
            # if they were one. Cleared once,
            # with its marker in the same transaction, so a store from before candidate
            # lists, or one a process stopped with midway, is cleared too.
            if conn.execute("SELECT 1 FROM settings WHERE key=?", (STOCK_WHY_CLEARED,)).fetchone() is None:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if conn.execute("SELECT 1 FROM settings WHERE key=?", (STOCK_WHY_CLEARED,)).fetchone() is None:
                        conn.execute("UPDATE cards SET why='' WHERE kind=? AND why=?", (NOTICED, _STOCK_NOTICED_WHY))
                        conn.execute("UPDATE cards SET why='' WHERE kind='report' AND why=?", (_STOCK_REPORT_WHY,))
                        conn.execute("INSERT INTO settings(key, value_json) VALUES(?, 'true')", (STOCK_WHY_CLEARED,))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            # Signals as the cards say: each card's rating, Do it and Done, so what Pulse
            # learns starts from what the store already knows, and takes in (or back) what
            # a process from before signals, still running, wrote without them. The
            # two-thumb steps retire once.
            since = time.time() - prefs.KEEP_S
            first = conn.execute("SELECT 1 FROM settings WHERE key=?", (SIGNALS_BACKFILLED,)).fetchone() is None
            if first or any(_signal_gaps(conn, since).values()):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _sync_signals(conn, _signal_gaps(conn, since))
                    if conn.execute("SELECT 1 FROM settings WHERE key=?", (SIGNALS_BACKFILLED,)).fetchone() is None:
                        conn.execute(f"UPDATE lessons SET undone_at=? WHERE what='level' AND undone_at IS NULL "
                                     f"AND cause IN ({', '.join('?' * len(STEPPED_CAUSES))})",
                                     (time.time(), *STEPPED_CAUSES))
                        conn.execute("DELETE FROM settings WHERE key=?", (OLD_SCORES,))
                        conn.execute("INSERT INTO settings(key, value_json) VALUES(?, 'true')", (SIGNALS_BACKFILLED,))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=self.busy_timeout_s, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return _Closing(conn)

    # Settings ---------------------------------------------------------------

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
        return [name for name in kept if isinstance(name, str) and name] if isinstance(kept, list) else []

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
            conn.execute("INSERT INTO settings(key, value_json) VALUES(?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (key, json.dumps(new)))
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
            held = (isinstance(lease, dict) and lease.get("owner") != owner
                    and isinstance(lease.get("until"), (int, float)) and lease["until"] > now
                    and not (build and isinstance(lease.get("build"), str) and lease["build"]
                             and lease["build"] != build and _same_host(lease.get("owner"), owner)))
            if not held:
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (LEADER, json.dumps({"owner": owner, "until": now + ttl_s, "build": build})),
                )
            conn.execute("COMMIT")
        return not held

    # Attempts ---------------------------------------------------------------

    def add_attempt(self, *, attempt_id: str, item_id: str, attempt: int, kind: str, tag: str, text: str,
                    session_key: str) -> None:
        """Written before inject_message is called, so a crash right after the
        call still leaves a record for the reconciler to look up."""
        now = time.time()
        with _lock, self._connect() as conn:
            # The whole text's digest outlives trim_finished: the memory guard
            # (room_memory) still tells the turn from the user's once the text is cut.
            conn.execute(
                "INSERT INTO attempts(attempt_id, item_id, attempt, kind, tag, text, session_key, state, "
                "created_at, updated_at, text_sha) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (attempt_id, item_id, attempt, kind, tag, text, session_key, SUBMITTED, now, now, text_digest(text)),
            )

    def update_attempt(self, attempt_id: str, *, state: Optional[str] = None, detail: Optional[str] = None,
                       turn_id: Optional[str] = None) -> None:
        sets, values = ["updated_at=?"], [time.time()]
        for column, value in (("state", state), ("detail", detail), ("turn_id", turn_id)):
            if value is not None:
                sets.append(f"{column}=?")
                values.append(value)
        with _lock, self._connect() as conn:
            conn.execute(f"UPDATE attempts SET {', '.join(sets)} WHERE attempt_id=?", (*values, attempt_id))

    def attempt_by_tag(self, tag: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM attempts WHERE tag=?", (tag,)).fetchone()
        return dict(row) if row else None

    def attempt(self, attempt_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return dict(row) if row else None

    def note_looked(self, attempt_id: str, labels: Sequence[str]) -> None:
        """Adds what a Pulse turn looked up (pulse_tools labels) to its
        attempt, each once, in the order first used: its cards' Why?."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT looked FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if row is not None:
                    looked = looked_labels(row["looked"])
                    looked += [label for label in dict.fromkeys(labels) if label not in looked]
                    conn.execute("UPDATE attempts SET looked=? WHERE attempt_id=?", (json.dumps(looked), attempt_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def in_flight(self) -> list[dict]:
        marks = ",".join("?" * len(IN_FLIGHT))
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM attempts WHERE state IN ({marks}) ORDER BY created_at",
                                IN_FLIGHT).fetchall()
        return [dict(row) for row in rows]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM attempts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def add_proposal(self, row: dict[str, Any], *, per_turn: int, per_day: int, day_from: float) -> Optional[int]:
        """Keeps a suggestion (pulse_proposals), unless its turn already has
        ``per_turn`` of them or ``per_day`` were made since ``day_from``:
        checked and written in one transaction. Its id, or None."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                turn = conn.execute("SELECT COUNT(*) FROM proposals WHERE attempt_id=?",
                                    (row["attempt_id"],)).fetchone()[0]
                day = conn.execute("SELECT COUNT(*) FROM proposals WHERE created_at>=?", (day_from,)).fetchone()[0]
                if turn >= per_turn or day >= per_day:
                    conn.execute("ROLLBACK")
                    return None
                proposal_id = int(conn.execute(
                    "INSERT INTO proposals(attempt_id, kind, fields, device, profile, line, created_at, expires_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["attempt_id"], row["kind"], json.dumps(row["fields"]), row["device"], row["profile"],
                     row["line"], row["created_at"], row["expires_at"])).lastrowid)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return proposal_id

    def proposal_counts(self, attempt_id: str, day_from: float) -> tuple[int, int]:
        """Suggestions made on this attempt's turn, and since ``day_from``."""
        with self._connect() as conn:
            turn = conn.execute("SELECT COUNT(*) FROM proposals WHERE attempt_id=?", (attempt_id,)).fetchone()[0]
            day = conn.execute("SELECT COUNT(*) FROM proposals WHERE created_at>=?", (day_from,)).fetchone()[0]
        return int(turn), int(day)

    def proposal(self, proposal_id: Any) -> Optional[dict]:
        if isinstance(proposal_id, bool) or not isinstance(proposal_id, int):
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        return _proposal(row) if row else None

    def proposals(self, *, state: Optional[str] = None, uncarded: bool = False, limit: int = 100) -> list[dict]:
        """Suggestions, newest first: in ``state``, and without a card yet."""
        where, values = [], []
        if state is not None:
            where.append("state=?")
            values.append(state)
        if uncarded:
            where.append("card_id IS NULL")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM proposals{clause} ORDER BY created_at DESC, id DESC LIMIT ?",
                                (*values, limit)).fetchall()
        return [_proposal(row) for row in rows]

    def swap_proposal(self, proposal_id: int, was: dict[str, Any], **values: Any) -> bool:
        """Sets ``values`` on a suggestion only while the columns in ``was``
        still hold what was read: one write, so of two taps at once, a
        retry or another device, one moves it and the other finds it moved.
        Whether it moved."""
        unknown = (set(was) | set(values)) - set(_PROPOSAL_MOVES)
        if unknown or not was or not values:  # named into SQL
            raise ValueError(f"unknown or missing columns {sorted(unknown)!r}")
        with _lock, self._connect() as conn:
            return conn.execute(
                f"UPDATE proposals SET {', '.join(f'{key}=?' for key in values)} "
                f"WHERE id=? AND {' AND '.join(f'{key} IS ?' for key in was)}",
                (*values.values(), proposal_id, *was.values())).rowcount > 0

    def add_proposal_card(self, proposal_id: int, row: dict[str, Any]) -> Optional[int]:
        """The suggestion's card, once: the card and the link in one write,
        and nothing when another process made it first. Its id, or None."""
        _check_columns(row, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                linked = conn.execute("SELECT card_id FROM proposals WHERE id=?", (proposal_id,)).fetchone()
                if linked is None or linked[0] is not None:  # gone meanwhile, or carded
                    conn.execute("ROLLBACK")
                    return None
                card_id = int(conn.execute(f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                                           tuple(row.values())).lastrowid)
                conn.execute("UPDATE proposals SET card_id=? WHERE id=?", (card_id, proposal_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return card_id

    def expire_proposals(self, now: float, *, attempts: Sequence[str] = ()) -> int:
        """Waiting suggestions past their time, and those of ``attempts``
        (turns that ended without their message), become expired."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute("UPDATE proposals SET state='expired', decided_at=? "
                                       "WHERE state='waiting' AND expires_at<=?", (now, now)).rowcount
                if attempts:
                    changed += conn.execute(
                        f"UPDATE proposals SET state='expired', decided_at=? WHERE state='waiting' "
                        f"AND attempt_id IN ({','.join('?' * len(attempts))})", (now, *attempts)).rowcount
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return changed

    def prune_proposals(self, before: float) -> int:
        """Drops suggestions made before ``before`` whose card is gone too."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM proposals WHERE created_at<? AND (card_id IS NULL OR card_id NOT IN "
                                "(SELECT id FROM cards))", (before,)).rowcount

    def looked_attempts(self, limit: int = 20) -> list[dict]:
        """The latest attempts whose turn looked something up, newest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM attempts WHERE looked != '' ORDER BY created_at DESC LIMIT ?",
                                (limit,)).fetchall()
        return [dict(row) for row in rows]

    def failing_streak(self, limit: int = 100) -> list[dict]:
        """The attempts that finished since the last one Hermes delivered
        finished, newest first, at most ``limit`` (``pulse.turn_trouble``):
        every one of them failed, was refused or was never admitted. Counted
        from when each finished, so a report that sat queued and was
        delivered after them still clears them."""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(updated_at) AS at FROM attempts WHERE state=?", (DELIVERED,)).fetchone()
            after = row["at"] if row and row["at"] is not None else -math.inf
            rows = conn.execute(
                f"SELECT * FROM attempts WHERE updated_at>? AND state IN ({','.join('?' * len(FINAL))}) "
                "ORDER BY updated_at DESC LIMIT ?", (after, *FINAL, limit)).fetchall()
        return [dict(row) for row in rows]

    def last_delivered_at(self) -> Optional[float]:
        """When the newest attempt Hermes delivered, of any kind, was delivered."""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(updated_at) AS at FROM attempts WHERE state=?", (DELIVERED,)).fetchone()
        return row["at"] if row and row["at"] is not None else None

    def last_attempt_at(self, kind: str) -> Optional[float]:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(created_at) AS at FROM attempts WHERE kind=?", (kind,)).fetchone()
        return row["at"] if row and row["at"] is not None else None

    def trim_finished(self, kind: str) -> None:
        """Cuts finished attempts of ``kind`` down to their first line: the
        full text was only kept to recognise the turn, and Hermes's own
        transcript has it."""
        marks = ",".join("?" * len(FINAL))
        with _lock, self._connect() as conn:
            conn.execute(f"UPDATE attempts SET text = substr(text, 1, instr(text || char(10), char(10)) - 1) "
                         f"WHERE kind=? AND state IN ({marks}) AND instr(text, char(10)) > 0", (kind, *FINAL))

    def attempts_for_suffix(self, suffix: str) -> list[dict]:
        """Attempts whose item id ends with ``suffix`` (a follow-up's attempts
        each get a fresh id ending with its item), oldest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM attempts WHERE substr(item_id, -?) = ? ORDER BY created_at, attempt",
                                (len(suffix), suffix)).fetchall()
        return [dict(row) for row in rows]

    def retire_attempts(self, suffix: str) -> None:
        """Moves an item's attempts out of ``attempts_for_suffix``'s reach: a
        follow-up's next news is sent and settled on its own attempts."""
        with _lock, self._connect() as conn:
            conn.execute("UPDATE attempts SET item_id = item_id || '-done' WHERE substr(item_id, -?) = ?",
                         (len(suffix), suffix))

    def attempts_since(self, kind: str, since: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM attempts WHERE kind=? AND created_at >= ? ORDER BY created_at",
                                (kind, since)).fetchall()
        return [dict(row) for row in rows]

    def counts(self, kind: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS n FROM attempts WHERE kind=? GROUP BY state",
                                (kind,)).fetchall()
        return {row["state"]: row["n"] for row in rows}

    # Report ratings -------------------------------------------------------

    def set_ratings(self, attempt_id: str, items_json: str, ratings_json: str) -> bool:
        """Stores a report's items and ratings; True when they changed. A
        report split into cards takes none: it's rated on its cards."""
        with _lock, self._connect() as conn:
            if str(attempt_id) in _listed(conn, SPLIT_REPORTS):
                return False
            row = conn.execute("SELECT items_json, ratings_json FROM report_ratings WHERE attempt_id=?",
                               (attempt_id,)).fetchone()
            if row is not None and row["items_json"] == SPLIT_ITEMS:
                return False
            if row is not None and (row["items_json"], row["ratings_json"]) == (items_json, ratings_json):
                return False
            conn.execute(
                "INSERT INTO report_ratings(attempt_id, items_json, ratings_json, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(attempt_id) DO UPDATE SET items_json=excluded.items_json, "
                "ratings_json=excluded.ratings_json, updated_at=excluded.updated_at",
                (attempt_id, items_json, ratings_json, time.time()))
        return True

    def all_ratings(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM report_ratings ORDER BY attempt_id").fetchall()
        return [dict(row) for row in rows]

    # Outcomes (designs/proactivity.md 3.6) --------------------------------

    def add_outcome(self, row: dict[str, Any]) -> None:
        columns = ("at", "session_id", "turn_id", "task_id", "tool_call_id", "tool", "action", "label",
                   "args_digest", "status", "error_type", "error", "ids_json", "duration_ms")
        with _lock, self._connect() as conn:
            conn.execute(f"INSERT INTO outcomes({', '.join(columns)}) VALUES({','.join('?' * len(columns))})",
                         tuple(row[column] for column in columns))

    def recent_outcomes(self, limit: int = 20, *, session_id: Optional[str] = None) -> list[dict]:
        where, params = ("WHERE session_id=? ", (session_id,)) if session_id else ("", ())
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM outcomes {where}ORDER BY id DESC LIMIT ?",
                                (*params, limit)).fetchall()
        return [dict(row) for row in rows]

    def outcomes_between(self, session_id: str, start: float, end: float, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            # The latest win a cut: they sit nearest the rows they're shown with.
            rows = conn.execute("SELECT * FROM outcomes WHERE session_id=? AND at >= ? AND at <= ? ORDER BY at DESC "
                                "LIMIT ?", (session_id, start, end, limit)).fetchall()
        return [dict(row) for row in rows]

    def outcome_counts(self, since: float) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM outcomes WHERE at >= ? GROUP BY status",
                                (since,)).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def prune_outcomes(self, *, before: float, keep: int) -> int:
        """Drops outcomes older than ``before``, and the oldest past ``keep``."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            removed = conn.execute("DELETE FROM outcomes WHERE at < ?", (before,)).rowcount
            removed += conn.execute("DELETE FROM outcomes WHERE id <= (SELECT id FROM outcomes ORDER BY id DESC "
                                    "LIMIT 1 OFFSET ?)", (keep,)).rowcount
            conn.execute("COMMIT")
        return removed


    # Memory (designs/pulse-slice-1.md) -----------------------------------

    def watermark(self, profile: str, chat_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM watermarks WHERE profile=? AND chat_id=?",
                               (profile, chat_id)).fetchone()
        return dict(row) if row else None

    def watermarks(self, marks: str = "watermarks", window: Optional[float] = None) -> list[dict]:
        """Where each chat was read to; with ``window``, only that backfill window's marks."""
        _check_marks(marks)
        with self._connect() as conn:
            if marks == "backfill_marks" and window is not None:
                rows = conn.execute("SELECT * FROM backfill_marks WHERE window_from=?", (window,)).fetchall()
            else:
                rows = conn.execute(f"SELECT * FROM {marks}").fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _mark(conn: Any, marks: str, profile: str, chat_id: str, window: float) -> Optional[Any]:
        row = conn.execute(f"SELECT * FROM {marks} WHERE profile=? AND chat_id=?", (profile, chat_id)).fetchone()
        if row is not None and marks == "backfill_marks" and row["window_from"] != window:
            conn.execute("DELETE FROM backfill_marks WHERE profile=? AND chat_id=?", (profile, chat_id))
            return None  # another window's mark
        return row

    def clear_backfill_marks(self, keep_window: Optional[float] = None) -> None:
        """Drops backfill marks; with ``keep_window``, all but that window's."""
        with _lock, self._connect() as conn:
            if keep_window is None:
                conn.execute("DELETE FROM backfill_marks")
            else:
                conn.execute("DELETE FROM backfill_marks WHERE window_from!=?", (keep_window,))

    def advance(self, profile: str, chat_id: str, *, message_id: int, at: float,
                items: Sequence[dict[str, Any]] = (), closed: Sequence[dict[str, Any]] = (),
                claims: Sequence[dict[str, Any]] = (), after_id: int = 0, marks: str = "watermarks",
                window: float = 0.0) -> Optional[list[int]]:
        """Records a read chunk: its items, the remembered items it repeats,
        replaces or closes, Hermes's claims in it (pulse_claims.judge: one
        kept before stays as it was), and the chat read up to row ``message_id``
        (written at ``at``), in one transaction, so a chunk is never half
        kept. Only if the chat was still read up to ``after_id``, so a chunk
        two processes read is kept once. Returns the new items' ids, or None
        when another reader got there first.

        An item with ``same_as`` only brings that item's last mention (and a
        due date it lacked, or the yearly date a fact said again gives) up to
        date; one with ``replaces`` supersedes the
        old item, which is kept with when and by what it stopped being true.
        Nothing is deleted. ``marks`` names the table that says where the
        chat was read to (MARKS), and ``window`` the backfill window's start.
        A new item marked ``late`` (pulse_memory.LATE_S) is kept as expired.
        An item ``closed`` closes whether open or reminded, and its cards get
        Pulse's done mark in the same write (_mark_cards_done), so none is
        left open behind it."""
        _check_marks(marks)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._mark(conn, marks, profile, chat_id, window)
            if (row["message_id"] if row else 0) != after_id:
                conn.execute("ROLLBACK")
                return None
            ids = _keep(conn, profile, chat_id, items, closed,
                        lambda entry: f"chat {chat_id} message {entry['message_id']}: {entry['evidence']}")
            conn.executemany(
                "INSERT OR IGNORE INTO claims(chat_id, message_id, action, text, evidence, said_at, turn_from, "
                "turn_to, backed_by, calls_json, kept_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [(chat_id, claim["message_id"], claim["action"], claim["text"], claim["evidence"], claim["said_at"],
                  claim["turn_from"], claim["turn_to"], claim["backed_by"], claim["calls_json"], claim["kept_at"])
                 for claim in claims])
            conn.execute(
                f"INSERT INTO {marks}(profile, chat_id, message_id, at) VALUES(?,?,?,?) "
                "ON CONFLICT(profile, chat_id) DO UPDATE SET message_id=excluded.message_id, at=excluded.at, "
                "failures=0, retry_at=0", (profile, chat_id, message_id, at))
            if marks == "backfill_marks":
                conn.execute("UPDATE backfill_marks SET window_from=? WHERE profile=? AND chat_id=?",
                             (window, profile, chat_id))
            conn.execute("COMMIT")
        return ids

    def claims(self, limit: int = 50, *, unbacked: bool = False) -> list[dict]:
        """Hermes's claims kept to judge (pulse_claims), the latest said
        first; with ``unbacked``, only the ones no call backed."""
        where = "WHERE backed_by='' " if unbacked else ""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM claims {where}ORDER BY said_at DESC, id DESC LIMIT ?", (limit,))]

    def prune_claims(self, before: float) -> int:
        """Forgets the claims kept before ``before``."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM claims WHERE kept_at < ?", (before,)).rowcount

    def keep_inbox(self, *, mark: list, after: Optional[list], items: Sequence[dict[str, Any]] = (),
                   closed: Sequence[dict[str, Any]] = ()) -> Optional[list[int]]:
        """Records a read batch of the Shortcuts inbox (pulse_memory.read_inbox)
        as ``advance`` records a chunk: its deadlines, the ones it repeats,
        replaces or closes, and the inbox read up to ``mark`` (INBOX_MARK),
        in one transaction, only if it was still read up to ``after`` and
        the inbox is still read (INBOX_SETTING). Its items are this
        profile's, with no chat. Returns the new items' ids, or None when
        another reader got there first, or it was turned off meanwhile."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            stored = {row["key"]: row["value_json"] for row in conn.execute(
                "SELECT key, value_json FROM settings WHERE key IN (?, ?)", (INBOX_MARK, INBOX_SETTING))}
            try:
                current = json.loads(stored[INBOX_MARK]) if INBOX_MARK in stored else None
            except ValueError:
                current = None
            try:
                reading = json.loads(stored[INBOX_SETTING]) if INBOX_SETTING in stored else True
            except ValueError:
                reading = True
            if current != after or reading is False:
                conn.execute("ROLLBACK")
                return None
            ids = _keep(conn, "", "", items, closed, lambda entry: f"inbox {entry['event']}: {entry['evidence']}")
            conn.execute("INSERT INTO settings(key, value_json) VALUES(?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (INBOX_MARK, json.dumps(mark)))
            conn.execute("COMMIT")
        return ids

    def chunk_failed(self, profile: str, chat_id: str, *, retry_at: float, after_id: int = 0,
                     now: float = 0.0, marks: str = "watermarks", window: float = 0.0) -> int:
        """Counts a failed read of the chat's next chunk, unless another
        reader moved the chat past ``after_id`` or already counted a failure
        that is still waiting for its retry; returns the count, or 0 when
        it didn't count this one."""
        _check_marks(marks)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._mark(conn, marks, profile, chat_id, window)
            if (row["message_id"] if row else 0) != after_id:
                conn.execute("ROLLBACK")
                return 0
            if row and row["failures"] and row["retry_at"] > now:
                conn.execute("ROLLBACK")
                return 0  # another reader already counted this round's failure
            conn.execute(
                f"INSERT INTO {marks}(profile, chat_id, message_id, at, failures, retry_at) VALUES(?,?,0,0,1,?) "
                "ON CONFLICT(profile, chat_id) DO UPDATE SET failures=failures+1, retry_at=excluded.retry_at",
                (profile, chat_id, retry_at))
            if marks == "backfill_marks":
                conn.execute("UPDATE backfill_marks SET window_from=? WHERE profile=? AND chat_id=?",
                             (window, profile, chat_id))
            failures = conn.execute(f"SELECT failures FROM {marks} WHERE profile=? AND chat_id=?",
                                    (profile, chat_id)).fetchone()["failures"]
            conn.execute("COMMIT")
        return failures

    def open_items(self, kind: str = "", limit: int = -1, *, profile: Optional[str] = None,
                   soonest: bool = False, stale_before: Optional[float] = None) -> list[dict]:
        """Open items, most recently mentioned first, or with ``soonest``
        dated ones soonest due first and then the rest. With ``stale_before``,
        not the ones ``expire_items(due_before=stale_before)`` would close."""
        where, params = "", []
        if stale_before is not None:
            where, params = where + "AND NOT (due_at IS NOT NULL AND due_at < ? AND mentioned_at < ?) ", \
                params + [stale_before, stale_before]
        if kind:
            where, params = where + "AND kind=? ", params + [kind]
        if profile is not None:
            where, params = where + "AND profile=? ", params + [profile]
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM items WHERE status='open' AND superseded_at IS NULL {where}"
                                f"ORDER BY {'due_at IS NULL, due_at, ' if soonest else ''}mentioned_at DESC, id DESC LIMIT ?",
                                (*params, limit)).fetchall()
        return [dict(row) for row in rows]

    def done_items(self, since: float, limit: int = 50, *, skip_kinds: Sequence[str] = (),
                   skip_closer: str = "") -> list[dict]:
        """Items closed as done at ``since`` or later and still current,
        latest closed first (a close time stored as text, which SQLite
        sorts after every number, isn't counted: it would be "since" for
        ever): none of ``skip_kinds``, nor one ``skip_closer``
        closed (it alone, or with a note after it: "told (…)")."""
        kinds = ",".join("?" * len(skip_kinds))
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM items WHERE status='done' AND typeof(closed_at) IN ('integer', 'real') "
                "AND closed_at>=? AND superseded_at IS NULL "
                f"AND kind NOT IN ({kinds}) AND (?='' OR (closed_by IS NOT ? AND substr(closed_by, 1, ?) IS NOT ?)) "
                "ORDER BY closed_at DESC, id DESC LIMIT ?",
                (since, *skip_kinds, skip_closer, skip_closer, len(skip_closer) + 2, f"{skip_closer} (", limit))]

    def yearly_facts(self, *, profile: Optional[str] = None, without: Sequence[str] = ()) -> list[dict]:
        """Open facts about a date that comes back every year (pulse_dates),
        of ``profile``, or every profile's when None, but for the ones named
        in ``without``; oldest first."""
        where, params = ("AND profile=? ", [profile]) if profile is not None else ("", [])
        if without:
            where, params = where + f"AND profile NOT IN ({','.join('?' * len(without))}) ", params + list(without)
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM items WHERE status='open' AND superseded_at IS NULL AND kind='fact' "
                f"AND every_year!='' {where}ORDER BY id", params)]

    def deadlines(self) -> list[dict]:
        """Open deadlines memory found in the Shortcuts inbox, soonest first."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM items WHERE status='open' AND superseded_at IS NULL AND from_inbox!='' "
                "ORDER BY due_at, id")]

    def inbox_items(self) -> list[dict]:
        """Every item memory found in the Shortcuts inbox, whatever became of
        it, for pulse_memory.forget_inbox."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id, from_inbox, status, closed_at, superseded_at, superseded_by, valid_from FROM items "
                "WHERE from_inbox!='' ORDER BY id")]

    def items_from_inbox(self, device: Optional[str] = None, events: Optional[Sequence[str]] = None) -> list[int]:
        """The items memory found in Shortcuts inbox events: ``events`` of
        ``device``'s, all of ``device``'s, or every one (no device)."""
        with self._connect() as conn:
            if device is None:
                rows = conn.execute("SELECT id FROM items WHERE from_inbox!=''").fetchall()
            elif events is None:
                rows = conn.execute("SELECT id FROM items WHERE substr(from_inbox, 1, ?)=?",
                                    (len(device) + 1, f"{device}/")).fetchall()
            else:
                rows = []
                refs = [f"{device}/{event}" for event in events]
                for start in range(0, len(refs), 400):  # within SQLite's bound parameters
                    chunk = refs[start:start + 400]
                    rows += conn.execute(f"SELECT id FROM items WHERE from_inbox IN ({','.join('?' * len(chunk))})",
                                         chunk).fetchall()
        return sorted(row["id"] for row in rows)

    def delete_items(self, ids: Sequence[int]) -> int:
        """Deletes items memory found in the Shortcuts inbox, and their
        follow-up rows (pulse_memory.forget_inbox); never an item from a
        chat. The cards made from them stay, as what Pulse already said."""
        gone = 0
        for start in range(0, len(ids), 400):  # within SQLite's bound parameters
            chunk = tuple(ids[start:start + 400])
            marks = ",".join("?" * len(chunk))
            with _lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                found = [row["id"] for row in conn.execute(
                    f"SELECT id FROM items WHERE id IN ({marks}) AND from_inbox!=''", chunk)]
                if found:
                    held = ",".join("?" * len(found))
                    conn.execute(f"DELETE FROM followups WHERE item_id IN ({held})", found)
                    conn.execute(f"DELETE FROM items WHERE id IN ({held})", found)
                conn.execute("COMMIT")
            gone += len(found)
        return gone

    def remembered_items(self, *, limit: Optional[int], reminded_since: float) -> list[dict]:
        """What memory reads a chat beside: the open items, and the
        commitments reminded since ``reminded_since``, which a chat can still
        show done; most recently mentioned first. Every profile's: memory is
        the user's, whichever profile's chat said it, and the report reads
        it whole, so a thing said in two profiles' chats is one item
        (notifier #550). ``limit`` None reads them all."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM items WHERE superseded_at IS NULL AND (status='open' "
                                "OR (status='reminded' AND typeof(closed_at) IN ('integer', 'real') AND closed_at >= ?)) "
                                "ORDER BY mentioned_at DESC, id DESC LIMIT ?",
                                (reminded_since, -1 if limit is None else limit)).fetchall()
        return [dict(row) for row in rows]

    def expire_items(self, *, due_before: float, now: float) -> int:
        """Open items due before ``due_before`` and not mentioned since."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE items SET status='expired', closed_by='expiry', closed_at=? WHERE status='open' "
                "AND superseded_at IS NULL AND due_at IS NOT NULL AND due_at < ? AND mentioned_at < ?",
                (now, due_before, due_before)).rowcount

    def close_item(self, item_id: int, *, status: str, closed_by: str) -> bool:
        with _lock, self._connect() as conn:
            changed = conn.execute(
                "UPDATE items SET status=?, closed_by=?, closed_at=? WHERE id=? AND status='open' "
                "AND superseded_at IS NULL",
                (status, closed_by, time.time(), item_id)).rowcount
        return bool(changed)

    def current_item(self, item_id: int) -> Optional[int]:
        """The open item standing for ``item_id`` now: itself, or what
        replaced it; None once it's closed."""
        with self._connect() as conn:
            return _current(conn, item_id)

    def item(self, item_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def closed_since(self, item_id: int, since: float) -> bool:
        """Whether ``item_id``, or what replaced it, closed at ``since`` or
        later: done, cancelled or expired then (one closed before, a promise
        Pulse told the user, say, doesn't count)."""
        with self._connect() as conn:
            for _ in range(MAX_CHAIN):
                row = conn.execute("SELECT status, closed_at, superseded_by FROM items WHERE id=?",
                                   (item_id,)).fetchone()
                if row is None:
                    return False
                if row["status"] not in ("open", "reminded"):
                    return close_time(row["closed_at"]) >= since
                if row["superseded_by"] is None:
                    return False
                item_id = row["superseded_by"]
        return False

    # Follow-ups -------------------------------------------------------------

    def add_asked_item(self, item: dict[str, Any], *, next_check_at: float, now: float) -> int:
        """Something the user asked Pulse to bring up (pulse_asks): an open
        commitment, said outright, with its check at ``next_check_at``, in
        one transaction so no schedule run sees it without one. Its id."""
        row = {"every_year": "", "occasion": "", "from_inbox": "", "sender": "", "place_words": "", "place_on": "",
               "explicit": 1, "recorded_at": now, "valid_from": item["mentioned_at"], **item}
        columns = ITEM_COLUMNS + ("asked",)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                item_id = int(conn.execute(
                    f"INSERT INTO items({', '.join(columns)}) VALUES({','.join('?' * len(columns))})",
                    tuple(row[column] for column in columns)).lastrowid)
                conn.execute("INSERT INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                             "VALUES(?,?,'',?,?)", (item_id, next_check_at, now, now))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return item_id

    def add_followup(self, item_id: int, *, next_check_at: float, now: float, decision: str = "") -> None:
        """A check schedule for an item that has none yet."""
        with _lock, self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                         "VALUES(?,?,?,?,?)", (item_id, next_check_at, decision, now, now))

    def place_followup(self, item_id: int, *, next_check_at: float, now: float, decision: str) -> None:
        """A check schedule waiting for the item's place (``decision``): a
        new one, or one still waiting for its first or next check (as
        sooner_followups brings closer), for an item a repeat named a place
        for since."""
        with _lock, self._connect() as conn:
            conn.execute("INSERT INTO followups(item_id, next_check_at, decision, created_at, updated_at) "
                         "VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                         "next_check_at=excluded.next_check_at, decision=excluded.decision, "
                         "updated_at=excluded.updated_at WHERE followups.next_check_at IS NOT NULL "
                         "AND followups.decision IN ('', 'wait', 'check failed')",
                         (item_id, next_check_at, decision, now, now))

    def end_followups(self, *, keep: set, now: float, only: Optional[int] = None) -> None:
        """Stops checking items no longer open (``only``: just that one).
        A follow-up waiting to be told, told or undelivered keeps its row."""
        with _lock, self._connect() as conn:
            rows = conn.execute("SELECT item_id FROM followups WHERE next_check_at IS NOT NULL"
                                + (" AND item_id=?" if only is not None else ""),
                                (only,) if only is not None else ()).fetchall()
            for row in rows:
                if row["item_id"] not in keep:
                    conn.execute("UPDATE followups SET next_check_at=NULL, decision='closed', updated_at=? "
                                 "WHERE item_id=?", (now, row["item_id"]))

    def sooner_followups(self, factor: float, now: float) -> None:
        """Brings every waiting check closer by ``factor`` (never before now).
        One the user asked Pulse to bring up (pulse_asks) keeps its time."""
        with _lock, self._connect() as conn:
            conn.execute("UPDATE followups SET next_check_at = ? + (next_check_at - ?) * ?, updated_at=? "
                         "WHERE next_check_at > ? AND decision IN ('', 'wait', 'check failed') "
                         "AND item_id NOT IN (SELECT id FROM items WHERE asked != '')",
                         (now, now, factor, now, now))

    def followup(self, item_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM followups WHERE item_id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def due_followups(self, now: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM followups WHERE next_check_at IS NOT NULL AND next_check_at <= ? "
                                "ORDER BY next_check_at", (now,)).fetchall()
        return [dict(row) for row in rows]

    def decide_followup(self, item_id: int, *, decision: str, news: str, why: str, checks: int,
                        next_check_at: Optional[float], now: float, failures: int = 0,
                        timing: Optional[dict[str, Any]] = None) -> None:
        """``failures``: checks failed in a row (any decision resets it).
        ``timing``: when its news may push (pulse_followup.followup_timing),
        kept as given; None clears it."""
        with _lock, self._connect() as conn:
            conn.execute("UPDATE followups SET decision=?, news=?, why=?, checks=?, failures=?, next_check_at=?, "
                         "updated_at=?, timing=? WHERE item_id=?",
                         (decision, news, why, checks, failures, next_check_at, now,
                          json.dumps(timing, sort_keys=True) if timing else "", item_id))

    def set_followup_pick(self, item_id: int, pick: str) -> None:
        """The pick (pulse_picks, JSON; "" for none) of the news a check
        just decided, which the follow-up's card keeps."""
        with _lock, self._connect() as conn:
            conn.execute("UPDATE followups SET pick=? WHERE item_id=?", (pick, item_id))

    def followups_to_tell(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM followups WHERE decision='tell' ORDER BY updated_at").fetchall()
        return [dict(row) for row in rows]

    def followups(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM followups ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def followup_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT decision, COUNT(*) AS n FROM followups GROUP BY decision").fetchall()
        return {(row["decision"] or "waiting"): row["n"] for row in rows}

    # Moments (pulse_places) --------------------------------------------------

    def add_moments(self, moments: Sequence[dict[str, Any]], now: float) -> list[str]:
        """Keeps the arrivals and departures the location store passed on,
        each once (a batch sent again adds nothing); the new ones' ids."""
        added = []
        with _lock, self._connect() as conn:
            for moment in moments:
                if conn.execute("INSERT OR IGNORE INTO moments(id, place_id, place, kind, event, at, received_at, "
                                "keep, reach) VALUES(?,?,?,?,?,?,?,?,?)",
                                (moment["id"], moment["place_id"], moment["place"], moment["kind"], moment["on"],
                                 moment["at"], now, 1 if moment["keep"] else 0, moment.get("reach") or "")).rowcount:
                    added.append(moment["id"])
        return added

    def new_moments(self) -> list[dict]:
        """The moments not handled yet, oldest first."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM moments WHERE handled_at IS NULL ORDER BY at, id").fetchall()]

    def moment_handled(self, moment_id: str, outcome: dict[str, Any], now: float) -> bool:
        """Records what a moment did; False when it was handled already. One
        from a phone that keeps no history keeps only its id and when, so
        the same batch sent again adds nothing."""
        with _lock, self._connect() as conn:
            return bool(conn.execute(
                "UPDATE moments SET handled_at=?, outcome=CASE WHEN keep THEN ? ELSE '' END, "
                "place_id=CASE WHEN keep THEN place_id ELSE '' END, place=CASE WHEN keep THEN place ELSE '' END, "
                "kind=CASE WHEN keep THEN kind ELSE '' END WHERE id=? AND handled_at IS NULL",
                (now, json.dumps(outcome, sort_keys=True), moment_id)).rowcount)

    def moments(self, since: float = 0.0, limit: int = 50) -> list[dict]:
        """The moments kept that came at ``since`` or later, newest first
        (`pulse where`)."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM moments WHERE place!='' AND received_at>=? ORDER BY at DESC, id DESC LIMIT ?",
                (since, limit)).fetchall()]

    def prune_moments(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM moments WHERE received_at < ?", (before,)).rowcount

    def clear_moments(self, device: Optional[str] = None) -> int:
        """Deletes every moment and shop walked into (Pulse or Where you are
        turned off, or the location shared here wiped), or one device's
        (that device wiped)."""
        with _lock, self._connect() as conn:
            if device is None:
                conn.execute("DELETE FROM spot_entries")
                return conn.execute("DELETE FROM moments").rowcount
            conn.execute("DELETE FROM spot_entries WHERE device=?", (device,))
            prefix = f"{device}/"
            return conn.execute("DELETE FROM moments WHERE substr(id, 1, ?) = ?", (len(prefix), prefix)).rowcount

    # Walking past (pulse_spots) ------------------------------------------------

    def add_spot_entry(self, entry: dict[str, Any]) -> bool:
        """Keeps a shop the phone said the user walked into, once (a batch
        sent again adds nothing); whether it was new."""
        with _lock, self._connect() as conn:
            return bool(conn.execute(
                "INSERT OR IGNORE INTO spot_entries(id, device, watch, query, name, at, received_at, distance_m, "
                "accuracy_m, speed_mps, radius_m, depth_m, late_s, intent, confirmed, moment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                tuple(entry.get(key) for key in ("id", "device", "watch", "query", "name", "at", "received_at",
                                                 "distance_m", "accuracy_m", "speed_mps", "radius_m", "depth_m",
                                                 "late_s", "intent", "confirmed", "moment"))).rowcount)

    def spot_entries(self, limit: int = 50) -> list[dict]:
        """The shops walked into, newest first (`pulse spots`)."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM spot_entries ORDER BY at DESC, id DESC LIMIT ?", (limit,)).fetchall()]

    def clear_spot_entries(self) -> int:
        """Forgets every shop come near (walking past turned off)."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM spot_entries").rowcount

    def prune_spot_entries(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM spot_entries WHERE received_at < ?", (before,)).rowcount

    # Cards and lessons (pulse_learning) --------------------------------------

    def add_card(self, row: dict[str, Any]) -> int:
        _check_columns(row, CARD_COLUMNS)
        with _lock, self._connect() as conn:
            columns = ", ".join(row)
            return int(conn.execute(f"INSERT INTO cards({columns}) VALUES({', '.join('?' * len(row))})",
                                    tuple(row.values())).lastrowid)

    def add_cards(self, rows: Sequence[dict[str, Any]], *, attempt: str = "", marks: Sequence[str] = (),
                  keep: int = 50, links: Sequence[int] = (), updates: Sequence[tuple[int, dict[str, Any]]] = (),
                  closes: Sequence[int] = (), now: Optional[float] = None) -> list[int]:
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
            _check_columns({k: v for k, v in change.items() if k not in ("fallback", "link")}, CARD_COLUMNS)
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
                ids = [int(conn.execute(f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                                        tuple(row.values())).lastrowid) for row in rows]
                conn.executemany("UPDATE candidates SET card_id=? WHERE id=?", list(zip(ids, links)))
                for card_id, change in updates:
                    fields = {k: v for k, v in change.items() if k not in ("fallback", "link")}
                    if _card_open(conn, card_id):
                        conn.execute(f"UPDATE cards SET {', '.join(f'{k}=?' for k in fields)}, updated_at=?, "
                                     "seen_at=NULL WHERE id=?", (*fields.values(), now, card_id))
                    else:
                        row = change["fallback"]
                        card_id = int(conn.execute(
                            f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                            tuple(row.values())).lastrowid)
                    if change.get("link") is not None:
                        conn.execute("UPDATE candidates SET card_id=? WHERE id=?", (card_id, change["link"]))
                    ids.append(card_id)
                for card_id in closes:
                    if _card_open(conn, card_id):
                        conn.execute("INSERT INTO card_done(card_id, done_at, done_by, prior_json) VALUES(?,?,?,'{}')",
                                     (card_id, now, INCIDENT))
                        conn.execute("UPDATE card_acts SET check_at=NULL WHERE card_id=?", (card_id,))
                if SPLIT_REPORTS in lists:
                    # Its typed ratings go, and the row stays as a mark that
                    # outlasts the trimmed list, so none are read back later.
                    conn.execute(
                        "INSERT INTO report_ratings(attempt_id, items_json, ratings_json, updated_at) "
                        "VALUES(?, ?, '[]', ?) ON CONFLICT(attempt_id) DO UPDATE SET "
                        "items_json=excluded.items_json, ratings_json='[]', updated_at=excluded.updated_at",
                        (attempt, SPLIT_ITEMS, time.time()))
                for key, value in lists.items():
                    conn.execute("INSERT INTO settings(key, value_json) VALUES(?, ?) "
                                 "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                                 (key, json.dumps((value + [attempt])[-keep:])))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return ids

    def rated_cards(self, kind: str) -> list[dict]:
        """``kind``'s cards the user rated useful or not: not "wrong time",
        which rates when a card came, not the card."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT item_id, topic, rating, rated_at FROM cards WHERE kind=? AND rating!='' AND reason!=?",
                (kind, WRONG_TIME))]

    def card(self, card_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        return dict(row) if row else None

    def touched_cards(self, limit: int) -> list[dict]:
        """The cards made or last updated most recently (pulse_picks), newest
        first, but those held for a moment."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cards WHERE level!=? ORDER BY max(coalesce(updated_at, 0), created_at) DESC, "
                                "id DESC LIMIT ?", (MOMENT, limit)).fetchall()
        return [dict(row) for row in rows]

    def cards(self, limit: int = 100, without: Sequence[str] = ()) -> list[dict]:
        """The newest cards, but those of the kinds in ``without`` and those
        held for a moment (``moment_cards``), newest first: newest by their
        last word, so one a pick updated lately is among them however old
        (pulse_picks), listed by when it was made."""
        clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM (SELECT * FROM cards WHERE level!=?{clause} "
                                "ORDER BY max(coalesce(updated_at, 0), created_at) DESC, id DESC LIMIT ?) "
                                "ORDER BY created_at DESC, id DESC", (MOMENT, *without, limit)).fetchall()
        return [dict(row) for row in rows]

    def unseen_cards(self, without: Sequence[str] = ()) -> int:
        clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
        with self._connect() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM cards WHERE seen_at IS NULL AND level!=?{clause}",
                                    (MOMENT, *without)).fetchone()[0])

    def see_cards(self, ids: Optional[list[int]], now: float, without: Sequence[str] = ()) -> int:
        """Marks cards seen: these, or every one ``cards`` gives but those
        of the kinds in ``without`` when ``ids`` is None."""
        with _lock, self._connect() as conn:
            if ids is None:
                clause = f" AND kind NOT IN ({','.join('?' * len(without))})" if without else ""
                return conn.execute(f"UPDATE cards SET seen_at=? WHERE seen_at IS NULL AND level!=?{clause}",
                                    (now, MOMENT, *without)).rowcount
            if not ids:
                return 0
            return conn.execute(f"UPDATE cards SET seen_at=? WHERE seen_at IS NULL AND id IN ({','.join('?' * len(ids))})",
                                (now, *ids)).rowcount

    def card_for(self, kind: str, item_id: int, news: str) -> Optional[int]:
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM cards WHERE kind=? AND item_id=? AND news=?",
                               (kind, item_id, news)).fetchone()
        return int(row["id"]) if row else None

    def card_for_message(self, kind: str, chat_id: str, message_id: int) -> Optional[int]:
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM cards WHERE kind=? AND chat_id=? AND message_id=?",
                               (kind, chat_id, message_id)).fetchone()
        return int(row["id"]) if row else None

    def brought_by(self, brief: str) -> int:
        """How many held cards the brief ``brief`` brought (stamped once it
        was delivered: pulse_brief.settle)."""
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM cards WHERE brief=? AND kind!='brief'",
                                    (brief,)).fetchone()[0])

    def held_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM cards WHERE level='brief' AND briefed_at IS NULL "
                                    "AND dismissed_at IS NULL "
                                    "AND id NOT IN (SELECT card_id FROM card_done)").fetchone()[0])

    def held_cards(self, limit: int) -> list[dict]:
        """Cards waiting for the morning brief, oldest first (not one the
        user already marked done or swiped away)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cards WHERE level='brief' AND briefed_at IS NULL "
                                "AND dismissed_at IS NULL AND id NOT IN (SELECT card_id FROM card_done) "
                                "ORDER BY created_at, id LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def moment_cards(self) -> list[dict]:
        """The cards held for a moment (pulse_places), oldest first, each
        with ``done``: marked done while it waited (pulse_followup.
        check_held)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT *, id IN (SELECT card_id FROM card_done) AS done FROM cards WHERE level=? "
                                "ORDER BY created_at, id", (MOMENT,)).fetchall()
        return [{**dict(row), "done": bool(row["done"])} for row in rows]

    def swap_card_moment(self, card_id: int, old: str, new: str) -> bool:
        """Sets what a held card waits for (its ``moment``, JSON) if it's still
        held and still ``old``; whether it did."""
        with _lock, self._connect() as conn:
            return conn.execute("UPDATE cards SET moment=? WHERE id=? AND level=? AND moment=?",
                                (new, card_id, MOMENT, old)).rowcount > 0

    def release_card(self, card_id: int, *, level: str, now: float, why: str, news: Optional[str] = None,
                     looked: Optional[str] = None, fresh: bool = True) -> bool:
        """Puts a card held for a moment on the screen at ``level``, its Why?
        now ``why``, with ``news`` and ``looked`` when given (the turn that
        brought it up said it); ``fresh``: as new, at the top of the list,
        else where it was made, seen. What it waited for goes, so no place
        or time the user was there stays on it. Whether it was still held."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE cards SET level=?, why=?, news=COALESCE(?, news), looked=COALESCE(?, looked), moment='', "
                "created_at=CASE WHEN ? THEN ? ELSE created_at END, "
                "seen_at=CASE WHEN ? THEN NULL ELSE COALESCE(seen_at, ?) END WHERE id=? AND level=?",
                (level, why, news, looked, fresh, now, fresh, now, card_id, MOMENT)).rowcount > 0

    def found_cards(self, since: float) -> list[dict]:
        """Report items Pulse found on its own (nothing remembered behind
        them) since ``since`` that are on the screen: not held for the brief,
        put away, rated not useful (Wrong time is only about when) or marked
        done, and not tapped Do it on (its check reads the chat) or put back
        with Undo after Pulse marked it; oldest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cards WHERE kind=? AND item_id IS NULL AND created_at > ? "
                                "AND NOT (level='brief' AND briefed_at IS NULL) AND level!='moment' "
                                "AND dismissed_at IS NULL "
                                "AND NOT (rating='down' AND reason!=?) AND id NOT IN (SELECT card_id FROM card_done) "
                                "AND id NOT IN (SELECT card_id FROM card_acts) AND put_back_at IS NULL "
                                "ORDER BY created_at, id", (NOTICED, since, WRONG_TIME)).fetchall()
        return [dict(row) for row in rows]

    def mark_done(self, card_id: int, item_id: Optional[int], *, closed_by: str, now: float,
                  by: str = "user") -> bool:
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
            conn.execute("INSERT INTO card_done(card_id, done_at, done_by, prior_json) VALUES(?,?,?,?)",
                         (card_id, now, by, json.dumps(prior)))
            conn.execute("UPDATE card_acts SET check_at=NULL WHERE card_id=?", (card_id,))
            if item_id is not None:
                # A fact about a yearly date stays: Done on a card drawn from it
                # is about this year's, and the date comes round again.
                conn.execute("UPDATE items SET status='done', closed_by=?, closed_at=? WHERE id=? "
                             "AND status IN ('open', 'reminded', 'expired') AND superseded_at IS NULL "
                             "AND NOT (kind='fact' AND every_year!='')",
                             (closed_by, now, item_id))
                conn.execute("UPDATE followups SET next_check_at=NULL, decision='closed', updated_at=? "
                             "WHERE item_id=? AND next_check_at IS NOT NULL", (now, item_id))
            conn.execute("UPDATE cards SET seen_at=COALESCE(seen_at, ?) WHERE id=?", (now, card_id))
            if by == USER:
                _put_signal(conn, card_id, prefs.DONE, at=now, useful=1.0, weight=prefs.DONE_WEIGHT)
            conn.execute("COMMIT")
        return True

    def unmark_done(self, card_id: int, item_id: Optional[int], *, closed_by: Sequence[str], now: float) -> bool:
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
            row = conn.execute("SELECT done_by, prior_json FROM card_done WHERE card_id=?", (card_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            conn.execute("DELETE FROM card_done WHERE card_id=?", (card_id,))
            if row["done_by"] in (PULSE, INCIDENT):
                conn.execute("UPDATE cards SET put_back_at=? WHERE id=?", (now, card_id))
            conn.execute("DELETE FROM signals WHERE card_id=? AND what=?", (card_id, prefs.DONE))
            conn.execute("UPDATE signals SET weight=MIN(weight, ?) WHERE card_id=? AND what=?",
                         (prefs.ACT_SENT, card_id, prefs.ACT))
            try:
                prior = json.loads(row["prior_json"])
            except ValueError:
                prior = {}
            prior = prior if isinstance(prior, dict) else {}
            closers = [*closed_by, *([prior["closer"]] if isinstance(prior.get("closer"), str) else [])]
            if isinstance(prior.get("item"), int) and not isinstance(prior["item"], bool):
                item_id = prior["item"]  # the item a chat's close closed: the card's, or what replaced it
            if isinstance(prior.get("status"), str):
                conn.execute("UPDATE items SET status=?, closed_by=?, closed_at=? WHERE id=? "
                             f"AND closed_by IN ({','.join('?' * len(closers))})",
                             (prior["status"], str(prior.get("closed_by") or ""), prior.get("closed_at"),
                              item_id, *closers))
            if isinstance(prior.get("decision"), str) and prior["decision"] != "closed":
                due = prior.get("next_check_at")
                conn.execute("UPDATE followups SET decision=?, next_check_at=?, updated_at=? "
                             "WHERE item_id=? AND decision='closed'",
                             (prior["decision"], max(float(due), now) if isinstance(due, (int, float)) else None,
                              now, item_id))
            conn.execute("COMMIT")
        return True

    def done_marks(self, ids: list[int]) -> dict[int, dict]:
        """Each of these cards' done mark ({done_at, done_by}), for the ones
        marked."""
        if not ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute("SELECT card_id, done_at, done_by FROM card_done "
                                f"WHERE card_id IN ({','.join('?' * len(ids))})", tuple(ids)).fetchall()
        return {int(row["card_id"]): {"done_at": float(row["done_at"]), "done_by": row["done_by"]} for row in rows}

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
            rows = conn.execute("SELECT a.card_id, a.acted_at FROM card_acts a JOIN cards c ON c.id = a.card_id "
                                "WHERE a.check_at IS NOT NULL AND c.dismissed_at IS NULL AND a.acted_at >= c.created_at "
                                f"AND a.card_id IN ({','.join('?' * len(ids))})", tuple(ids)).fetchall()
        return {int(row["card_id"]): float(row["acted_at"]) for row in rows}

    def act_on_card(self, card_id: int, *, now: float, check_at: float,
                    chat: Optional[tuple[str, str]] = None, new_chat: bool = False) -> None:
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
                conn.execute("INSERT INTO card_acts(card_id, acted_at, check_at, chat_profile, chat_id, new_chat) "
                             "VALUES(?,?,?,?,?,?) "
                             "ON CONFLICT(card_id) DO UPDATE SET acted_at=excluded.acted_at, "
                             "check_at=excluded.check_at, checks=0, outcome='', why='', "
                             "chat_profile=excluded.chat_profile, chat_id=excluded.chat_id, "
                             "new_chat=excluded.new_chat",
                             (card_id, now, check_at, profile, chat_id, int(bool(new_chat and not chat))))
                _put_signal(conn, card_id, prefs.ACT, at=now, useful=1.0, weight=prefs.ACT_OPENED)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def due_acts(self, now: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM card_acts WHERE check_at IS NOT NULL AND check_at <= ? "
                                "ORDER BY check_at", (now,)).fetchall()
        return [dict(row) for row in rows]

    def act(self, card_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM card_acts WHERE card_id=?", (card_id,)).fetchone()
        return dict(row) if row else None

    def decide_act(self, card_id: int, *, acted_at: float, check_at: Optional[float], checks: int, outcome: str,
                   why: str, stage: Optional[float] = None) -> bool:
        """Only while the act is the one read (a new Do it meanwhile starts
        over); whether it was. ``stage``: how far Do it got
        (pulse_prefs.ACT_SENT, ACT_DONE), raised on its signal, never
        lowered."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute("UPDATE card_acts SET check_at=?, checks=?, outcome=?, why=? "
                                       "WHERE card_id=? AND acted_at=?",
                                       (check_at, checks, outcome, why, card_id, acted_at)).rowcount
                if changed and stage is not None:
                    _put_signal(conn, card_id, prefs.ACT, at=acted_at, useful=1.0, weight=stage)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return changed > 0

    def bring_back(self, card_id: int, *, level: str, back: str, acted_at: float, why: str, now: float) -> bool:
        """A card whose Do it stalled, back as new at the top of the list
        (pulse_followup.come_back): at ``level``, "brief" holding it for the
        morning brief, its Why? now ``why``; whether it came back. Once: never
        a card back before, nor one marked done, swiped away or rated down
        since ("wrong time" aside: that's about timing, not usefulness)."""
        held = level == "brief"
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE cards SET back=?, back_acted_at=?, why=?, level=?, seen_at=NULL, created_at=?, "
                "briefed_at=CASE WHEN ? THEN NULL ELSE briefed_at END, brief=CASE WHEN ? THEN '' ELSE brief END "
                "WHERE id=? AND back='' AND dismissed_at IS NULL AND NOT (rating='down' AND reason!=?) "
                "AND id NOT IN (SELECT card_id FROM card_done)",
                (back, acted_at, why, level, now, held, held, card_id, WRONG_TIME)).rowcount > 0

    def brief_cards(self, ids: list[int], now: float, brief: str = "") -> None:
        """Stamps held cards as gone out in the brief ``brief``; one put away
        or marked done while the brief was out stays held, so putting it back
        brings it to the next brief."""
        if not ids:
            return
        with _lock, self._connect() as conn:
            conn.execute(f"UPDATE cards SET briefed_at=?, brief=? WHERE briefed_at IS NULL AND dismissed_at IS NULL "
                         f"AND id NOT IN (SELECT card_id FROM card_done) "
                         f"AND id IN ({','.join('?' * len(ids))})", (now, brief, *ids))

    def dismiss_card(self, card_id: int, dismissed: bool, now: float, rest_until: Optional[float] = None) -> bool:
        """Swipes a card away (and marks it seen), until ``rest_until`` when
        one is given, or puts it back; whether it changed."""
        with _lock, self._connect() as conn:
            if dismissed:
                return conn.execute("UPDATE cards SET dismissed_at=?, rest_until=?, seen_at=COALESCE(seen_at, ?) "
                                    "WHERE id=? AND dismissed_at IS NULL", (now, rest_until, now, card_id)).rowcount > 0
            return conn.execute("UPDATE cards SET dismissed_at=NULL, rest_until=NULL "
                                "WHERE id=? AND dismissed_at IS NOT NULL", (card_id,)).rowcount > 0

    def rested_cards(self, now: float) -> list[dict]:
        """Cards swiped away until a time that has come, the earliest first."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cards WHERE dismissed_at IS NOT NULL AND rest_until IS NOT NULL "
                                "AND rest_until <= ? ORDER BY rest_until, id", (now,)).fetchall()
        return [dict(row) for row in rows]

    def return_card(self, card_id: int, now: float, rest_until: Optional[float]) -> bool:
        """A card swiped away comes back as new, at the top of the list;
        whether it did. Only while ``rest_until`` is still its time: one put
        back and swiped away again meanwhile keeps its new rest. Never one
        marked done meanwhile: end_rest brings that one back as it is."""
        with _lock, self._connect() as conn:
            return conn.execute("UPDATE cards SET dismissed_at=NULL, rest_until=NULL, seen_at=NULL, created_at=? "
                                "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ? "
                                "AND id NOT IN (SELECT card_id FROM card_done)",
                                (now, card_id, rest_until)).rowcount > 0

    def end_rest(self, card_id: int, rest_until: Optional[float]) -> bool:
        """A card swiped away until a time is back on the list as it was
        (for one marked done meanwhile); whether it changed. Only while
        ``rest_until`` is still its time, as return_card."""
        with _lock, self._connect() as conn:
            return conn.execute("UPDATE cards SET dismissed_at=NULL, rest_until=NULL "
                                "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ?",
                                (card_id, rest_until)).rowcount > 0

    def stay_away(self, card_id: int, rest_until: Optional[float]) -> bool:
        """A card swiped away until a time stays away for good instead (a
        whole report found out of date, which Done and Undo don't take:
        Put back still brings it back); whether it changed. Only while
        ``rest_until`` is still its time, as return_card."""
        with _lock, self._connect() as conn:
            return conn.execute("UPDATE cards SET rest_until=NULL "
                                "WHERE id=? AND dismissed_at IS NOT NULL AND rest_until IS ?",
                                (card_id, rest_until)).rowcount > 0

    def resting_items(self, now: float, rest_s: float) -> dict[int, float]:
        """Remembered items a card of was swiped away and still rests: while
        the card is away until a time (it comes back as new at that time,
        or, its chat read first, a little after: return_card, end_rest), or
        for ``rest_s`` after a Not now with no time; and when it was swiped
        away (the latest)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT item_id, MAX(dismissed_at) AS at FROM cards WHERE item_id IS NOT NULL "
                                "AND dismissed_at IS NOT NULL AND ((rest_until IS NULL AND dismissed_at >= ?) "
                                "OR rest_until IS NOT NULL) GROUP BY item_id", (now - rest_s,)).fetchall()
        return {int(row["item_id"]): float(row["at"]) for row in rows}

    def turn_cards(self, kind: Optional[str] = None) -> list[dict]:
        """Each card's id, kind and news: ``kind``'s, or every card's."""
        with self._connect() as conn:
            if kind is None:
                return [dict(row) for row in conn.execute("SELECT id, kind, news FROM cards")]
            return [dict(row) for row in conn.execute("SELECT id, kind, news FROM cards WHERE kind=?", (kind,))]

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
                (held_before, keep)).rowcount
            conn.execute("DELETE FROM card_done WHERE card_id NOT IN (SELECT id FROM cards)")
            conn.execute("DELETE FROM card_acts WHERE card_id NOT IN (SELECT id FROM cards)")
            return dropped

    def rate_card(self, card: dict, *, rating: str, reason: str, now: float) -> bool:
        """Rates ``card`` only if its rating is still the one read (another
        process may have rated it since), with its thumb signal in the same
        write; whether it did. The same thumb again (with or without a
        reason) leaves the signal as it was, so the vote fades from when it
        was first given. "Wrong time" says only the timing was wrong: no
        thumb signal, and one the card had goes."""
        counts = reason != WRONG_TIME
        counted = card["rating"] in ("up", "down") and card["reason"] != WRONG_TIME
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rated = bool(conn.execute(
                    "UPDATE cards SET rating=?, reason=?, rated_at=?, seen_at=COALESCE(seen_at, ?) "
                    "WHERE id=? AND rating=? AND reason=?",
                    (rating, reason, now, now, card["id"], card["rating"], card["reason"])).rowcount)
                if rated and counts and (rating != card["rating"] or not counted):
                    _put_signal(conn, card["id"], prefs.THUMB, at=now, useful=1.0 if rating == "up" else 0.0,
                                weight=1.0)
                elif rated and not counts and counted:
                    conn.execute("DELETE FROM signals WHERE card_id=? AND what=?", (card["id"], prefs.THUMB))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return rated

    def add_lesson(self, row: dict[str, Any], *, unless: Sequence[str] = (), limit: int = 0,
                   changes_from: Optional[str] = None) -> Optional[int]:
        """Adds a lesson; with ``limit``, only while fewer than that many in
        force match its kind, what and the ``unless`` columns; with
        ``changes_from`` (the value when none is in force), only when the
        newest in force of its kind and what has another value. All are
        checked in the same transaction, so two writers at once can't both
        add one."""
        _check_columns(row, LESSON_COLUMNS)
        _check_columns(dict.fromkeys(unless), tuple(row))
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if limit:
                match = ["kind", "what", *unless]
                count = conn.execute("SELECT COUNT(*) FROM lessons WHERE undone_at IS NULL AND "
                                     + " AND ".join(f"{column}=?" for column in match),
                                     tuple(row[column] for column in match)).fetchone()[0]
                if count >= limit:
                    conn.execute("ROLLBACK")
                    return None
            if changes_from is not None:
                newest = conn.execute("SELECT value FROM lessons WHERE undone_at IS NULL AND kind=? AND what=? "
                                      "ORDER BY id DESC LIMIT 1", (row["kind"], row["what"])).fetchone()
                current = newest["value"] if newest else changes_from
                if current == row["value"]:
                    conn.execute("ROLLBACK")
                    return None
            columns = ", ".join(row)
            lesson_id = int(conn.execute(f"INSERT INTO lessons({columns}) VALUES({', '.join('?' * len(row))})",
                                         tuple(row.values())).lastrowid)
            conn.execute("COMMIT")
        return lesson_id

    def lessons(self, kind: Optional[str] = None, what: Optional[str] = None) -> list[dict]:
        """The lessons still in force, oldest first."""
        query, args = "SELECT * FROM lessons WHERE undone_at IS NULL", []
        if kind is not None:
            query, args = query + " AND kind=?", args + [kind]
        if what is not None:
            query, args = query + " AND what=?", args + [what]
        with self._connect() as conn:
            rows = conn.execute(query + " ORDER BY id", args).fetchall()
        return [dict(row) for row in rows]

    def undo_lesson(self, lesson_id: int, now: float) -> bool:
        with _lock, self._connect() as conn:
            return bool(conn.execute("UPDATE lessons SET undone_at=? WHERE id=? AND undone_at IS NULL",
                                     (now, lesson_id)).rowcount)

    # The report's candidate list (pulse_candidates) ---------------------------

    def add_candidates(self, run_id: str, rows: Sequence[dict[str, Any]], *, now: float) -> list[int]:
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

    def finish_run(self, key: str, run: dict, rows: Sequence[dict[str, Any]], done: dict, *, now: float) -> bool:
        """Journals a run's candidates and sets ``key`` to ``done``, in one
        write and only while ``key`` still holds ``run``: a run given up on
        meanwhile journals nothing."""
        for row in rows:
            _check_columns(row, CANDIDATE_COLUMNS)
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
                try:
                    current = json.loads(found["value_json"]) if found else None
                except ValueError:
                    current = None
                if current != run:
                    conn.execute("ROLLBACK")
                    return False
                _insert_candidates(conn, run["id"], rows, now)
                conn.execute("INSERT INTO settings(key, value_json) VALUES(?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (key, json.dumps(done)))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return True

    def card_candidate(self, card_id: int) -> Optional[dict]:
        """The journaled candidate a report card came from, while the journal
        keeps it; None for one from before candidate lists, or pruned."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE card_id=? ORDER BY id DESC LIMIT 1",
                               (card_id,)).fetchone()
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
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM candidates WHERE created_at >= ? AND decision!='surfaced' "
                "ORDER BY created_at DESC, id LIMIT ?", (since, limit))]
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

    def latest_candidate_at(self) -> Optional[float]:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(created_at) FROM candidates").fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def candidate(self, candidate_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        return dict(row) if row else None

    def bring_up(self, candidate_id: int, row: dict[str, Any], since: float,
                 on_the_way: str = "") -> Optional[int]:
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
                found = conn.execute("SELECT item_id, text, created_at, card_id, "
                                     "EXISTS(SELECT 1 FROM cards WHERE cards.id=candidates.card_id) "
                                     "AS kept FROM candidates WHERE id=?", (candidate_id,)).fetchone()
                if found is None or (found["card_id"] is not None and found["kept"]):
                    conn.execute("ROLLBACK")
                    return None if found is None else int(found["card_id"])
                came_up, made = _thing_since(conn, found, since, on_the_way)
                if came_up or made is not None:
                    conn.execute("ROLLBACK")
                    return made
                card_id = int(conn.execute(f"INSERT INTO cards({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                                           tuple(row.values())).lastrowid)
                conn.execute("UPDATE candidates SET card_id=? WHERE id=?", (card_id, candidate_id))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return card_id

    def card_chat_title(self, profile: str, chat_id: str) -> str:
        """The title the newest card from this chat gave it; "" for none."""
        with self._connect() as conn:
            row = conn.execute("SELECT chat_title FROM cards WHERE profile=? AND chat_id=? AND chat_title!='' "
                               "ORDER BY id DESC LIMIT 1", (profile, chat_id)).fetchone()
        return row["chat_title"] if row else ""

    def run_candidates(self, run_id: str) -> list[dict]:
        """A run's candidates: its picks in their order, then the rest as listed."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM candidates WHERE run_id=? ORDER BY rank IS NULL, rank, id", (run_id,))]

    def candidate_runs(self, limit: int) -> list[str]:
        """The runs with candidates journaled, newest first."""
        with self._connect() as conn:
            return [row["run_id"] for row in conn.execute(
                "SELECT run_id FROM candidates GROUP BY run_id ORDER BY MAX(id) DESC LIMIT ?", (limit,))]

    def add_run(self, run_id: str, rows: Sequence[dict[str, Any]], cards: dict[int, dict[str, Any]], *,
                now: float) -> list[int]:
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
                    card_id = int(conn.execute(f"INSERT INTO cards({', '.join(card)}) "
                                               f"VALUES({', '.join('?' * len(card))})", tuple(card.values())).lastrowid)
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
                f"WHERE candidates.ref IN ({','.join('?' * len(refs))})", refs).fetchall()
        return [dict(row) for row in rows]

    def open_cards_about(self, item_ids: Sequence[int], refs: Sequence[str], kinds: Sequence[str]) -> list[dict]:
        """The cards of ``kinds`` about any of ``item_ids`` (the card's item)
        or ``refs`` (its candidate's) that are still open: not marked done,
        not put away for good (one resting with Not now comes back) and not
        rated not useful ("wrong time" only puts it off). Each with its
        candidate's ``ref`` (None for none)."""
        item_ids = list(dict.fromkeys(item_ids))
        refs = [ref for ref in dict.fromkeys(refs) if ref]
        if not (item_ids or refs) or not kinds:
            return []
        about = " OR ".join(clause for clause in (
            f"cards.item_id IN ({','.join('?' * len(item_ids))})" if item_ids else "",
            f"candidates.ref IN ({','.join('?' * len(refs))})" if refs else "") if clause)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cards.*, candidates.ref AS ref FROM cards LEFT JOIN candidates ON candidates.card_id=cards.id "
                f"WHERE ({about}) AND cards.kind IN ({','.join('?' * len(kinds))}) "
                "AND cards.id NOT IN (SELECT card_id FROM card_done) "
                "AND (cards.dismissed_at IS NULL OR cards.rest_until IS NOT NULL) "
                "AND NOT (coalesce(cards.rating, '')='down' AND coalesce(cards.reason, '')!='wrong_time')",
                (*item_ids, *refs, *kinds)).fetchall()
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
                (NOTICED, since, *topics)).fetchall()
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
                (NOTICED, *subjects, since)).fetchall()
        return [dict(row) for row in rows]

    def bump_counts(self, key: str, day: str, names: Sequence[str], keep_days: int = 14) -> None:
        """Adds one to each of ``names`` under ``day`` in the setting ``key``
        ({day: {name: n}}), in one write, keeping the newest ``keep_days`` days."""
        with _lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
                try:
                    days = json.loads(found["value_json"]) if found else {}
                except ValueError:
                    days = {}
                days = days if isinstance(days, dict) else {}
                today = days.get(day) if isinstance(days.get(day), dict) else {}
                for name in names:
                    held = today.get(name)
                    today[name] = (held if isinstance(held, int) and not isinstance(held, bool) else 0) + 1
                days[day] = today
                days = {d: days[d] for d in sorted(days)[-keep_days:]}
                conn.execute("INSERT INTO settings(key, value_json) VALUES(?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (key, json.dumps(days)))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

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
                (NOTICED, *topics, since, since, since)).fetchall()
        return [dict(row) for row in rows]

    def away_refs(self, prefix: str) -> set[str]:
        """The refs starting with ``prefix`` whose candidates made a card the
        user put away for good (dismissed with no rest) or rated not
        useful ("wrong time" only puts it off)."""
        with self._connect() as conn:
            return {row["ref"] for row in conn.execute(
                "SELECT DISTINCT candidates.ref AS ref FROM candidates JOIN cards ON cards.id=candidates.card_id "
                "WHERE substr(candidates.ref, 1, ?)=? AND ((cards.rating='down' AND cards.reason!='wrong_time') OR "
                "(cards.dismissed_at IS NOT NULL AND cards.rest_until IS NULL))", (len(prefix), prefix))}

    def journaled_refs(self, refs: Sequence[str]) -> set[str]:
        """Which of ``refs`` a candidate in the journal carries."""
        refs = [ref for ref in dict.fromkeys(refs) if ref]
        if not refs:
            return set()
        with self._connect() as conn:
            return {row["ref"] for row in conn.execute(
                f"SELECT DISTINCT ref FROM candidates WHERE ref IN ({','.join('?' * len(refs))})", refs)}

    def release_held(self, run_prefix: str, before: float) -> int:
        """Puts on the screen (level ``screen``) the cards held for the
        morning brief that runs whose id starts with ``run_prefix`` made
        before ``before`` and no brief took: a look ahead's are for that
        day's brief only. How many."""
        with _lock, self._connect() as conn:
            return conn.execute(
                "UPDATE cards SET level='screen' WHERE level='brief' AND briefed_at IS NULL AND created_at < ? "
                "AND id IN (SELECT card_id FROM candidates WHERE card_id IS NOT NULL AND substr(run_id, 1, ?)=?)",
                (before, len(run_prefix), run_prefix)).rowcount

    # What the user did with cards (pulse_prefs) ------------------------------

    def signals(self, since: float = 0.0) -> list[dict]:
        """The signals from ``since`` on, oldest first."""
        with self._connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM signals WHERE at >= ? ORDER BY at, card_id, what",
                                                      (since,))]

    def learned(self, now: float) -> prefs.Learned:
        """What the signals add up to at ``now`` (pulse_prefs.learn), without
        what the resets in force forgot, fitted again only once either
        changes or LEARNED_FOR_S goes by: the tick asks every half minute
        while a follow-up waits to go out."""
        since = now - prefs.KEEP_S
        with self._connect() as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM signals WHERE at >= ? ORDER BY at, card_id, what",
                                                      (since,))]
            resets = tuple((row["kind"], row["value"], float(row["created_at"])) for row in conn.execute(
                "SELECT kind, value, created_at FROM lessons WHERE what=? AND undone_at IS NULL ORDER BY id",
                (RESET,)))
        if not rows and not resets:
            # Nothing to fit and nothing to keep. A host that never turned
            # Pulse on reads through a scratch store with a path of its
            # own, which would leave the cache an entry heavier per read.
            return prefs.learn(rows, now, resets)
        # From the rows just read, not read again: the fit and what the
        # cache says it was fitted from are then the same signals.
        totals = (len(rows), sum(row["at"] or 0 for row in rows), sum(row["useful"] or 0 for row in rows),
                  sum(row["weight"] or 0 for row in rows))
        kept = _learned.get(str(self.path))
        if kept is not None and kept[0] == (totals, resets) and 0 <= now - kept[1] < LEARNED_FOR_S:
            return kept[2]
        fitted = prefs.learn(rows, now, resets)
        _learned[str(self.path)] = ((totals, resets), now, fitted)
        return fitted

    def prune_signals(self, before: float) -> int:
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM signals WHERE at < ?", (before,)).rowcount

    def prune_candidates(self, before: float) -> int:
        """Drops the candidates journaled before ``before``; how many went."""
        with _lock, self._connect() as conn:
            return conn.execute("DELETE FROM candidates WHERE created_at < ?", (before,)).rowcount

    def item_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT kind, COUNT(*) AS n FROM items WHERE status='open' AND superseded_at IS NULL "
                                "GROUP BY kind").fetchall()
        return {row["kind"]: row["n"] for row in rows}


class _Closing:
    """A connection that closes when its ``with`` block ends (sqlite3's own
    context manager only commits)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *exc: Any) -> None:
        self._conn.close()


def open_store(home: Path) -> PulseStore:
    return PulseStore(Path(home) / DB_NAME)


def in_flight_attempts(path: Path, busy_timeout_s: float = 1.0) -> list[tuple[str, float, str]]:
    """Each attempt in flight as (home chat, when it was made, detail):
    read-only, without the schema setup opening the store does, as Pulse's
    tool hook asks this for every call in every chat."""
    marks = ",".join("?" * len(IN_FLIGHT))
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=busy_timeout_s)
    try:
        rows = conn.execute(f"SELECT session_key, created_at, detail FROM attempts WHERE state IN ({marks})",
                            IN_FLIGHT).fetchall()
    finally:
        conn.close()
    return [(key or "", float(made or 0.0), detail or "") for key, made, detail in rows]
