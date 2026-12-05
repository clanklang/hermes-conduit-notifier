"""Hermes adapter and profile scope for linked-room setup."""

from __future__ import annotations

import importlib
import importlib.util
import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import room_identity
from .setup_server import PLATFORM, STATUS_FILE

logger = logging.getLogger(__name__)


class SetupError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Hermes:
    """The Hermes calls the switch makes. ``save_env`` writes one value to a
    home's ``.env``; ``toolset_tools`` names a toolset's tools; ``policy``
    is a profile's room execution policy; ``served`` says why the host
    gateway doesn't serve a named profile (``standalone``, ``parked``), or
    None."""

    read_config: Callable[[Path], dict]
    write_config: Callable[[Path, dict], None]
    read_env: Callable[[Path], Mapping[str, str]]
    save_env: Callable[[Path, str, str], None]
    env_refusal: Callable[[str], str | None]
    managed: Callable[[], str | None]
    key_managed: Callable[[str], bool]
    usable_key: Callable[[Any], bool]
    toolsets: Callable[[], list]
    plugin_toolsets: Callable[[], set]
    builtin_toolsets: Callable[[], set]
    toolset_tools: Callable[[str], list]
    allowed: Callable[[str], bool]
    label: Callable[[str], str]
    policy: Callable[[str, Path], Mapping[str, Any]]
    served: Callable[[Path], str | None]
    runtime_status: Callable[[Path], Mapping[str, Any] | None]
    gateway_live: Callable[[Mapping[str, Any]], bool]
    # A profile's MCP servers: the enabled ones and every one its config names, or None from a Hermes that can't
    # say (it offers none, and a ceiling naming some stays as it is).
    mcp_servers: Callable[[Path], tuple[set, set] | None] = lambda home: None

    @classmethod
    def load(cls, env_scope: Callable[[Path], Any] | None = None) -> Hermes:
        """This Hermes' calls. ``env_scope(home)`` is the scope a ``.env``
        write runs in (the dashboard's for the default profile); without
        one, the write runs with the home as Hermes' home. A Hermes without
        one of the calls is refused (501), naming what it lacks in the log."""
        missing: list[str] = []

        def need(module_name: str, *names: str) -> list[Any]:
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                missing.append(module_name)
                return [None] * len(names)
            found = [getattr(module, name, None) for name in names]
            missing.extend(
                f"{module_name}.{name}"
                for name, value in zip(names, found, strict=False)
                if not callable(value)
            )
            return found

        read_raw, atomic_write, save_env_value, env_write_refusal, is_managed, managed_message = (
            need(
                "hermes_cli.config",
                "read_user_config_raw",
                "atomic_config_write",
                "save_env_value",
                "env_write_refusal",
                "is_managed",
                "format_managed_message",
            )
        )
        (is_key_managed,) = need("hermes_cli.managed_scope", "is_key_managed")
        (has_usable_secret,) = need("hermes_cli.auth", "has_usable_secret")
        configurable, plugin_keys, builtin_keys, gui_label = need(
            "hermes_cli.tools_config",
            "_get_effective_configurable_toolsets",
            "_get_plugin_toolset_keys",
            "_configurable_keys",
            "gui_toolset_label",
        )
        (allowed_for,) = need("hermes_cli.toolset_scope", "toolset_allowed_for_platform")
        try:  # v0.23.6 moved toolsets.py into tools/; the old name is a shim there
            toolsets_module = (
                "tools.toolsets" if importlib.util.find_spec("tools.toolsets") else "toolsets"
            )
        except ImportError:
            toolsets_module = "toolsets"
        (resolve_toolset,) = need(toolsets_module, "resolve_toolset")
        standalone, parked = need(
            "hermes_cli.profiles", "profile_is_standalone", "profile_is_parked"
        )
        (effective_config,) = need("hermes_cli.config_effective", "load_user_config_effective")
        (policy_mapping,) = need("gateway.hosted_room_execution_policy", "execution_policy_mapping")
        read_status, pid_live, stale = need(
            "gateway.status",
            "read_runtime_status",
            "runtime_status_pid_is_live",
            "runtime_status_is_stale",
        )
        (load_env_file,) = need("agent.secret_scope", "load_env_file")
        set_home, reset_home = need(
            "hermes_constants", "set_hermes_home_override", "reset_hermes_home_override"
        )
        if missing:
            logger.warning(
                "Linked Rooms setup is off on this Hermes: it has no %s", ", ".join(missing)
            )
            raise SetupError(
                "unsupported",
                "This Hermes is missing what Linked Rooms setup needs; update Hermes",
                501,
            )
        try:
            enabled_mcp = getattr(
                importlib.import_module("hermes_cli.tools_config"), "enabled_mcp_server_names", None
            )
        except ImportError:
            enabled_mcp = None

        def mcp_servers(home: Path) -> tuple[set, set] | None:
            if not callable(enabled_mcp):
                return None
            config = effective_config(Path(home) / "config.yaml")
            configured = config.get("mcp_servers") if isinstance(config, Mapping) else None
            named = {str(name) for name in configured} if isinstance(configured, Mapping) else set()
            with as_home(Path(home)):
                enabled = {
                    str(name)
                    for name in enabled_mcp(dict(config) if isinstance(config, Mapping) else {})
                }
            return enabled, named | enabled

        @contextmanager
        def as_home(home: Path) -> Generator[None]:
            token = set_home(home)
            try:
                yield
            finally:
                reset_home(token)

        def save_env(home: Path, key: str, value: str) -> None:
            with env_scope(home) if env_scope is not None else as_home(home):
                save_env_value(key, value)

        def served(home: Path) -> str | None:
            if standalone(home):
                return "standalone"
            return "parked" if parked(home) else None

        return cls(
            read_config=lambda path: read_raw(path),
            write_config=lambda path, data: atomic_write(path, data),
            read_env=lambda path: load_env_file(path),
            save_env=save_env,
            env_refusal=lambda key: env_write_refusal(key, "set"),
            managed=lambda: managed_message("set up Linked Rooms") if is_managed() else None,
            key_managed=lambda key: bool(is_key_managed(key)),
            usable_key=lambda value: bool(has_usable_secret(value, min_length=16)),
            toolsets=lambda: list(configurable()),
            plugin_toolsets=lambda: set(plugin_keys()),
            builtin_toolsets=lambda: set(builtin_keys()),
            toolset_tools=lambda name: list(resolve_toolset(name)),
            allowed=lambda name: bool(allowed_for(name, PLATFORM)),
            label=lambda text: gui_label(text),
            policy=lambda profile, home: policy_mapping(
                target_profile=profile, config=effective_config(Path(home) / "config.yaml")
            ),
            served=served,
            runtime_status=lambda root: read_status(Path(root) / STATUS_FILE),
            gateway_live=lambda record: bool(pid_live(record)) and not stale(record),
            mcp_servers=mcp_servers,
        )


def profile_scope(profile: str) -> Any:
    """Hermes' scope for reading ``profile``'s config and secrets (its home and .env), the one Conduit's
    routes enter for a ?profile= (dashboard/api/core._profile_scope): for work off any request, such as the
    own-bots check and a join a room.bring starts in the rooms loop. Once the dashboard has served another
    profile it hosts several, and a secret read with no scope raises UnscopedSecretError (a profile config's
    ${VAR} references, its room policy). Inside a route's scope for the same profile it changes nothing; the
    default profile gets the dashboard's own launch scope. A Hermes without profile hosting has nothing to
    scope."""
    try:
        from hermes_cli.web_server_profiles import _config_profile_scope  # ty: ignore[import-not-found]
    except ImportError as exc:
        if exc.name not in ("hermes_cli", "hermes_cli.web_server_profiles"):
            raise
        return nullcontext()
    return _config_profile_scope(profile)


def profile_name(home: Path) -> str:
    """Hermes' name for the profile whose home ``home`` is."""
    import hermes_constants  # ty: ignore[import-not-found]

    name_of = getattr(hermes_constants, "profile_name_for_home", None)
    if callable(name_of):
        try:
            name = name_of(home)
        except Exception:
            name = None
        if name:
            return str(name)
    home = Path(home)
    return "default" if room_identity.root_home(home) == home else home.name
