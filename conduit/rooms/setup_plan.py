"""Plan linked-room setup changes and validate the execution ceiling."""

from __future__ import annotations

import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import room_choices, room_identity
from .setup_hermes import Hermes, SetupError
from .setup_server import (
    _WILDCARD_HOSTS,
    BLOCKS,
    DEFAULT_HOST,
    DEFAULT_PORT,
    KEY_ENV,
    LAST_PORT,
    PLATFORM,
    PORT_ENV,
    YOLO_ENV,
    _answers,
    _at,
    _coerce_bool,
    _Server,
    _server,
    _truthy,
)

logger = logging.getLogger(__name__)

NO_MCP = "no_mcp"

# Conduit's own tools (call the user, its settings) never run in rooms.
OWN_TOOLSET = "conduit"

# Conduit's room-turn tools (Ask me first, room_asks): in every ceiling, as
# no_mcp is, never a choice. The room rules let each through per room.
ROOMS_TOOLSET = "conduit_rooms"

_ALWAYS = frozenset({NO_MCP, ROOMS_TOOLSET})

# Configurable in Hermes' settings, but not a toolset a turn runs.
SETTINGS_ONLY = frozenset({"stt"})

# What the room choices can turn on: Look things up (web, vision, X search)
# and Search my past chats.
DEFAULT_CEILING = ("session_search", "vision", "web", "x_search")

MAX_CEILING = 64

# Hermes' own spelling of an MCP server as a toolset (tools/mcp_tool_registration).
MCP_PREFIX = "mcp-"

# The tools a room's Look things up (and Use my data) and Search my past chats turn on: a toolset with one is a
# lookup, which rooms use without Custom. (room_rules.LOOK_TOOLS and SEARCH_TOOL.)
LOOKUP_TOOLS = frozenset(
    {"web_search", "web_extract", "x_search", "vision_analyze", "session_search"}
)


def _toolset_tools(hermes: Hermes, key: str) -> set[str]:
    """A toolset's tools, or none when Hermes can't list them here (a plugin's, from the dashboard)."""
    try:
        return {str(name) for name in hermes.toolset_tools(key)}
    except Exception:
        return set()


def _choices(hermes: Hermes) -> list[dict]:
    """The toolsets the ceiling can name, each with whether it's a ``lookup`` (one a room's Look things up or
    Search my past chats uses; the rest run only where a room's Custom choice names their tools) and the tools
    of it rooms ``never`` run (memory, running code, delegation, scheduled jobs, changing skills). A toolset of
    those alone isn't one."""
    rows: list[dict] = []
    seen: set[str] = set()
    for row in hermes.toolsets():
        key, label, description = ([*list(row), "", ""])[:3]
        key = str(key)
        if (
            key in seen
            or key == OWN_TOOLSET
            or key in _ALWAYS
            or key in SETTINGS_ONLY
            or not hermes.allowed(key)
        ):
            continue
        tools = _toolset_tools(hermes, key)
        if tools and tools <= room_choices.NEVER:
            continue
        seen.add(key)
        rows.append(
            {
                "id": key,
                "label": hermes.label(str(label)),
                "description": str(description),
                "lookup": bool(tools & LOOKUP_TOOLS) if tools else key in DEFAULT_CEILING,
                "never": sorted(tools & room_choices.NEVER),
            }
        )
    return rows


def _checked_ceiling(ceiling: Any, choices: list[dict]) -> list[str]:
    if not isinstance(ceiling, list):
        raise SetupError("bad_ceiling", "The room ceiling is a list of toolset names")
    if len(ceiling) > MAX_CEILING:
        raise SetupError("bad_ceiling", f"The room ceiling names at most {MAX_CEILING} toolsets")
    ids = [choice["id"] for choice in choices]
    names: set[str] = set()
    for name in ceiling:
        if not isinstance(name, str):
            raise SetupError("bad_ceiling", "The room ceiling is a list of toolset names")
        name = name.strip()
        if name == OWN_TOOLSET:
            raise SetupError(
                "bad_ceiling",
                "Conduit's own tools (conduit) never run in rooms, so they can't be in "
                "the room ceiling",
            )
        if name == ROOMS_TOOLSET:
            continue  # always in it
        if name not in ids:
            raise SetupError(
                "bad_ceiling",
                f"{name[:64]!r} isn't a toolset rooms can use on this Hermes; the "
                f"choices are {', '.join(ids)}",
            )
        names.add(name)
    return sorted(names)


def _mcp_choices(hermes: Hermes, home: Path) -> tuple[list[str], set] | None:
    """The profile's enabled MCP servers a ceiling can name, and every server it has, or None when Hermes can't
    say. A server named like any Hermes toolset (one rooms leave out too) or Conduit's own isn't offered: the
    ceiling couldn't tell them apart."""
    try:
        listed = hermes.mcp_servers(Path(home))
        if listed is None:
            return None
        enabled, known = listed
    except Exception as exc:
        logger.warning(
            "Linked Rooms setup couldn't list this profile's MCP servers (%s)", type(exc).__name__
        )
        return None
    try:
        toolsets = {str(([*list(row), ""])[0]) for row in hermes.toolsets()}
    except Exception:
        toolsets = set()
    with suppress(Exception):
        toolsets |= {str(name) for name in hermes.builtin_toolsets()} | {
            str(name) for name in hermes.plugin_toolsets()
        }
    taken = toolsets | _ALWAYS | {OWN_TOOLSET} | SETTINGS_ONLY
    offered = sorted(
        str(name)
        for name in enabled
        if str(name) not in taken and not str(name).startswith(MCP_PREFIX)
    )
    return offered, {str(name) for name in {*known, *enabled}} - taken


def _checked_mcp(value: Any, offered: list[str], room: int) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
        raise SetupError(
            "bad_mcp_servers", "The room ceiling's MCP servers are a list of server names"
        )
    names = {name.strip() for name in value}
    if len(names) > room:
        raise SetupError(
            "bad_mcp_servers",
            f"The room ceiling names at most {MAX_CEILING} toolsets and MCP servers",
        )
    for name in sorted(names):
        if name not in offered:
            others = ", ".join(offered) or "none"
            raise SetupError(
                "bad_mcp_servers",
                f"{name[:64]!r} isn't an MCP server this profile has turned on; "
                f"the ones it can name are {others}",
            )
    return sorted(names)


def _strings(value: Any) -> list[str] | None:
    return [str(item) for item in value] if isinstance(value, list) else None


@dataclass
class _Plan:
    root: Path
    profile_config: dict
    root_config: dict
    server: _Server
    ceiling: list[str]
    choices: list[dict]
    mcp: list[str]
    mcp_choices: list[str]
    approvals: str
    profile_writes: dict  # dotted key -> value, in the profile's config.yaml
    root_writes: dict  # dotted key -> value, in the root's config.yaml
    new_key: bool
    profile_key: bool  # the profile has a key of its own for the API server
    new_profile_key: bool
    new_port: int | None
    needs: list[str]
    blockers: list[dict]
    changed: list[str]


def _approval_mode(value: Any) -> str:
    # tools.approval_context._normalize_approval_mode
    if isinstance(value, bool):
        return "off" if value is False else "manual"
    if isinstance(value, str) and value.strip().lower() in ("manual", "smart", "off"):
        return value.strip().lower()
    return "manual"


def _plan(hermes: Hermes, home: Path, profile: str, ceiling: Any, mcp_servers: Any = None) -> _Plan:
    home = Path(home)
    root = room_identity.root_home(home)
    choices = _choices(hermes)
    asked = None if ceiling is None else _checked_ceiling(ceiling, choices)
    listed_mcp = _mcp_choices(hermes, home)
    mcp_offered, mcp_known = listed_mcp if listed_mcp is not None else ([], set())
    root_config = hermes.read_config(root / "config.yaml")
    profile_config = root_config if home == root else hermes.read_config(home / "config.yaml")
    env = dict(hermes.read_env(root / ".env"))
    server = _server(hermes, root, root_config, env)
    blockers: list[dict] = []

    why = hermes.served(home) if home != root else None
    if why == "standalone":
        blockers.append(
            {
                "code": "standalone_profile",
                "message": (
                    f"Profile {profile} runs its own gateway (gateway.standalone: true in its config.yaml), which the host's "
                    "API server doesn't serve, so rooms can't reach its agent. Take gateway.standalone out of its config.yaml "
                    "to set it up."
                ),
            }
        )
    elif why == "parked":
        blockers.append(
            {
                "code": "parked_profile",
                "message": (
                    f"The host gateway isn't serving profile {profile}: `hermes -p {profile} gateway stop` parked it. Start it "
                    f"again with `hermes -p {profile} gateway start`, then set it up."
                ),
            }
        )
    # Hermes reads it once, in the gateway process (tools.approval's
    # _YOLO_MODE_FROZEN), from its environment and the root .env; the host
    # gateway never loads a named profile's .env into its environment. One
    # set only in a service's environment, which this can't read, Hermes
    # refuses rooms for itself (hosted_room_peer: approvals off).
    if _truthy(os.environ.get(YOLO_ENV)) or _truthy(env.get(YOLO_ENV)):
        blockers.append(
            {
                "code": "yolo",
                "message": (
                    f"{YOLO_ENV} is on for this Hermes, which turns approvals off for every turn, and rooms refuse that. Take "
                    f"{YOLO_ENV} out of {root / '.env'} and the environment Hermes runs in, then restart the gateway."
                ),
            }
        )

    # The API server: a key where none is, a disable turned on, a port.
    root_writes: dict = {}
    for path in BLOCKS:
        block = _at(root_config, path)
        if (
            isinstance(block, dict)
            and "enabled" in block
            and not _coerce_bool(block["enabled"], False)
        ):
            root_writes[".".join((*path, "enabled"))] = True
    new_key = not server.key_usable and not server.unseen
    # The API server serves a named profile (/p/<name>) only with a key of
    # its own, from the profile's .env, never the root's.
    profile_key = (
        server.key_set
        if home == root
        else hermes.usable_key(dict(hermes.read_env(home / ".env")).get(KEY_ENV))
    )
    new_profile_key = home != root and not profile_key
    yaml_only = server.key_usable and not server.env_key
    if yaml_only and not server.explicit:
        # Hermes starts it from config.yaml only when it says enabled: true.
        root_writes[f"platforms.{PLATFORM}.enabled"] = True
    new_port = None
    if not server.running and not server.ran and not server.port_set:
        check = DEFAULT_HOST if server.host.strip() in _WILDCARD_HOSTS else server.host
        if _answers(check, DEFAULT_PORT):
            new_port = next(
                (
                    port
                    for port in range(DEFAULT_PORT + 1, LAST_PORT + 1)
                    if not _answers(check, port)
                ),
                None,
            )
            if new_port is None:
                blockers.append(
                    {
                        "code": "no_port",
                        "message": (
                            f"Something already answers on every port from {DEFAULT_PORT} to {LAST_PORT}, so the API server "
                            f"has none to use. Set {PORT_ENV} in {root / '.env'} to a free one, then set it up."
                        ),
                    }
                )

    # The ceiling, toolsets added later, approvals: the profile's own.
    saved = _strings(_at(profile_config, ("platform_toolsets", PLATFORM)))
    # The setup's own: with no_mcp, or, once it names MCP servers, with Conduit's room tools.
    ours = saved is not None and (NO_MCP in saved or ROOMS_TOOLSET in saved)
    default = [name for name in DEFAULT_CEILING if name in {choice["id"] for choice in choices}]
    saved_mcp: set[str] = set()
    saved_rest: list[str] = []
    for name in saved if ours else []:
        bare = (
            name[len(MCP_PREFIX) :]
            if name.startswith(MCP_PREFIX) and name not in mcp_known
            else name
        )
        if bare in mcp_known:
            saved_mcp.add(bare)
        elif name not in _ALWAYS:
            saved_rest.append(name)
    ids = {choice["id"] for choice in choices}
    # Servers saved before, which this Hermes can't list now (a saved name that's no toolset may be one): the ceiling
    # stays as it is, and nothing is written until it can.
    unreadable = (
        listed_mcp is None
        and ours
        and NO_MCP not in saved
        and any(name not in ids and name not in _ALWAYS for name in saved)
    )
    if unreadable:
        blockers.append(
            {
                "code": "mcp_unreadable",
                "message": (
                    f"Profile {profile}'s room ceiling names MCP servers, and this Hermes couldn't list its MCP servers just "
                    "now, so the setup leaves the ceiling as it is. Check its mcp_servers in config.yaml, then try again."
                ),
            }
        )
        saved_rest = [name for name in saved_rest if name in ids]
    elif ours and NO_MCP not in saved:
        # Once the ceiling names servers, a name that's neither a toolset nor a server Hermes has may be a server
        # taken out, and would be one again if it came back.
        saved_rest = [name for name in saved_rest if name in ids]
    target = asked if asked is not None else (sorted(saved_rest) if ours else default)
    # A saved server Hermes turned off since may be named again, so it stays chosen (and off): Conduit has no
    # switch for it and sends it along.
    kept = saved_mcp if NO_MCP not in (saved or []) else set()
    if listed_mcp is None and isinstance(mcp_servers, list) and mcp_servers:
        # Named now, while Hermes can't list them: the server may well be on, so the answer is the same as for
        # saved ones, not "isn't turned on".
        if not any(blocker["code"] == "mcp_unreadable" for blocker in blockers):
            blockers.append(
                {
                    "code": "mcp_unreadable",
                    "message": (
                        f"This Hermes couldn't list profile {profile}'s MCP servers just now, so the room ceiling can't name "
                        "them yet. Check its mcp_servers in config.yaml, then try again."
                    ),
                }
            )
        mcp_servers = None
    # The servers share the ceiling's bound with the toolsets kept beside them, saved ones included.
    room = MAX_CEILING - len([name for name in target if name in ids])
    asked_mcp = (
        None
        if mcp_servers is None
        else _checked_mcp(mcp_servers, sorted({*mcp_offered, *kept}), room)
    )
    # A saved list naming no server Hermes still has would get every enabled one (Hermes' _merge_mcp_servers),
    # so a server gone from the profile is dropped, and with none left no_mcp is back. A saved one turned off
    # stays: Hermes keeps it off.
    target_mcp = (
        asked_mcp
        if asked_mcp is not None
        else sorted(saved_mcp if NO_MCP not in (saved or []) else ())
    )
    if target_mcp:
        target = [name for name in target if name in ids]
    if len(set(target) - _ALWAYS) + len(target_mcp) > MAX_CEILING:
        raise SetupError(
            "bad_ceiling",
            f"The room ceiling names at most {MAX_CEILING} toolsets and MCP servers, "
            "the saved MCP servers included",
        )
    want_ceiling = sorted({*target, ROOMS_TOOLSET, *target_mcp, *(() if target_mcp else (NO_MCP,))})
    if unreadable:
        want_ceiling = saved
    profile_writes: dict = {}
    if saved != want_ceiling:
        profile_writes[f"platform_toolsets.{PLATFORM}"] = want_ceiling
    known = _strings(_at(profile_config, ("known_plugin_toolsets", PLATFORM)))
    want = sorted({*(known or []), *map(str, hermes.plugin_toolsets()), OWN_TOOLSET})
    if known != want:
        profile_writes[f"known_plugin_toolsets.{PLATFORM}"] = want
    known_builtin = _strings(_at(profile_config, ("known_builtin_toolsets", PLATFORM)))
    want_builtin = sorted({*(known_builtin or []), *map(str, hermes.builtin_toolsets())})
    if known_builtin != want_builtin:
        profile_writes[f"known_builtin_toolsets.{PLATFORM}"] = want_builtin
    approvals_section = (
        profile_config.get("approvals") if isinstance(profile_config, dict) else None
    )
    approvals = _approval_mode(
        approvals_section.get("mode", "manual") if isinstance(approvals_section, dict) else "manual"
    )
    if approvals == "off":
        profile_writes["approvals.mode"] = "manual"

    # An administrator's pins (managed_scope's config and .env, in
    # HERMES_MANAGED_DIR or /etc/hermes) and a managed install are the
    # installation's, whichever profile asks. A managed install blocks only
    # a setup that has something to write: one whose package manager
    # declares it all is ready (notifier issue 875).
    managed = hermes.managed()
    if managed and (
        profile_writes or root_writes or new_key or new_profile_key or new_port is not None
    ):
        blockers.append({"code": "managed", "message": str(managed)})
    for dotted in [*profile_writes, *root_writes]:
        if hermes.key_managed(dotted):
            blockers.append(
                {
                    "code": "managed",
                    "message": (
                        f"An administrator pinned {dotted} on this Hermes, so the setup can't change it. Ask them to change "
                        "it, or set Linked Rooms up where it isn't pinned."
                    ),
                }
            )
    for key, writing in ((PORT_ENV, new_port is not None), (KEY_ENV, new_key or new_profile_key)):
        refusal = hermes.env_refusal(key) if writing else None
        if refusal:
            blockers.append({"code": "managed", "message": str(refusal)})

    changed = [
        name
        for name, done in (
            ("api_server_key", new_key),
            ("profile_key", new_profile_key),
            ("api_server_port", new_port is not None),
            ("api_server_enabled", bool(root_writes)),
            ("ceiling", f"platform_toolsets.{PLATFORM}" in profile_writes),
            (
                "plugin_tools",
                f"known_plugin_toolsets.{PLATFORM}" in profile_writes
                or f"known_builtin_toolsets.{PLATFORM}" in profile_writes,
            ),
            ("approvals", "approvals.mode" in profile_writes),
        )
        if done
    ]
    # What a POST would do, in this order: turn the API server on (a key, an
    # explicit disable, a port), save the ceiling, keep toolsets added later
    # out, make approvals manual, restart the gateway to start the API server.
    needs = []
    if new_key or new_profile_key or new_port is not None or root_writes:
        needs.append("api_server")
    needs.extend(need for need in ("ceiling", "plugin_tools", "approvals") if need in changed)
    if not server.running:
        needs.append("restart")
    return _Plan(
        root=root,
        profile_config=profile_config,
        root_config=root_config,
        server=server,
        ceiling=target,
        choices=choices,
        mcp=list(target_mcp),
        mcp_choices=mcp_offered,
        approvals=approvals,
        profile_writes=profile_writes,
        root_writes=root_writes,
        new_key=new_key,
        profile_key=profile_key,
        new_profile_key=new_profile_key,
        new_port=new_port,
        needs=needs,
        blockers=blockers,
        changed=changed,
    )
