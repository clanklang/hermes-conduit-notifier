"""Hermes plugin entrypoint for Conduit push notifications."""

from __future__ import annotations

from typing import Any

# Hermes loads the plugin directory as a synthetic package, so root-relative
# imports resolve at runtime even though the checkout root is ty's search root.
from .conduit.integration.registration import PREDICT_TASK  # ty: ignore[import-not-found]
from .conduit.integration.registration import register as _register  # ty: ignore[import-not-found]
from .plugin_hooks import (  # ty: ignore[import-not-found]
    _point_profiles_here,
    _pre_tool_call,
    _unload,
)


def register(ctx: Any) -> None:
    _register(ctx)


__all__ = ["PREDICT_TASK", "_point_profiles_here", "_pre_tool_call", "_unload", "register"]
