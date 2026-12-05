"""The registry of a bot's work (Bot workstreams, designs/bot-mode-coordinator).

Each bot coordinates its own work: the sessions its Bot Chat started, the asks
it sent other bots and the asks other bots sent it. One SQLite file per
profile, ``<profile home>/conduit/workstreams.db``, holds them. Only this
plugin writes it, from that profile's copy (its tools and hooks) and from the
launch profile's (the dashboard routes), so every write is a transaction and
nothing relies on a lock in one copy's memory.

Hermes keeps the sessions themselves; a row only says whose work a session
is, what it was asked to do and how it went. The model names work by ref (W1, W2 for workstreams, A1, A2 for asks), and a ref
is looked up in this bot's own file only.

Three tables beside ``work``: ``steps`` journals every tool call a workstream
starts and ends (what a restart reads to tell safe work from uncertain work),
``outbox`` keeps every turn the broker sends until Hermes takes it, and
``meta`` the bot's settings and ref counters.

Two more for coordination (work_coord): ``events`` is the ledger of what
happened in each workstream, each row with who said it and where it was read
from, and ``proposals`` what the Bot Chat asked the user and what they
answered.
"""

from __future__ import annotations

import builtins
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import (
    store_activity,
    store_ledger,
    store_queries,
    store_records,
    store_schema,
    store_settings,
)
from .store_records import (
    _FROM_CALL,
    _JSON_FIELDS,
    _RUNNING,
    GOAL_CHARS,
    KINDS,
    RESULT_CHARS,
    STATUSES,
    TITLE_CHARS,
    Work,
    _clip,
    _work,
)
from .store_schema import (
    _SCHEMA,
    _add_columns,
)
from .work_models import REASONING as REASONING

ACTIVE = store_records.ACTIVE
AFTER_RESTART = store_settings.AFTER_RESTART
CALL_VIA = store_records.CALL_VIA
COORDINATION = store_settings.COORDINATION
DEFAULT_AFTER_RESTART = store_settings.DEFAULT_AFTER_RESTART
DEFAULT_COORDINATION = store_settings.DEFAULT_COORDINATION
DEFAULT_MAX_RUNNING = store_settings.DEFAULT_MAX_RUNNING
DEFAULT_POLICY = store_settings.DEFAULT_POLICY
DEFAULT_WORKSTREAM_APPROVALS = store_settings.DEFAULT_WORKSTREAM_APPROVALS
EVENTS_KEEP_S = store_ledger.EVENTS_KEEP_S
EVENT_CHARS = store_ledger.EVENT_CHARS
MAX_RUNNING_LIMIT = store_settings.MAX_RUNNING_LIMIT
POLICIES = store_settings.POLICIES
QUICK_STEPS = store_settings.QUICK_STEPS
REF = store_records.REF
SCHEMA_VERSION = store_schema.SCHEMA_VERSION
STEP_SUMMARY_CHARS = store_records.STEP_SUMMARY_CHARS
WORKSTREAM_APPROVALS = store_settings.WORKSTREAM_APPROVALS
WORKSTREAM_MODEL_KEYS = store_settings.WORKSTREAM_MODEL_KEYS
WORKSTREAM_MODEL_MAX_CHARS = store_settings.WORKSTREAM_MODEL_MAX_CHARS
host_stamp = store_activity.host_stamp
model_pick_ok = store_settings.model_pick_ok
normalize_ref = store_records.normalize_ref
proposal_choices = store_ledger.proposal_choices
proposal_refs = store_ledger.proposal_refs

DIRECTORY = "conduit"
FILE_NAME = "workstreams.db"


def path_for(home: Path) -> Path:
    return Path(home) / DIRECTORY / FILE_NAME


def exists(home: Path) -> bool:
    return path_for(home).is_file()


class Store:
    """One bot's registry. Cheap to make: each call opens its own connection,
    so a Store can be shared between threads and profile copies."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.path = path_for(self.home)

    @contextmanager
    def _db(self, write: bool = True) -> Generator[sqlite3.Connection]:
        """A transaction: a write takes the lock up front; a read (the hooks
        read on every tool call) never waits on one under WAL."""
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=10000")
            if write:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(_SCHEMA)
            else:
                con.execute("PRAGMA query_only=1")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN DEFERRED")
            try:
                if write:
                    _add_columns(con)  # under the write lock: two first writers can't both add it
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            con.close()

    def get_meta(self, key: str, default: str = "") -> str:
        if not self.path.is_file():
            return default
        with self._db(write=False) as con:
            row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def meta_keys(self, prefix: str) -> builtins.list[str]:
        """The keys that start with ``prefix`` and hold a value."""
        if not self.path.is_file():
            return []
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._db(write=False) as con:
            rows = con.execute(
                "SELECT key FROM meta WHERE key LIKE ? ESCAPE '\\' AND value != ''",
                (escaped + "%",),
            ).fetchall()
        return [row["key"] for row in rows]

    def set_meta(self, key: str, value: str) -> None:
        with self._db() as con:
            con.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                (key, value, value),
            )

    policy = store_settings.policy
    set_policy = store_settings.set_policy
    max_running = store_settings.max_running
    set_max_running = store_settings.set_max_running
    quick_steps = store_settings.quick_steps
    set_quick_steps = store_settings.set_quick_steps
    after_restart = store_settings.after_restart
    set_after_restart = store_settings.set_after_restart
    workstream_approvals = store_settings.workstream_approvals
    set_workstream_approvals = store_settings.set_workstream_approvals
    coordination = store_settings.coordination
    set_coordination = store_settings.set_coordination
    workstream_model = store_settings.workstream_model
    set_workstream_model = store_settings.set_workstream_model

    def add(
        self,
        kind: str,
        *,
        title: str,
        goal: str = "",
        coordinator: str = "",
        requested_by: dict | None = None,
        executor: dict | None = None,
        reply_to: dict | None = None,
        ask_id: str = "",
        cwd: str = "",
        repo: str = "",
        status: str = "starting",
        running_limit: int | None = None,
        session_id: str = "",
    ) -> Work | None:
        """A new row under the next ref of its kind, with a fresh idempotency
        key for the session it will start (Hermes answers a repeated create
        under it with the same session; a new start is a new row and key).
        With ``running_limit``, None instead when that many
        workstreams are running already, counted in the same transaction.
        With ``session_id``, the row has it from the start, and a row that
        already has it answers instead (one row per session)."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind}")
        if status not in STATUSES:
            raise ValueError(f"unknown status {status}")
        letter = "W" if kind == "workstream" else "A"
        now = time.time()
        with self._db() as con:
            if session_id:
                kept = con.execute(
                    "SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
                    "ORDER BY created_at LIMIT 1",
                    (session_id,),
                ).fetchone()
                if kept is not None:
                    return _work(kept)
            if running_limit is not None:
                running = con.execute(
                    f"SELECT COUNT(*) AS n FROM work WHERE {_RUNNING}"
                ).fetchone()["n"]
                if running >= running_limit:
                    return None
            counter = f"next_{letter}"
            row = con.execute("SELECT value FROM meta WHERE key = ?", (counter,)).fetchone()
            number = int(row["value"]) if row else 1
            con.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                (counter, str(number + 1), str(number + 1)),
            )
            work = Work(
                ref=f"{letter}{number}",
                kind=kind,
                status=status,
                title=_clip(title, TITLE_CHARS),
                goal=_clip(goal, GOAL_CHARS),
                coordinator=coordinator,
                requested_by=requested_by or {},
                executor=executor or {},
                reply_to=reply_to or {},
                ask_id=ask_id,
                idempotency_key=f"conduit-work-{uuid.uuid4().hex}",
                cwd=cwd,
                repo=repo,
                created_at=now,
                updated_at=now,
                seen_at=now,
                session_id=session_id,
            )
            con.execute(
                "INSERT INTO work (ref, kind, session_id, coordinator, requested_by, executor, reply_to, ask_id, "
                "idempotency_key, title, goal, status, last_result, error, cwd, repo, created_at, updated_at, "
                "seen_at, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    work.ref,
                    work.kind,
                    work.session_id,
                    work.coordinator,
                    json.dumps(work.requested_by),
                    json.dumps(work.executor),
                    json.dumps(work.reply_to),
                    work.ask_id,
                    work.idempotency_key,
                    work.title,
                    work.goal,
                    work.status,
                    "",
                    "",
                    work.cwd,
                    work.repo,
                    now,
                    now,
                    now,
                    0.0,
                ),
            )
        return work

    get = store_queries.get
    by_session = store_queries.by_session
    session_lookup = store_queries.session_lookup
    titles = store_queries.titles
    list = store_queries.list_work
    resolved = store_queries.resolved
    session_ids = store_queries.session_ids
    count = store_queries.count
    by_ask = store_queries.by_ask
    asks_since = store_queries.asks_since
    running_count = store_queries.running_count

    def reopen(self, ref: str, *, running_limit: int, if_open: bool = False) -> bool:
        """An idle workstream back to running, if the bot has a slot for it,
        counted in the same transaction (as ``add`` does). ``if_open``: not
        one that's been closed (a send reopens it; recovery doesn't)."""
        with self._db() as con:
            # A call's job holds no slot, so the limit never keeps it waiting.
            mine = con.execute(f"SELECT {_FROM_CALL} FROM work WHERE ref = ?", (ref,)).fetchone()
            running = con.execute(
                f"SELECT COUNT(*) FROM work WHERE {_RUNNING} AND ref != ?", (ref,)
            ).fetchone()[0]
            if running >= running_limit and not (mine and mine[0]):
                return False
            changed = con.execute(
                "UPDATE work SET status = 'running', closed_at = 0, resolved_by = '', error = '', "
                "updated_at = ? "
                "WHERE ref = ?" + (" AND closed_at = 0" if if_open else ""),
                (time.time(), ref),
            ).rowcount
        return bool(changed)

    def update(
        self, ref: str, *, only_if: tuple[str, ...] | None = None, **fields: Any
    ) -> Work | None:
        """Sets fields on a row and stamps it changed (unless only ``seen_at``
        or ``progress`` moves). Unknown fields raise. With ``only_if``, only while the row's
        status is one of those (a turn's end may have settled it meanwhile).
        The row as written, or None when nothing was (no row, or not in
        those states)."""
        allowed = {
            "session_id",
            "status",
            "last_result",
            "error",
            "title",
            "goal",
            "cwd",
            "repo",
            "seen_at",
            "closed_at",
            "turn_at",
            "pinned_at",
            "resolved_by",
            "reopened_at",
            "left_alone_at",
            "host",
            *_JSON_FIELDS,
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown fields {sorted(unknown)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"unknown status {fields['status']}")
        if "last_result" in fields:
            fields["last_result"] = _clip(fields["last_result"], RESULT_CHARS)
        if "title" in fields:
            fields["title"] = _clip(fields["title"], TITLE_CHARS)
        values = {
            key: (json.dumps(value) if key in _JSON_FIELDS else value)
            for key, value in fields.items()
        }
        # Seen marks, a worker's checklist and the user's pin aren't changes
        # the coordinator's "new since your last turn" is about, nor is which process runs it.
        if set(fields) - {"seen_at", "progress", "turn_at", "pinned_at", "left_alone_at", "host"}:
            values["updated_at"] = time.time()
        if not values:
            return self.get(ref)
        with self._db() as con:
            where, args = "ref = ?", [ref]
            if only_if is not None:
                where += f" AND status IN ({', '.join('?' for _ in only_if)})"
                args.extend(only_if)
            changed = con.execute(
                f"UPDATE work SET {', '.join(f'{key} = ?' for key in values)} WHERE {where}",
                (*values.values(), *args),
            ).rowcount
            row = (
                con.execute("SELECT * FROM work WHERE ref = ?", (ref,)).fetchone()
                if changed
                else None
            )
        return _work(row) if row else None

    def mark_seen(self, refs: builtins.list[str]) -> None:
        if not refs or not self.path.is_file():
            return
        now = time.time()
        with self._db() as con:
            con.executemany(
                "UPDATE work SET seen_at = ? WHERE ref = ?", [(now, ref) for ref in refs]
            )

    def interrupt_running(
        self,
        live_session_ids: set[str],
        *,
        before: float | None = None,
        hosted_elsewhere: Callable[[str], bool] | None = None,
    ) -> builtins.list[str]:
        """Rows that say they're running on a session this process doesn't
        have live: a restart stopped them. Marked interrupted (never
        continued here: that's the restart sweep's call), their refs back.
        With ``before``, only rows made before then (when the live set was
        read), so a start made since isn't caught. With ``hosted_elsewhere``,
        a row whose ``host`` it says is another live process is left alone:
        that process runs it, and no restart stopped it (notifier#744)."""
        if not self.path.is_file():
            return []
        with self._db() as con:
            rows = con.execute(
                "SELECT ref, session_id, host FROM work WHERE kind = 'workstream' AND closed_at = 0 "
                "AND status IN ('starting', 'running', 'needs_you') AND created_at < ?",
                (before if before is not None else float("inf"),),
            ).fetchall()
            stopped = [
                row["ref"]
                for row in rows
                if row["session_id"] not in live_session_ids
                and not (hosted_elsewhere is not None and hosted_elsewhere(row["host"]))
            ]
            now = time.time()
            con.executemany(
                "UPDATE work SET status = 'interrupted', updated_at = ? WHERE ref = ?",
                [(now, ref) for ref in stopped],
            )
        return stopped

    def _read(self, query: str, args: tuple = ()) -> builtins.list[dict]:
        """A read that finds nothing in a registry written before its table
        or column was added (the next write adds them)."""
        if not self.path.is_file():
            return []
        try:
            with self._db(write=False) as con:
                return [dict(row) for row in con.execute(query, args).fetchall()]
        except sqlite3.OperationalError:
            return []

    step_started = store_activity.step_started
    step_ended = store_activity.step_ended
    close_open_steps = store_activity.close_open_steps
    steps = store_activity.steps
    unsettled_steps = store_activity.unsettled_steps
    outbox_add = store_activity.outbox_add
    outbox_delivered = store_activity.outbox_delivered
    outbox_undelivered = store_activity.outbox_undelivered
    outbox_states = store_activity.outbox_states
    outbox_states_of = store_activity.outbox_states_of
    outbox_refs_of = store_activity.outbox_refs_of
    outbox_texts_of = store_activity.outbox_texts_of
    outbox_count_since = store_activity.outbox_count_since
    own_sends_since = store_activity.own_sends_since
    outbox_done = store_activity.outbox_done
    outbox_drop = store_activity.outbox_drop
    outbox_rows = store_activity.outbox_rows
    outbox_pending = store_activity.outbox_pending

    event_add = store_ledger.event_add
    event_by_key = store_ledger.event_by_key
    events = store_ledger.events
    ledger = store_ledger.ledger
    sends_since = store_ledger.sends_since
    proposal_add = store_ledger.proposal_add
    proposal_reword = store_ledger.proposal_reword
    proposal = store_ledger.proposal
    proposal_about = store_ledger.proposal_about
    proposal_answer = store_ledger.proposal_answer
    proposals = store_ledger.proposals
    proposals_answered = store_ledger.proposals_answered
    proposals_open = store_ledger.proposals_open
    proposals_withdraw = store_ledger.proposals_withdraw
