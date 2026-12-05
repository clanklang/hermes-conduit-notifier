"""Send local member bridge requests to Hermes."""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

API_TIMEOUT_S = 10.0

MAX_ANSWER_BYTES = 16 * 1024 * 1024

MAX_REFUSAL_BYTES = 64 * 1024


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


# This Hermes' own API server, never through a proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)


class LocalAPI:
    def __init__(
        self,
        root: Path,
        url: Callable[[str], str] | None,
        timeout: float,
        tell_once: Callable[..., None],
    ) -> None:
        self.root = root
        self.api_url = url if url is not None else self._local_api_url
        self.api_timeout = timeout
        self._tell_once = tell_once
        self._hermes: Any = None

    def call(
        self,
        profile: str,
        method: str,
        path: str,
        grant: str,
        *,
        key: str | None = None,
        body: dict | None = None,
    ) -> tuple[int | None, dict]:
        """This Hermes' answer to one request for a room: its status and JSON
        object, or None and {} when it didn't answer, a 2xx without a JSON
        object in it included."""
        try:
            base = self.api_url(profile)
        except Exception as exc:
            self._tell_once(
                ("api", type(exc).__name__),
                "Linked Rooms couldn't find this Hermes' API server (%s)",
                getattr(exc, "code", type(exc).__name__),
            )
            return None, {}
        headers = {"Authorization": f"HermesRoom {grant}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        try:
            request = urllib.request.Request(
                f"{base.rstrip('/')}{path}", data=data, method=method, headers=headers
            )
            with _opener.open(request, timeout=self.api_timeout) as answer:
                status, raw = answer.status, answer.read(MAX_ANSWER_BYTES + 1)
        except urllib.error.HTTPError as error:
            status = error.code
            try:
                raw = error.read(MAX_REFUSAL_BYTES)
            except (OSError, http.client.HTTPException):
                raw = b""
            finally:
                error.close()
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as error:
            logger.debug(
                "Linked Rooms couldn't reach this Hermes' API server (%s)", type(error).__name__
            )
            return None, {}
        if len(raw) > MAX_ANSWER_BYTES:
            return None, {}
        try:
            parsed = json.loads(raw) if raw else None
        except (ValueError, RecursionError):
            parsed = None
        if not isinstance(parsed, dict):
            # A refusal is one by its status alone; a 2xx is nothing without its answer.
            return (None, {}) if 200 <= status < 300 else (status, {})
        return status, parsed

    def _local_api_url(self, profile: str) -> str:
        from . import room_setup

        if self._hermes is None:
            self._hermes = room_setup.Hermes.load()
        return room_setup.local_api_url(self._hermes, self.root, profile)
