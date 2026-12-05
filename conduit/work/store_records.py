"""Work rows and their normalization at the registry boundary."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

KINDS = ("workstream", "ask_out", "ask_in")
# "needs_you": waiting on an approval or a question from the user;
# "waiting": an ask_out whose answer hasn't come; "ready": finished with
# something for the user to look at (a draft, a diff); "interrupted": a
# restart stopped it mid-turn.
STATUSES = (
    "starting",
    "running",
    "needs_you",
    "waiting",
    "ready",
    "done",
    "failed",
    "stopped",
    "interrupted",
)
# "ready" stays active: it waits on the user to look, until it's closed.
ACTIVE = ("starting", "running", "needs_you", "waiting", "ready")
RESULT_CHARS = 2000
TITLE_CHARS = 80
GOAL_CHARS = 2000
STEP_SUMMARY_CHARS = 200
REF = re.compile(r"^([WA])(\d{1,6})$")

_JSON_FIELDS = ("requested_by", "executor", "reply_to", "progress")

CALL_VIA = ("phone", "watch")
_FROM_CALL = "COALESCE(json_extract(requested_by, '$.by'), '') IN ('phone', 'watch')"
# A workstream at work, a call's job's too: closed or not, its session is still at it.
_AT_WORK = "kind = 'workstream' AND status IN ('starting', 'running', 'needs_you')"
# A workstream holding one of its bot's running slots (a call's job holds none).
_RUNNING = f"{_AT_WORK} AND NOT ({_FROM_CALL})"


@dataclass
class Work:
    ref: str
    kind: str
    status: str
    title: str = ""
    goal: str = ""
    session_id: str = ""
    coordinator: str = ""
    requested_by: dict = field(default_factory=dict)
    executor: dict = field(default_factory=dict)
    reply_to: dict = field(default_factory=dict)
    ask_id: str = ""
    idempotency_key: str = ""
    last_result: str = ""
    error: str = ""
    cwd: str = ""
    repo: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    seen_at: float = 0.0
    closed_at: float = 0.0
    # The worker's own checklist (work_progress): {"steps": [{"step", "state"}],
    # "ready": bool}.
    progress: dict = field(default_factory=dict)
    # When the workstream's latest turn started: a restart reads the steps
    # since then as the turn it stopped.
    turn_at: float = 0.0
    pinned_at: float = 0.0
    # Who resolved it (closed it): "user" from the Work panel, "bot" with
    # work_close; empty while it's open.
    resolved_by: str = ""
    reopened_at: float = 0.0
    # The user kept the Bot Chat out of it, "Keep {bot} out of this" (0: not): the Bot Chat sends it nothing
    # and doesn't stop it in a turn the user didn't start.
    left_alone_at: float = 0.0
    # The Hermes process that ran its latest turn ("pid:start time",
    # host_stamp): only that process, or one after it, may take it for
    # stopped by a restart (notifier#744). Empty: not known.
    host: str = ""

    @property
    def active(self) -> bool:
        return self.status in ACTIVE and not self.closed_at

    @property
    def changed_since_seen(self) -> bool:
        return self.updated_at > self.seen_at


def normalize_ref(value: Any) -> str:
    """ "w3", " W3 " -> "W3"; anything else -> ""."""
    if not isinstance(value, str):
        return ""
    text = value.strip().upper()
    return text if REF.match(text) else ""


def _work(row: sqlite3.Row) -> Work:
    data = dict(row)
    for key in _JSON_FIELDS:
        try:
            value = json.loads(data.get(key) or "{}")
        except ValueError:
            value = {}
        data[key] = value if isinstance(value, dict) else {}
    return Work(**data)


def _clip(value: Any, limit: int) -> str:
    text = (
        " ".join(value.split())
        if isinstance(value, str) and limit <= TITLE_CHARS
        else (value.strip() if isinstance(value, str) else "")
    )
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
