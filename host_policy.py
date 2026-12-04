"""The Conduit policy in Hermes' administrator-managed directory."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

FEATURES = frozenset({
    "TERMINALS", "WORKSPACE_PREVIEW", "PLUGIN_UPDATE", "DASHBOARD_RESTART",
    "GATEWAY_RESTART", "PROFILE_PLUGIN_ENABLE", "CONFIG_UNSET",
})


def read() -> dict[str, Any]:
    # HERMES_MANAGED_DIR is a Hermes launch-only key, not a profile setting.
    directory = Path(os.environ.get("HERMES_MANAGED_DIR") or "/etc/hermes")
    if not directory.is_absolute():
        return {}
    try:
        with (directory / "conduit-policy.json").open(encoding="utf-8") as file:
            policy = json.load(file)
    except (OSError, ValueError):
        return {}
    if not isinstance(policy, dict) or policy.get("mode") not in ("cloud", "personal"):
        return {}
    features = policy.get("features", {})
    origins = policy.get("relay_allowlist", [])
    if not isinstance(features, dict) or any(key not in FEATURES or type(value) is not bool
                                             for key, value in features.items()):
        return {}
    if not isinstance(origins, list) or not all(isinstance(value, str) for value in origins):
        return {}
    return policy


def feature_enabled(feature: str, default: bool) -> bool:
    policy = read()
    return feature in FEATURES and policy.get("features", {}).get(feature, policy.get("mode") == "personal" and default)
