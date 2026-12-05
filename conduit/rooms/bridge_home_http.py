"""Serve the home bridge on a local HTTP port."""

from __future__ import annotations

import http.server
import json
import logging
import socketserver
import sys
import threading
from collections.abc import Callable
from typing import Any, cast

from . import room_bridge
from .bridge_home_protocol import _error

logger = logging.getLogger(__name__)

# The first free one, kept in bridge.json from then on.
PORTS = range(8700, 8800)

MAX_WAITING = 16

REQUEST_TIMEOUT_S = 10

MAX_BODY_BYTES = 1024 * 1024


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ConduitRoomBridge/1"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_S

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _serve(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            status, answer = 400, _error("invalid_request")
        elif length > MAX_BODY_BYTES:
            status, answer = 413, _error("request_too_large")
        else:
            body = self.rfile.read(length) if length else b""
            status, answer = cast(_Server, self.server).answer(
                self.command, self.path, self.headers, body
            )
        # ASCII, so a lone surrogate from the member goes as its escape.
        raw = json.dumps(answer, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:
        pass  # its lines would name every request; the bridge logs what matters


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # Each Link's waiting requests, and Hermes' status reads besides.
    request_queue_size = 4 * MAX_WAITING

    def __init__(self, port: int, answer: Callable[..., tuple[int, dict]]) -> None:
        self.answer = answer
        super().__init__(("127.0.0.1", port), _Handler)

    def server_bind(self) -> None:
        # HTTPServer's own looks the host's name up, which can take seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug(
            "Linked Rooms' bridge dropped a connection (%s)", type(sys.exc_info()[1]).__name__
        )


class Listener:
    def __init__(
        self,
        store: room_bridge.Store,
        ports: range,
        leased: Callable[[], bool],
        clock: Callable[[], float],
        answer: Callable[..., tuple[int, dict]],
    ) -> None:
        self.store, self.ports, self.leased, self.clock, self.answer = (
            store,
            ports,
            leased,
            clock,
            answer,
        )
        self.port: int | None = None
        self.server: _Server | None = None
        self.serving_since = 0.0
        self._serve_lock = threading.Lock()

    def serve(self) -> int | None:
        """Starts the server, if it isn't running: its port. That's the one
        bridge.json keeps while it's free, so rooms' routes outlive
        restarts, otherwise the next free one, kept from then on. None once
        the lease has gone meanwhile: the process that takes it serves."""
        with self._serve_lock:
            if self.server is not None and self.port is not None:
                return self.port
            if not self.leased():
                return None
            kept = self.store.read()["home"]["port"]
            order = ([kept] if kept in self.ports else []) + [
                port for port in self.ports if port != kept
            ]
            server = None
            for port in order:
                try:
                    server = _Server(port, self.answer)
                except OSError:
                    continue
                break
            if server is None:
                raise room_bridge.BridgeError(
                    "no_port",
                    f"Linked Rooms' bridge found no free port from {self.ports[0]} to {self.ports[-1]}",
                    503,
                )
            port = server.server_address[1]
            if port != kept:
                if kept in self.ports:
                    # N5 points the rooms' routes at the new one.
                    logger.info("Linked Rooms' bridge took port %d: %d was taken", port, kept)
                with self.store.update() as state:
                    state["home"]["port"] = port
            self.serving_since = self.clock()
            self.server, self.port = server, port
            threading.Thread(
                target=server.serve_forever, name="conduit-room-bridge-server", daemon=True
            ).start()
            return port

    def close(self) -> None:
        """Stops the server, if it's running: once this returns, its port is
        free, whichever caller stopped it (a watch and the lease's handoff
        may both)."""
        with self._serve_lock:
            server, self.server, self.port = self.server, None, None
            if server is not None:
                server.shutdown()
                server.server_close()
