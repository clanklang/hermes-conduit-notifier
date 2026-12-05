"""Setting a Hermes up for rooms with other people's agents (designs/cross-owner-agents, N3c, decision 13).

A member's agent answers a room's turns through this Hermes' API server,
with the toolsets the API server may use for its profile: its room
ceiling, which each room pins as a policy digest. The switch turns the API
server on (the installation's, in the root home, whichever profile asks),
gives a named profile a key of its own for it (the API server serves a
profile only with that profile's key), saves the profile's ceiling exactly
(``no_mcp``, and every plugin toolset marked known, so a later MCP server,
plugin or Hermes update doesn't change the digest), and makes approvals
manual over off, which rooms refuse. An owner may name MCP servers of the
profile's for the ceiling (notifier #500): then it lists them in place of
``no_mcp``, which Hermes reads as an allowlist, so a later server still
stays out, and their tools run only where a room's Custom choice names them.

It writes only what changes something, and what it can't fix (YOLO mode, a
managed install with something left to write, a setting an administrator pinned, a profile the host
gateway doesn't serve) is reported before anything is written. Whether the
API server runs is read from the gateway's own record of it
(``gateway_state.json``), so the key never leaves the files Hermes keeps it
in, and a key set where this can't read it (a service file's environment)
is never replaced.

Hermes' calls come in through ``Hermes``. Nothing here imports Hermes at
module level, so the dashboard loads it as a private package and the tests
give it a fake.
"""

from __future__ import annotations

import copy
import inspect
import logging
import os
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import room_identity
from .setup_hermes import Hermes as Hermes
from .setup_hermes import SetupError as SetupError
from .setup_hermes import profile_name as profile_name
from .setup_hermes import profile_scope as profile_scope
from .setup_plan import _approval_mode as _approval_mode
from .setup_plan import _Plan, _plan
from .setup_server import KEY_ENV, PORT_ENV, _server

logger = logging.getLogger(__name__)

LOCK_NAME = ".setup.lock"

# --detach: with no service manager, the new gateway starts in the
# background instead of in the terminal that asked (930e5ed and later).
RESTART_ARGS = ("-p", "default", "gateway", "restart", "--detach")

_thread_lock = threading.Lock()

# The profiles whose room policy read failed, so one that keeps failing (the own-bots check reads each
# profile's every minute), however it fails, is logged once, and again only once it read and failed anew.
_policy_failures: set[str] = set()

_policy_failures_lock = threading.Lock()


def _policy(hermes: Hermes, home: Path, profile: str) -> dict | None:
    try:
        policy = dict(hermes.policy(profile, Path(home)))
    except Exception as exc:
        why = type(exc).__name__
        with _policy_failures_lock:
            told = profile in _policy_failures
            _policy_failures.add(profile)
        if told:
            logger.debug(
                "Linked Rooms setup still can't read profile %s's room policy (%s)", profile, why
            )
        else:
            logger.warning(
                "Linked Rooms setup couldn't read profile %s's room policy (%s)",
                profile,
                why,
                exc_info=True,
            )
        return None
    with _policy_failures_lock:
        _policy_failures.discard(profile)
    return policy


def _view(hermes: Hermes, home: Path, profile: str, plan: _Plan) -> dict:
    server = plan.server
    # Where it runs, or where it will once set up (a taken port moves it).
    address = (
        server.address if plan.new_port is None else replace(server, port=plan.new_port).address
    )
    return {
        "ready": not plan.needs and not plan.blockers,
        "needs": list(plan.needs),
        "blockers": list(plan.blockers),
        "profile": profile,
        "api_server": {
            "enabled": server.enabled,
            "key_set": server.key_set,
            "profile_key_set": plan.profile_key,
            "address": address,
            "running": server.running,
            "error": server.error,
        },
        "changes": list(plan.changed),
        "ceiling": list(plan.ceiling),
        "choices": plan.choices,
        # MCP servers the ceiling names (none: no_mcp), and the profile's enabled ones it can name.
        "mcp_servers": list(plan.mcp),
        "mcp_choices": [{"id": name} for name in plan.mcp_choices],
        "approvals": plan.approvals,
        "policy": _policy(hermes, home, profile),
    }


def state(
    hermes: Hermes, home: Path, profile: str, ceiling: Any = None, mcp_servers: Any = None
) -> dict:
    """What setting ``profile`` up (in ``home``) would do, and what blocks
    it: ``needs`` and ``blockers``; ``ready`` when there's neither. A
    ``ceiling`` that isn't one is refused (``bad_ceiling``), and MCP servers
    the profile hasn't turned on (``bad_mcp_servers``). Without
    ``mcp_servers``, the ones saved before stay."""
    return _view(hermes, home, profile, _plan(hermes, home, profile, ceiling, mcp_servers))


def apply(
    hermes: Hermes, home: Path, profile: str, ceiling: Any = None, mcp_servers: Any = None
) -> dict:
    """Sets ``profile`` up: the state after the writes, with what they
    ``changed``. A blocker is refused (409) before anything is written; one
    setup at a time per installation."""
    home = Path(home)
    root = room_identity.root_home(home)
    directory = root / room_identity.DIRECTORY
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _thread_lock,
        open(directory / LOCK_NAME, "a+b") as handle,
        room_identity._exclusive(handle),
    ):
        plan = _plan(hermes, home, profile, ceiling, mcp_servers)
        if plan.blockers:
            first = plan.blockers[0]
            raise SetupError(first["code"], first["message"], 409)
        # The ceiling before the API server: a server that starts never runs
        # rooms on the toolsets it had before.
        same_file = home == root
        profile_config = copy.deepcopy(plan.profile_config)
        _set_all(profile_config, {**plan.profile_writes, **(plan.root_writes if same_file else {})})
        root_config = None
        if plan.root_writes and not same_file:
            root_config = copy.deepcopy(plan.root_config)
            _set_all(root_config, plan.root_writes)
        if plan.profile_writes or (same_file and plan.root_writes):
            hermes.write_config(home / "config.yaml", profile_config)
        if root_config is not None:
            hermes.write_config(root / "config.yaml", root_config)
        # The port before the key, which is what turns the API server on.
        if plan.new_port is not None:
            _save_env(hermes, root, PORT_ENV, str(plan.new_port))
        if plan.new_key:
            _save_env(hermes, root, KEY_ENV, secrets.token_hex(32))
        if plan.new_profile_key:
            _save_env(hermes, home, KEY_ENV, secrets.token_hex(32))
        # With the ceiling asked for: a saved one kept may name a toolset
        # this Hermes no longer has, which isn't this setup's to refuse.
        after = _plan(hermes, home, profile, ceiling, mcp_servers)
    if plan.changed:
        logger.info(
            "Linked Rooms setup for profile %s changed: %s", profile, ", ".join(plan.changed)
        )
    return {**_view(hermes, home, profile, after), "changed": list(plan.changed)}


def _save_env(hermes: Hermes, home: Path, key: str, value: str) -> None:
    """Writes the value to the home's .env, and only there: Hermes also puts
    it in this process's environment, where a profile's key would read as
    the API server's own and pass to a gateway this process restarts. Under
    the dashboard's scope for a named profile, Hermes puts it only in that
    scope; in the CLI nothing else runs while it's there."""
    before = os.environ.get(key)
    try:
        hermes.save_env(home, key, value)
    finally:
        if before is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = before


def _set_all(config: dict, writes: Mapping[str, Any]) -> None:
    for dotted, value in writes.items():
        names = dotted.split(".")
        section = config
        for index, name in enumerate(names[:-1]):
            child = section.get(name)
            if child is None:
                child = section[name] = {}
            elif not isinstance(child, dict):
                raise SetupError(
                    "bad_config",
                    f"config.yaml's {'.'.join(names[: index + 1])} isn't a section, so the "
                    "setup can't save under it; fix it by hand first",
                    409,
                )
            section = child
        section[names[-1]] = copy.deepcopy(value)


def local_api_url(hermes: Hermes, home: Path, profile: str) -> str:
    """This Hermes' API server, as this host reaches it: its own record's
    address while it runs, else where config.yaml and the root .env put it,
    with ``/p/<profile>`` for a named profile."""
    root = room_identity.root_home(Path(home))
    server = _server(
        hermes, root, hermes.read_config(root / "config.yaml"), dict(hermes.read_env(root / ".env"))
    )
    return server.url if profile == "default" else f"{server.url}/p/{quote(profile, safe='')}"


def restart_command() -> list[str] | None:
    """``hermes -p default gateway restart --detach`` as Hermes runs its own
    commands, or None on a Hermes without ``--detach`` (9e01b44), whose
    restart of a gateway no service manager runs would hold the terminal."""
    try:
        from hermes_cli._launchers import runtime_command  # ty: ignore[import-not-found]
        from hermes_cli.config import get_project_root  # ty: ignore[import-not-found]
        from hermes_cli.gateway_runtime_start import start_detached_replacement  # noqa: F401  # ty: ignore[import-not-found]
    except ImportError:
        return None
    try:
        return list(runtime_command(get_project_root(), list(RESTART_ARGS)))
    except Exception as exc:
        logger.warning(
            "Linked Rooms setup couldn't make the gateway restart command (%s)", type(exc).__name__
        )
        return None


def takes_interrupt(spawn: Callable[..., Any]) -> bool:
    """Whether Hermes' ``_spawn_gateway_restart`` takes ``interrupt``
    (930e5ed and later)."""
    try:
        inspect.signature(spawn).bind("default", interrupt=True)
    except (TypeError, ValueError):
        return False
    return True
