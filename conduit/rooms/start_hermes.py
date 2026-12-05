"""Locate the running Hermes room service and adapt its calls."""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import logging
import sqlite3
import sys
import urllib.parse
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from ... import hermes_store  # ty: ignore[import-not-found]

logger = logging.getLogger(__name__)

# Who a room from the CLI belongs to in a canonical service: the dashboard's session-token owner, as Hermes names
# a request with no other identity (hermes_cli.web_server_sessions._session_mutation_context).
CLI_OWNER = {"user_id": "legacy-token-owner", "provider": "session-token"}

# The standalone backend's room store, the gateway's, and the key under which Hermes records who owns a room it
# moved from the one into the other (gateway/hosted_rooms_gateway_import.py).
LEGACY_STORE = "shared-state.db"

GATEWAY_STORE = "state.db"

MOVED_OWNER = "gateway.hosted.owner.v1:"


class StartError(Exception):
    """Why a draft can't start here now: ``unsupported`` (this Hermes has no room service the plugin can use),
    ``elsewhere`` (its service runs in another process) or ``no_room_service`` (Hermes' isn't running)."""

    def __init__(self, code: str, message: str, status: int = 503) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclasses.dataclass(frozen=True)
class Found:
    """The running room service a draft starts in: ``kind`` legacy or canonical, and for a canonical one the
    subject that owns the room and the home whose session authority's it is."""

    kind: str
    service: Any
    subject: str | None
    home: str | None = None


class Hermes:
    """This Hermes' calls for a start, as groups.peer.register makes them (tui_gateway/methods_groups.py), and its
    running room services: the legacy one this process runs (tui_gateway.methods_groups'
    get_hosted_room_service) and the canonical ones, each served profile's session authority's, found from the
    gateway runner the dashboard app keeps (hermes_cli.web_server's app.state.gateway_runner,
    gateway.session_authorities.authority_for_home). A Hermes without RoomLink's calls, or without either
    lookup, can't start rooms with linked people (``unsupported``)."""

    _ROOMLINK = (
        (
            "gateway.hosted_room_peer",
            ("GatewayRoomCatalog", "PROTOCOL_VERSION", "validate_room_link_url"),
        ),
        ("gateway.hosted_rooms", ("local_authority_gateway_id",)),
        ("tui_gateway.hosted_room_peer_http", ("PeerRunsHTTPClient", "PeerRunsHTTPError")),
        ("tui_gateway.hosted_room_peer_transport", ("PeerMemberRoute",)),
    )
    _LEGACY = (("tui_gateway.methods_groups", ("get_hosted_room_service",)),)
    _CANONICAL = (
        ("gateway.session_authorities", ("authority_for_home",)),
        ("gateway.session_identity", ("authenticated_subject",)),
    )
    # Who a request with the dashboard's own token acts as, where Hermes says (0.23 and later): the host's
    # owner, as the rooms Hermes moves into the gateway are owned.
    _OWNER = (("gateway.owner_identity", ("principal_subject",)),)

    def __init__(self, root: Any) -> None:
        self.root = Path(root)
        self._calls: dict[str, Any] | None = None

    def supported(self) -> str | None:
        return None if self._lacking() is None else "unsupported"

    def in_gateway(self) -> bool:
        """Whether this process's dashboard runs in the gateway, whose services a draft from the CLI uses."""
        return self._load()["authority_for_home"] is not None and self._runner() is not None

    def installation(self) -> str:
        return self._call("local_authority_gateway_id")()

    def find(self, where: Mapping[str, Any]) -> Found:
        lacking = self._lacking()
        if lacking is not None:
            raise StartError("unsupported", f"This Hermes has no {lacking}", 501)
        calls = self._load()
        kind = where["kind"]
        runner = self._runner() if calls["authority_for_home"] is not None else None
        if kind == "canonical" or (kind == "any" and runner is not None):
            if calls["authority_for_home"] is None:
                raise StartError(
                    "unsupported",
                    "This Hermes has no gateway.session_authorities.authority_for_home",
                    501,
                )
            if runner is None:
                raise StartError(
                    "elsewhere", "The room's service runs in the gateway, which this process isn't"
                )
            home = Path(where["home"]) if kind == "canonical" else self.root
            authority = calls["authority_for_home"](runner, home)
            service = (
                getattr(authority, "hosted_room_service", None) if authority is not None else None
            )
            if not _running(service):
                raise StartError(
                    "no_room_service", "The gateway's room service for that profile isn't running"
                )
            subject = (
                where["subject"]
                if kind == "canonical"
                else (calls["principal_subject"] or calls["authenticated_subject"])(dict(CLI_OWNER))
            )
            return Found("canonical", service, subject, str(home))
        if calls["get_hosted_room_service"] is None:
            raise StartError(
                "unsupported",
                "This Hermes has no tui_gateway.methods_groups.get_hosted_room_service",
                501,
            )
        service = calls["get_hosted_room_service"]()
        if service is None:
            raise StartError(
                "no_room_service", "Hermes' room service isn't running in this process"
            )
        return Found("legacy", service, None)

    def handed_rooms(self) -> set[str]:
        """The rooms Hermes moved from the root's standalone store (shared-state.db) into the gateway's, fenced
        there: none on a Hermes that doesn't move them, or without that store."""
        source = self.root / LEGACY_STORE
        if not source.is_file():
            return set()
        try:
            module = importlib.import_module("gateway.hosted_rooms_gateway_import")
            return set(module.handed_room_ids(source))
        except (ImportError, AttributeError):
            return set()
        except Exception:
            logger.debug(
                "Linked Rooms couldn't read which rooms Hermes moved into the gateway",
                exc_info=True,
            )
            return set()

    def room_owner(self, room_id: str) -> str | None:
        """Who owns a room Hermes moved into the root gateway's store: the owner the move recorded, else the
        host's owner, whom the move makes every moved room's."""
        try:
            with closing(
                sqlite3.connect(
                    f"file:{urllib.parse.quote(str(self.root / GATEWAY_STORE))}?mode=ro",
                    uri=True,
                    timeout=5,
                )
            ) as conn:
                row = conn.execute(
                    "SELECT value FROM state_meta WHERE key=?", (MOVED_OWNER + room_id,)
                ).fetchone()
            if row is not None and isinstance(row[0], str) and row[0]:
                return row[0]
        except sqlite3.Error:
            pass
        try:
            owner = importlib.import_module("gateway.owner_identity").host_owner_subject()
            return owner if isinstance(owner, str) and owner else None
        except Exception:
            return None

    def catalog(self, value: Any) -> Any:
        return self._call("GatewayRoomCatalog").from_mapping(value)

    def link_url(self, value: str) -> str:
        return self._call("validate_room_link_url")(value)[0]

    def client(self, base_url: str, service: Any) -> Any:
        """A peer runs client keeping its receipts where ``service`` keeps its rooms: its store and placement
        (Hermes' 2026-11-18 canary on), or its database path."""
        make = self._call("PeerRunsHTTPClient")
        if "receipt_store" in inspect.signature(make).parameters:
            return make(
                base_url=base_url,
                api_key="",
                receipt_store=service.store,
                receipt_placement=service.placement,
            )
        return make(base_url=base_url, api_key="", receipt_db_path=service.db_path)

    def route(self, **fields: Any) -> Any:
        return self._call("PeerMemberRoute")(**fields)

    def mark(self, db_path: Any, *, room_id: str, member_id: str, status: str) -> None:
        """A stored route's status, for a service that doesn't keep its routes' itself."""
        hermes_store.room_call(
            importlib.import_module("gateway.hosted_room_links").mark_room_link_status,
            db_path,
            room_id=room_id,
            member_id=member_id,
            status=status,
        )

    @property
    def error(self) -> type:
        return self._call("PeerRunsHTTPError")

    @property
    def protocol_version(self) -> int:
        return self._call("PROTOCOL_VERSION")

    def _call(self, name: str) -> Any:
        value = self._load()[name]
        if value is None:
            raise StartError("unsupported", f"This Hermes has no {name}", 501)
        return value

    def _lacking(self) -> str | None:
        """What this Hermes lacks of what a start needs (RoomLink's calls, and one of the lookups), or None."""
        calls = self._load()
        missing = [
            f"{module_name}.{name}"
            for module_name, names in self._ROOMLINK
            for name in names
            if calls[name] is None
        ]
        if (
            not missing
            and calls["get_hosted_room_service"] is None
            and calls["authority_for_home"] is None
        ):
            missing = [
                "tui_gateway.methods_groups.get_hosted_room_service",
                "gateway.session_authorities.authority_for_home",
            ]
        return ", ".join(missing) or None

    def _load(self) -> dict[str, Any]:
        if self._calls is None:
            calls: dict[str, Any] = {}
            for module_name, names in (
                *self._ROOMLINK,
                *self._LEGACY,
                *self._CANONICAL,
                *self._OWNER,
            ):
                try:
                    module = importlib.import_module(module_name)
                except ImportError:
                    module = None
                calls.update((name, getattr(module, name, None)) for name in names)
            if calls["authenticated_subject"] is None:
                calls["authority_for_home"] = (
                    None  # a canonical lookup without the CLI's owner is none
                )
            self._calls = calls
        return self._calls

    @staticmethod
    def _runner() -> Any:
        """The gateway runner the dashboard app keeps when it runs in the gateway (gateway/run_api.py), or None."""
        app = getattr(sys.modules.get("hermes_cli.web_server"), "app", None)
        return getattr(getattr(app, "state", None), "gateway_runner", None)


def _running(service: Any) -> bool:
    if service is None:
        return False
    try:
        status = service.runtime.status()
    except Exception:
        return False
    return bool(status.get("running")) and not status.get("stopping")
