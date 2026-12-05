"""Persist the installation's own looks and its linked-room looks."""

from __future__ import annotations

import base64
import binascii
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

from . import room_identity

logger = logging.getLogger(__name__)

VERSION = 1

FILE_NAME = "looks.json"

# A picture as Conduit makes one (96 pt square, JPEG), with room to spare: a room's whole set, every agent and
# person, still fits one envelope.
MAX_PICTURE_BYTES = 8 * 1024

# The most profiles one Conduit gives its Hermes looks for.
MAX_AGENTS = 32

_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}\Z")

_PROFILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")

_JPEG, _PNG = b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n"

_thread_lock = threading.Lock()


class LooksError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def look_from(value: Any) -> dict[str, Any] | None:
    """A well-formed look (``{picture, color}``, each null when there is none), or None for anything else. An
    empty one (no picture, no color) is None too: there's nothing to draw."""
    if not isinstance(value, dict) or not set(value) <= {"picture", "color"}:
        return None
    picture, color = value.get("picture"), value.get("color")
    if picture is not None and not _picture(picture):
        return None
    if color is not None and not (isinstance(color, str) and _COLOR.match(color)):
        return None
    if picture is None and color is None:
        return None
    return {"picture": picture, "color": color.upper() if color else None}


def _picture(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > (MAX_PICTURE_BYTES * 4 // 3) + 4:
        return False
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False
    return 0 < len(data) <= MAX_PICTURE_BYTES and (data.startswith(_JPEG) or data.startswith(_PNG))


def own(root: Any) -> dict[str, Any]:
    """How this installation's agents and person look, as its Conduit last gave them."""
    return Store(root).read()["own"]


def put_own(root: Any, body: Any) -> dict[str, Any]:
    """Keeps how this installation's agents and person look: ``agents``, profile to look, and ``person``, a look
    or null. Each one sent takes the place of what was there, and one left out stays as it was: the person's
    picture is theirs on this Hermes, so another of their devices that gives only its bots' looks doesn't take it
    away. A profile or person without a look is drawn as before."""
    if not isinstance(body, dict) or not body or not set(body) <= {"agents", "person"}:
        raise LooksError(
            "bad_looks",
            "Send agents ({profile: {picture, color}}), person ({picture, color} or "
            "null), or both; one left out stays as it was",
        )
    if "agents" in body and body["agents"] is None:
        raise LooksError(
            "bad_looks", "Send agents as {profile: {picture, color}}, {} for none, or leave it out"
        )
    kept = _agents_from(body["agents"]) if "agents" in body else None
    person = body.get("person")
    if person is not None:
        person = look_from(person)
        if person is None:
            raise LooksError(
                "bad_looks",
                f"Your look isn't a picture of at most {MAX_PICTURE_BYTES} bytes (JPEG or "
                "PNG) and a #RRGGBB color",
            )
    with Store(root).update() as state:
        if kept is not None:
            state["own"]["agents"] = kept
        if "person" in body:
            state["own"]["person"] = person
        stored = state["own"]
    return {"agents": sorted(stored["agents"]), "person": stored["person"] is not None}


def you(root: Any) -> dict[str, Any]:
    """The person's own look on this Hermes, as one of their devices last gave it, for each of their Conduits to
    show."""
    return {"person": own(root)["person"]}


def _agents_from(agents: Any) -> dict[str, Any]:
    if not isinstance(agents, dict) or len(agents) > MAX_AGENTS:
        raise LooksError("bad_looks", f"Send looks for at most {MAX_AGENTS} profiles")
    kept: dict[str, Any] = {}
    for profile, value in agents.items():
        if not isinstance(profile, str) or not _PROFILE.match(profile):
            raise LooksError("bad_looks", "A profile's name isn't one Hermes gives")
        if value is None:
            continue
        look = look_from(value)
        if look is None:
            raise LooksError(
                "bad_looks",
                f"{profile}'s look isn't a picture of at most {MAX_PICTURE_BYTES} "
                "bytes (JPEG or PNG) and a #RRGGBB color",
            )
        kept[profile] = look
    return kept


class Store:
    """``<root>/conduit-rooms/looks.json``: ``own``, what this installation's Conduit gave it; ``rooms``, room id to
    Link to what that Link brought; and ``sent``, room id to Link to the digest of the room.looks that went."""

    def __init__(self, root: Any) -> None:
        self.directory = Path(root) / room_identity.DIRECTORY
        self.path = self.directory / FILE_NAME

    def read(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        except OSError as exc:
            raise LooksError(
                "unreadable", f"Couldn't read {self.path} ({exc.strerror or exc})", 500
            ) from None
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError):
            state = None
        if not _well_formed(state):
            # Only looks: drawn as before until they come again.
            logger.warning(
                "Linked Rooms couldn't read %s; rooms draw without other people's looks until they "
                "come again",
                self.path,
            )
            return _empty()
        return state

    @contextmanager
    def update(self) -> Generator[dict[str, Any]]:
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
        encoded = json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"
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
            room_identity._sync_directory(self.directory)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.path.chmod(0o600)


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "own": {"agents": {}, "person": None}, "rooms": {}, "sent": {}}


def _is_look(value: Any, empty: bool = False) -> bool:
    """A look as this file keeps it (None where `empty`), so a pass never meets one that isn't."""
    return (empty and value is None) or (value is not None and look_from(value) == value)


def _well_formed(state: Any) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(state, dict)
        and state.get("version") == VERSION
        and isinstance(state.get("own"), dict)
        and isinstance(state["own"].get("agents"), dict)
        and all(_is_look(look) for look in state["own"]["agents"].values())
        and "person" in state["own"]
        and _is_look(state["own"]["person"], empty=True)
        and isinstance(state.get("rooms"), dict)
        and all(
            isinstance(room, dict)
            and all(
                isinstance(kept, dict)
                and isinstance(kept.get("members"), dict)
                and all(_is_look(look) for look in kept["members"].values())
                and isinstance(kept.get("people"), list)
                and all(
                    isinstance(person, dict)
                    and set(person) == {"name", "poster", "look"}
                    and isinstance(person["name"], str)
                    and isinstance(person["poster"], str)
                    and _is_look(person["look"])
                    for person in kept["people"]
                )
                and "person" in kept
                and _is_look(kept["person"], empty=True)
                for kept in room.values()
            )
            for room in state["rooms"].values()
        )
        and isinstance(state.get("sent"), dict)
        and all(isinstance(links, dict) for links in state["sent"].values())
    )
