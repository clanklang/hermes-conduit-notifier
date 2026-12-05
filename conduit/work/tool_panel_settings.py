"""Manage Work panel settings."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

from . import work_broker, work_models, work_store
from .work_approvals import approval_mode, end_bypasses, workstream_approvals


def app_settings(runtime: ModuleType, home: Path) -> dict:
    """The bot's work settings as Edit Bot > Work shows them: ``policy``
    (off, strict, lookups or open; ``policies`` lists them, so an app
    offers only what this plugin takes), ``quick_steps`` (how many steps a
    lookups turn does in the Bot Chat; ``quick_steps_choices`` lists what
    this plugin takes), ``coordination`` (off, ask or auto;
    ``coordinations``), ``max_running`` (with ``max_running_limit``),
    ``after_restart`` (continue or ask), ``workstream_approvals`` (chats,
    ask or off), the bot's own approval mode in Hermes (``chat_approvals``),
    ``workstream_model``, the model new workstreams start on (None: the
    bot's own; only ``reasoning_effort``: the bot's model at that level),
    and ``unavailable``, why workstreams can't run on this
    Hermes, or ''."""
    home = Path(home)
    store = work_store.Store(home)
    return {
        "ok": True,
        "policy": runtime.policy(home),
        "policies": list(work_store.POLICIES),
        "max_running": store.max_running(),
        "max_running_limit": work_store.MAX_RUNNING_LIMIT,
        "after_restart": store.after_restart(),
        "workstream_approvals": workstream_approvals(home),
        "chat_approvals": approval_mode(home),
        "workstream_model": store.workstream_model() or None,
        "coordination": store.coordination(),
        "coordinations": list(work_store.COORDINATION),
        "quick_steps": store.quick_steps(),
        "quick_steps_choices": list(work_store.QUICK_STEPS),
        "unavailable": work_broker.unavailable_reason() or "",
    }


def app_set_settings(runtime: ModuleType, home: Path, body: dict | None) -> dict:
    """The user's change from Edit Bot > Work: any of ``policy``,
    ``quick_steps``, ``coordination``, ``max_running``, ``after_restart``,
    ``workstream_approvals`` and ``workstream_model`` (null for the bot's own), each
    checked before any is kept. Turning workstreams off stops nothing that
    is running. The answer is the settings as they are now."""
    home = Path(home)
    body = body if isinstance(body, dict) else {}
    known = (
        "policy",
        "max_running",
        "after_restart",
        "workstream_approvals",
        "workstream_model",
        "coordination",
        "quick_steps",
    )
    if not any(key in body for key in known):
        return {"ok": False, "error": "missing", "note": f"Send one of {', '.join(known)}."}
    choices = {
        "policy": work_store.POLICIES,
        "after_restart": work_store.AFTER_RESTART,
        "workstream_approvals": work_store.WORKSTREAM_APPROVALS,
        "coordination": work_store.COORDINATION,
    }
    for key, allowed in choices.items():
        if key in body and body[key] not in allowed:
            return {
                "ok": False,
                "error": "invalid",
                "note": f"{key} is one of {', '.join(allowed)}.",
            }
    running = body.get("max_running")
    if "max_running" in body and (
        isinstance(running, bool)
        or not isinstance(running, int)
        or not 1 <= running <= work_store.MAX_RUNNING_LIMIT
    ):
        return {
            "ok": False,
            "error": "invalid",
            "note": f"max_running is a whole number from 1 to {work_store.MAX_RUNNING_LIMIT}.",
        }
    steps = body.get("quick_steps")
    if "quick_steps" in body and (
        isinstance(steps, bool) or not isinstance(steps, int) or steps not in work_store.QUICK_STEPS
    ):
        return {
            "ok": False,
            "error": "invalid",
            "note": f"quick_steps is one of {', '.join(str(n) for n in work_store.QUICK_STEPS)}.",
        }
    picked = body.get("workstream_model")
    if "workstream_model" in body and picked is not None and not _model_pick_ok(picked):
        return {
            "ok": False,
            "error": "invalid",
            "note": (
                'workstream_model is null (the bot\'s own), {"model", "provider"?, '
                '"reasoning_effort"?} or {"reasoning_effort"} (the bot\'s model at that level; '
                "one of " + ", ".join(work_models.REASONING) + "), each a line of up to "
                f"{work_store.WORKSTREAM_MODEL_MAX_CHARS} characters."
            ),
        }
    store = work_store.Store(home)
    if "policy" in body:
        store.set_policy(body["policy"])
        runtime._policy_cache.pop(str(home), None)
    if "max_running" in body:
        assert isinstance(running, int)
        store.set_max_running(running)
    if "after_restart" in body:
        store.set_after_restart(body["after_restart"])
    if "workstream_approvals" in body:
        store.set_workstream_approvals(body["workstream_approvals"])
        end_bypasses(home)
    if "workstream_model" in body:
        # New workstreams only: a running one keeps the model it started on.
        store.set_workstream_model(picked)
    if "coordination" in body:
        store.set_coordination(body["coordination"])
    if "quick_steps" in body:
        assert isinstance(steps, int)
        store.set_quick_steps(steps)
        runtime._quick_steps_cache.pop(str(home), None)
    return app_settings(runtime, home)


def _model_pick_ok(picked: Any) -> bool:
    return work_store.model_pick_ok(picked)
