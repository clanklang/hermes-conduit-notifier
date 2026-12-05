"""Read and validate workstream settings for one profile."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from .work_models import REASONING

if TYPE_CHECKING:
    from .work_store import Store

# What a Bot Chat may do itself (designs/bot-mode-coordinator C.4; work_tool
# has the rules): "off" is a Bot Chat without workstreams; "strict" ("Only
# Coordinates") keeps its own tools and what shows or asks the user; "lookups"
# ("Quick Things Here") also runs any tool for a few steps a turn; "open"
# ("Everything Here") runs everything itself, workstreams included. Lookups
# keeps its stored name, which Conduit and the CLI already send, though it
# no longer means read-only (Eric 2026-11-08, notifier issue 619).
POLICIES = ("off", "strict", "lookups", "open")
# On for every bot until the user turns it off (C.4, M3). Lookups (Eric
# 2026-11-03): a quick ask answered in the Bot Chat beats a workstream
# started for it; strict and open stay choices in Edit Bot > Work.
DEFAULT_POLICY = "lookups"
# Four at once (Eric 2026-11-10, raised from 2 after six ran cleanly in the
# two-hour coordination run); a bot with a saved number keeps it.
DEFAULT_MAX_RUNNING = 4
QUICK_STEPS = (5, 10, 20)
AFTER_RESTART = ("continue", "ask")
DEFAULT_AFTER_RESTART = "continue"
# What counts as the user's go-ahead in the bot's workstreams (C.11, M3):
# "chats" follows the bot's approval mode in Hermes, "ask" holds them to the
# user's own words whatever Hermes does, "off" lets them run without asking.
WORKSTREAM_APPROVALS = ("chats", "ask", "off")
# How independently the Bot Chat keeps its workstreams working together in
# the turns it starts itself (work_coord; Eric 2026-11-10): "off" is a Bot
# Chat that only passes reports on, "ask" asks the user before it starts,
# stops or redirects work, "auto" does those on its own.
COORDINATION = ("off", "ask", "auto")
DEFAULT_COORDINATION = "ask"
DEFAULT_WORKSTREAM_APPROVALS = "chats"
# Hermes' session.create takes the same keys.
WORKSTREAM_MODEL_KEYS = ("model", "provider", "reasoning_effort")
WORKSTREAM_MODEL_MAX_CHARS = 200


def model_pick_ok(picked: Any) -> bool:
    """A Workstream Model pick both the settings route and the CLI keep: a
    dict of WORKSTREAM_MODEL_KEYS with a model, or with only a reasoning
    level (the Bot Chat's model at a level of its own; Hermes' session.create
    takes the level alone), each value one short line."""
    if not isinstance(picked, dict) or set(picked) - set(WORKSTREAM_MODEL_KEYS):
        return False
    if not _filled(picked.get("model")) and (
        _filled(picked.get("provider")) or not _filled(picked.get("reasoning_effort"))
    ):
        return False
    effort = picked.get("reasoning_effort")
    if _filled(effort) and effort.strip().lower() not in REASONING:
        return False
    return all(
        value is None
        or (
            isinstance(value, str)
            and len(value) <= WORKSTREAM_MODEL_MAX_CHARS
            and value.isprintable()
        )
        for value in picked.values()
    )


MAX_RUNNING_LIMIT = 6


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _model_kept(value: Any) -> bool:
    """A kept Workstream Model: a model, or a reasoning level on the Bot Chat's."""
    return isinstance(value, dict) and (
        _filled(value.get("model")) or _filled(value.get("reasoning_effort"))
    )


def policy(self: Store) -> str:
    value = self.get_meta("policy", DEFAULT_POLICY)
    # A value this version doesn't know holds the Bot Chat to strict.
    return value if value in POLICIES else "strict"


def set_policy(self: Store, policy: str) -> None:
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {', '.join(POLICIES)}")
    self.set_meta("policy", policy)


def max_running(self: Store) -> int:
    try:
        value = int(self.get_meta("max_running", str(DEFAULT_MAX_RUNNING)))
    except ValueError:
        return DEFAULT_MAX_RUNNING
    return min(max(value, 1), MAX_RUNNING_LIMIT)


def set_max_running(self: Store, value: int) -> None:
    self.set_meta("max_running", str(min(max(int(value), 1), MAX_RUNNING_LIMIT)))


def quick_steps(self: Store) -> int:
    try:
        value = int(self.get_meta("quick_steps", str(QUICK_STEPS[0])))
    except ValueError:
        return QUICK_STEPS[0]
    return value if value in QUICK_STEPS else QUICK_STEPS[0]


def set_quick_steps(self: Store, value: int) -> None:
    if value not in QUICK_STEPS:
        raise ValueError(f"quick_steps must be one of {', '.join(str(n) for n in QUICK_STEPS)}")
    self.set_meta("quick_steps", str(value))


def after_restart(self: Store) -> str:
    value = self.get_meta("after_restart", DEFAULT_AFTER_RESTART)
    return value if value in AFTER_RESTART else DEFAULT_AFTER_RESTART


def set_after_restart(self: Store, value: str) -> None:
    if value not in AFTER_RESTART:
        raise ValueError(f"after_restart must be one of {', '.join(AFTER_RESTART)}")
    self.set_meta("after_restart", value)


def workstream_approvals(self: Store) -> str:
    value = self.get_meta("workstream_approvals", DEFAULT_WORKSTREAM_APPROVALS)
    return value if value in WORKSTREAM_APPROVALS else DEFAULT_WORKSTREAM_APPROVALS


def set_workstream_approvals(self: Store, value: str) -> None:
    if value not in WORKSTREAM_APPROVALS:
        raise ValueError(f"workstream_approvals must be one of {', '.join(WORKSTREAM_APPROVALS)}")
    self.set_meta("workstream_approvals", value)


def coordination(self: Store) -> str:
    value = self.get_meta("coordination", DEFAULT_COORDINATION)
    return value if value in COORDINATION else DEFAULT_COORDINATION


def set_coordination(self: Store, value: str) -> None:
    if value not in COORDINATION:
        raise ValueError(f"unknown coordination {value}")
    self.set_meta("coordination", value)


def workstream_model(self: Store) -> dict:
    """The model new workstreams start on (``model``, and ``provider``
    and ``reasoning_effort`` when picked), ``reasoning_effort`` alone for
    the Bot Chat's model at that level, or {} for the bot's own, the one
    its Bot Chat uses."""
    try:
        value = json.loads(self.get_meta("workstream_model", "") or "{}")
    except ValueError:
        return {}
    if not _model_kept(value):
        return {}
    return {
        key: value[key].strip()
        for key in WORKSTREAM_MODEL_KEYS
        if isinstance(value.get(key), str) and value[key].strip()
    }


def set_workstream_model(self: Store, value: dict | None) -> None:
    """``value`` with a ``model`` or a ``reasoning_effort`` (model_pick_ok),
    or None for the bot's own."""
    if value is not None and not model_pick_ok(value):
        raise ValueError(
            "workstream_model needs a model or a reasoning level, each value one short line"
        )
    kept = {
        key: str(value[key]).strip()
        for key in WORKSTREAM_MODEL_KEYS
        if isinstance(value, dict) and isinstance(value.get(key), str) and value[key].strip()
    }
    if kept.get("reasoning_effort"):
        # Kept as Hermes spells its levels, whatever case it came in.
        kept["reasoning_effort"] = kept["reasoning_effort"].lower()
    self.set_meta("workstream_model", json.dumps(kept if _model_kept(kept) else {}))
