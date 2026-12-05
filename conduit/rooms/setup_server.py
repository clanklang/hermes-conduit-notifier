"""Read the linked-room API server configuration and runtime state."""

from __future__ import annotations

import logging
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .setup_hermes import Hermes

logger = logging.getLogger(__name__)

PLATFORM = "api_server"

DEFAULT_HOST = "127.0.0.1"

DEFAULT_PORT = 8642

LAST_PORT = 8699

PORT_CHECK_TIMEOUT_S = 0.5

KEY_ENV = "API_SERVER_KEY"

PORT_ENV = "API_SERVER_PORT"

HOST_ENV = "API_SERVER_HOST"

YOLO_ENV = "HERMES_YOLO_MODE"

STATUS_FILE = "gateway_state.json"

# The record's code for an API server its startup guard refused for its key
# (api_server._api_key_passes_startup_guard).
KEY_REFUSED = "api_server_key_invalid"

# Where the gateway reads the API server's settings, merged in this order,
# the later winning (gateway.config_loader.merge_platform_sections).
BLOCKS = (("gateway", "platforms", PLATFORM), ("platforms", PLATFORM), ("gateway", PLATFORM))

_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "[::]", "*"})

_TRUE = frozenset({"1", "true", "yes", "on"})

_FALSE = frozenset({"0", "false", "no", "off"})

_REFERENCE = re.compile(r"^\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}$")

# A terminal escape sequence: a CSI one, or ESC and the character after it.
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|.)", re.DOTALL)


@dataclass(frozen=True)
class _Server:
    """This installation's API server: as config.yaml and the root .env set
    it, and as the gateway's own record says it runs."""

    enabled: bool  # the gateway starts it (or it runs)
    key_set: bool
    host: str
    port: int
    port_set: bool
    running: bool
    ran: bool  # the gateway's last record has it, running or not
    error: str | None
    listener: str | None
    key_usable: bool
    unseen: bool  # a key in the gateway's environment, which this can't read
    env_key: bool  # the key comes from the environment
    explicit: bool  # some block says enabled:
    flag: bool  # what the blocks' enabled: says

    @property
    def address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"{host}:{self.port}"

    @property
    def url(self) -> str:
        # Hermes stamps its record's listener with a wildcard host as
        # 127.0.0.1 (shared_ingress.listener_base_url); one that wasn't gets
        # the same here.
        if self.listener and (urlsplit(self.listener).hostname or "") not in _WILDCARD_HOSTS:
            return self.listener.rstrip("/")
        host = DEFAULT_HOST if self.listener or self.host.strip() in _WILDCARD_HOSTS else self.host
        host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{host}:{self.port}"


def _at(config: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        if not isinstance(config, dict):
            return None
        config = config.get(name)
    return config


def _coerce_bool(value: Any, default: bool) -> bool:
    # gateway.config._coerce_bool
    if value is None:
        return default
    if isinstance(value, str):
        token = value.strip().lower()
        return True if token in _TRUE else False if token in _FALSE else default
    return bool(value)


def _truthy(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TRUE


def _port(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _resolved(value: Any, env: Mapping[str, str]) -> Any:
    # A ${VAR} in config.yaml is the gateway's to expand, from its environment.
    if isinstance(value, str):
        match = _REFERENCE.match(value.strip())
        if match:
            return env.get(match.group(1))
    return value


def _server(hermes: Hermes, root: Path, config: dict, env: Mapping[str, str]) -> _Server:
    top: dict = {}
    extra: dict = {}
    explicit = False
    for path in BLOCKS:
        block = _at(config, path)
        if not isinstance(block, dict):
            continue
        explicit = explicit or "enabled" in block
        if isinstance(block.get("extra"), dict):
            extra.update(block["extra"])
        top.update(block)
    # PlatformConfig.from_dict: the block's own keys, then extra over them.
    settings = {**{k: v for k, v in top.items() if k not in ("enabled", "extra")}, **extra}
    settings = {k: _resolved(v, env) for k, v in settings.items()}

    record = None
    try:
        record = hermes.runtime_status(root)
    except Exception as exc:
        logger.warning(
            "Linked Rooms setup couldn't read the gateway's status (%s)", type(exc).__name__
        )
    record = record if isinstance(record, Mapping) else {}
    platforms = record.get("platforms")
    platform = platforms.get(PLATFORM) if isinstance(platforms, Mapping) else None
    platform = platform if isinstance(platform, Mapping) else None
    live = False
    if platform is not None:
        try:
            live = bool(hermes.gateway_live(record))
        except Exception as exc:
            logger.warning(
                "Linked Rooms setup couldn't tell whether the gateway runs (%s)", type(exc).__name__
            )
    # Hermes keeps an earlier gateway's entry across a restart: only the one
    # the record's own gateway wrote counts (web_server_gateway's
    # _owned_profile_platforms).
    own = platform is not None and (
        platform.get("writer_pid"),
        platform.get("writer_start_time"),
    ) == (record.get("pid"), record.get("start_time"))
    running = live and own and platform is not None and platform.get("state") == "connected"
    listener = platform.get("listener_base") if running and platform is not None else None
    listener = listener if isinstance(listener, str) and listener.startswith("http") else None
    listener_port = None
    if listener:
        try:
            listener_port = urlsplit(listener).port
        except (
            ValueError
        ):  # a record this can't read: the API server is where config.yaml and the .env put it
            listener = None
    error = (
        platform.get("error_message")
        if live and own and not running and platform is not None
        else None
    )

    env_key = env.get(KEY_ENV)
    env_usable = hermes.usable_key(env_key)
    if env_usable:
        # gateway.config_env._api_server: the env's key, port and host win.
        settings["key"] = env_key
        if str(env.get(PORT_ENV) or "").strip():
            settings["port"] = _port(env[PORT_ENV], cast(int, settings.get("port")))
        if str(env.get(HOST_ENV) or "").strip():
            settings["host"] = env[HOST_ENV]
    key_usable = hermes.usable_key(settings.get("key"))
    # A gateway that ran it had a key: one the root .env doesn't set comes
    # from its environment, which this can't read (a service file). One
    # still starting hasn't written its entry yet, and one whose startup
    # guard refused the key (missing or too weak) had none.
    starting = platform is not None and record.get("gateway_state") == "starting"
    refused = platform is not None and platform.get("error_code") == KEY_REFUSED
    unseen = (own or starting) and not refused and KEY_ENV not in env and not key_usable
    flag = _coerce_bool(top.get("enabled"), False)
    from_env = env_usable or unseen
    enabled = running or ((flag or (from_env and not explicit)) and (key_usable or unseen))

    host = settings["host"] if "host" in settings else env.get(HOST_ENV, DEFAULT_HOST)
    host = str(host if host is not None else DEFAULT_HOST)
    raw_port = settings.get("port")
    port_set = raw_port is not None or bool(str(env.get(PORT_ENV) or "").strip())
    port = _port(
        raw_port if raw_port is not None else (env.get(PORT_ENV) or DEFAULT_PORT), DEFAULT_PORT
    )
    port = listener_port or port
    return _Server(
        enabled=enabled,
        key_set=key_usable or unseen,
        host=host,
        port=port,
        port_set=port_set,
        running=running,
        ran=platform is not None,
        error=_plain(error) if error else None,
        listener=listener,
        key_usable=key_usable,
        unseen=unseen,
        env_key=from_env,
        explicit=explicit,
        flag=flag,
    )


def _plain(text: Any) -> str | None:
    """Hermes' words for why the API server didn't start, without terminal
    escapes or control characters, which the app would show as they are."""
    plain = " ".join(
        "".join(c if c.isprintable() else " " for c in _ESCAPE.sub("", str(text))).split()
    )
    return plain or None


def _answers(host: str, port: int) -> bool:
    """Whether something already listens on ``host:port``."""
    try:
        with socket.create_connection((host, port), timeout=PORT_CHECK_TIMEOUT_S):
            return True
    except OSError:
        return False
