"""Persist installation links and their mailbox queue."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeGuard

from ... import sealing  # ty: ignore[import-not-found]
from . import room_identity

logger = logging.getLogger(f"{__package__}.room_links")

DIRECTORY = room_identity.DIRECTORY


FILE_NAME = "links.json"


VERSION = 1


_KEY = re.compile(r"^[A-Za-z0-9_-]{43}\Z")


_thread_lock = threading.Lock()


class LinkError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _Store:
    def __init__(self, root: Path) -> None:
        self.directory = root / DIRECTORY
        self.path = self.directory / FILE_NAME

    def read(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        except OSError as exc:
            raise LinkError(
                "unreadable",
                f"Couldn't read {self.path} ({exc.strerror or exc}), so Linked Rooms "
                "can't use its Links until it can",
                500,
            ) from None
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError):
            state = None
        if not _well_formed(state):
            raise LinkError(
                "unreadable",
                f"{self.path} isn't a links file this plugin wrote, so Linked Rooms "
                "can't use its Links. Moving it aside ends them on this side: each "
                "person links again",
                500,
            )
        return state

    @contextmanager
    def update(self) -> Generator[dict[str, Any]]:
        """The state to change, saved when the block ends without raising."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        lock_path = self.directory / f".{FILE_NAME}.lock"
        with _thread_lock, open(lock_path, "a+b") as handle, room_identity._exclusive(handle):
            state = self.read()
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        encoded = (
            json.dumps(state, separators=(",", ":"), sort_keys=True, ensure_ascii=False) + "\n"
        )
        # A fresh, unguessable file (mkstemp opens it O_EXCL, mode 0600).
        descriptor, name = tempfile.mkstemp(
            prefix=f".{FILE_NAME}.", suffix=".tmp", dir=self.directory
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.path.chmod(0o600)
        room_identity._sync_directory(self.directory)


def _empty() -> dict[str, Any]:
    return {
        "version": VERSION,
        "mailbox": {},
        "invites": {},
        "links": {},
        "outbox": [],
        "cleanup": [],
    }


def _well_formed(state: Any) -> TypeGuard[dict[str, Any]]:
    if not isinstance(state, dict) or state.get("version") != VERSION:
        return False
    if not all(
        isinstance(state.get(name), kind)
        for name, kind in (
            ("mailbox", dict),
            ("invites", dict),
            ("links", dict),
            ("outbox", list),
            ("cleanup", list),
        )
    ):
        return False
    return (
        all(
            isinstance(link, dict)
            and all(
                isinstance(link.get(name), str)
                for name in (
                    "name",
                    "sign",
                    "seal",
                    "inbox",
                    "mailbox",
                    "status",
                    "role",
                    "send_token",
                    "my_token",
                )
            )
            and _public_key(link["sign"]) is not None
            and _public_key(link["seal"]) is not None
            and isinstance(link.get("created_at"), int)
            and isinstance(link.get("seen", {}), dict)
            for link in state["links"].values()
        )
        and all(
            isinstance(invite, dict)
            and isinstance(invite.get("token"), str)
            and isinstance(invite.get("name"), str)
            and isinstance(invite.get("expires_at"), int)
            for invite in state["invites"].values()
        )
        and all(
            isinstance(item, dict)
            and isinstance(item.get("until"), int)
            and isinstance(item.get("body"), dict)
            and all(
                isinstance(item.get(name), str)
                for name in ("id", "kind", "link", "mailbox", "inbox", "sign", "seal", "token")
            )
            for item in state["outbox"]
        )
        and all(
            isinstance(item, dict)
            and isinstance(item.get("sender"), str)
            and isinstance(item.get("until"), int)
            for item in state["cleanup"]
        )
    )


def _public_key(value: Any) -> bytes | None:
    if not isinstance(value, str) or not _KEY.match(value):
        return None
    raw = sealing.unb64u(value, LinkError)
    return raw if len(raw) == room_identity.KEY_BYTES and sealing.b64u(raw) == value else None
