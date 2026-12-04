"""Hermes plugin registration wiring for Conduit push notifications."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import lifecycle, paths

logger = logging.getLogger(__name__)

PREDICT_TASK = "conduit_predict"
PREDICT_TASK_NAME = "Conduit predictions"
PREDICT_TASK_DESCRIPTION = (
    "Suggested replies and draft guesses in Conduit, when Predictive uses the fast "
    "model. Unset, the chat's own model answers."
)


def register_predict_task(ctx: Any) -> None:
    try:
        ctx.register_auxiliary_task(
            PREDICT_TASK,
            display_name=PREDICT_TASK_NAME,
            description=PREDICT_TASK_DESCRIPTION,
        )
    except Exception:
        logger.debug("conduit_push: no auxiliary task for predictions", exc_info=True)


def point_profiles_here(runtime: Any) -> None:
    try:
        from hermes_constants import get_default_hermes_root  # ty: ignore[import-not-found]

        root = Path(get_default_hermes_root())
        if Path(runtime.get_hermes_home()).resolve() != root.resolve():
            return
    except Exception:
        return
    runtime.profile_copies.sweep_quietly(root, paths.plugin_root())
    try:
        runtime.bot_chat_adopt.start(root)
    except Exception:
        logger.warning("conduit_push: Bot Chat move sweep didn't start", exc_info=True)


def _register_optional_hook(ctx: Any, name: str, hook: Any, warning: str) -> bool:
    try:
        ctx.register_hook(name, hook)
    except Exception:
        logger.warning(warning, exc_info=True)
        return False
    return True


def _register_tools(ctx: Any, runtime: Any) -> None:
    is_child = runtime._is_child
    profile = runtime._current_profile
    runtime.call_tool.register(
        ctx,
        is_child=is_child,
        skill_path=paths.skill_path(runtime.call_tool.SKILL_NAME),
    )
    runtime.call_watches.register(ctx, is_child=is_child)
    runtime.settings_tool.register(ctx, is_child=is_child)
    runtime.present_tool.register(ctx, is_child=is_child, profile=profile)
    runtime.show_tool.register(
        ctx,
        is_child=is_child,
        is_room=runtime._is_room_turn,
        room_board=runtime._save_room_board,
        desktop_board=runtime._save_desktop_board,
        line_board=runtime._keep_line_board,
        keep_diff=runtime._keep_diff,
        reviews=runtime._ReviewHost(),
        skill_path=paths.skill_path(runtime.show_tool.SKILL_NAME),
    )
    runtime.notify_tool.register(ctx, is_child=is_child)
    runtime.health_tool.register(
        ctx,
        is_child=is_child,
        skill_path=paths.skill_path(runtime.health_tool.SKILL_NAME),
    )
    runtime.inbox_tool.register(ctx, is_child=is_child)
    runtime.chat_done_tool.register(ctx, is_child=is_child)
    runtime.pulse_asks.register(ctx, is_child=is_child)
    runtime.reactions.register(ctx, is_child=is_child)
    runtime.location_tool.register(
        ctx,
        is_child=is_child,
        profile=profile,
        skill_path=paths.skill_path(runtime.location_tool.SKILL_NAME),
    )
    runtime.pc_control_tool.register(ctx, is_child=is_child, profile=profile)
    runtime.maps_tool.register(ctx, is_child=is_child, profile=profile)
    runtime.phone_tool.register(
        ctx,
        is_child=is_child,
        profile=profile,
        skill_path=paths.skill_path(runtime.phone_tool.SKILL_NAME),
    )
    runtime.room_tool.register(ctx, is_child=is_child)
    runtime.room_asks.register(ctx, is_child=is_child, profile=profile)
    runtime.room_free_busy.register(ctx, is_child=is_child)
    runtime.link_ask_tool.register(ctx, is_child=is_child, profile=profile)
    runtime.work_tool.register(ctx, is_child=is_child)
    runtime.work_tool.register_room_work(ctx)


def register(ctx: Any, runtime: Any | None = None) -> None:
    if runtime is None:
        from ... import plugin_hooks  # ty: ignore[import-not-found]

        runtime = plugin_hooks
    runtime._profile = ctx.profile_name
    point_profiles_here(runtime)
    lifecycle.start_workers(runtime)
    runtime.pulse.register(ctx)
    register_predict_task(ctx)
    if hasattr(ctx, "on_unload"):
        ctx.on_unload(runtime._unload)
    lifecycle.install_guards(runtime)

    ctx.register_hook("pre_tool_call", runtime._pre_tool_call)
    ctx.register_hook("post_llm_call", runtime._post_llm_call)
    ctx.register_hook("on_session_end", runtime._on_session_end)
    _register_optional_hook(
        ctx,
        "on_session_finalize",
        runtime._on_session_finalize,
        "conduit_push: on_session_finalize hook unavailable; a chat closed mid-turn ends its turn "
        "only through on_session_end",
    )
    ctx.register_hook("pre_approval_request", runtime._pre_approval_request)
    _register_optional_hook(
        ctx,
        "post_tool_call",
        runtime._post_tool_call,
        "conduit_push: post_tool_call hook unavailable; Pulse records no tool outcomes, and a quick "
        "turn's time runs from each step's start, its hand-off without the steps' results",
    )
    ctx.register_hook("subagent_start", runtime._subagent_start)
    ctx.register_hook("subagent_stop", runtime._subagent_stop)
    runtime.calls.resume(runtime._profile)

    _register_tools(ctx, runtime)

    _register_optional_hook(
        ctx,
        "post_approval_response",
        runtime._post_approval_response,
        "conduit_push: post_approval_response hook unavailable",
    )
    _register_optional_hook(
        ctx,
        "transform_tool_result",
        runtime._transform_tool_result,
        "conduit_push: transform_tool_result hook unavailable; past-chat search can find group "
        "rooms with other people's agents",
    )
    _register_optional_hook(
        ctx,
        "transform_llm_output",
        runtime._transform_llm_output,
        "conduit_push: transform_llm_output hook unavailable; group room replies aren't checked "
        "for credentials",
    )
    if _register_optional_hook(
        ctx,
        "pre_llm_call",
        runtime._pre_llm_call,
        "conduit_push: pre_llm_call hook unavailable; voice replies get no persona hint, "
        "Hermes doesn't hear about declined calls and Pulse doesn't run",
    ):
        runtime.pulse.turns_marked = True
    for name, hook in (
        ("pre_api_request", runtime._pre_api_request),
        ("post_api_request", runtime._post_api_request),
    ):
        _register_optional_hook(
            ctx,
            name,
            hook,
            f"conduit_push: {name} hook unavailable; the Lock Screen shows less detail and replies "
            "have no speed",
        )

    if hasattr(ctx, "register_middleware"):
        ctx.register_middleware("tool_execution", runtime._tool_execution)
        runtime.clarify_loop.set_profile(runtime._profile)
        runtime._clarify_loop_active = True
        # Offer shared-browser looks only when middleware can pass images to vision.
        runtime.browser_look.install()
        runtime.turn_surface.looks_installed = runtime.browser_look.installed

    from ...cli import dispatch, register_cli  # ty: ignore[import-not-found]

    ctx.register_cli_command(
        name="conduit-push",
        help="Pair and test Hermes Conduit notifications",
        setup_fn=register_cli,
        handler_fn=dispatch,
        description="Manage the profile-scoped Conduit push notification pairing.",
    )
