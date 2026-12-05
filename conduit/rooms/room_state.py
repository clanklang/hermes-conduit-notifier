"""Persist drafts, invites, and the linked-room outbox."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeGuard

from . import room_identity
from .room_membership import VERSION, RoomsError, _agent, _where

DIRECTORY = room_identity.DIRECTORY


FILE_NAME = "rooms.json"


_TODO_RANK = {"swap": 0, "cut_off": 1, "revoke": 2}


_thread_lock = threading.Lock()


class Store:
    """``<root>/conduit-rooms/rooms.json``."""

    def __init__(self, root: Any) -> None:
        self.directory = Path(root) / DIRECTORY
        self.path = self.directory / FILE_NAME

    def read(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        except OSError as exc:
            raise RoomsError(
                "unreadable", f"Couldn't read {self.path} ({exc.strerror or exc})", 500
            ) from None
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError):
            state = None
        if not _well_formed(state):
            raise RoomsError(
                "unreadable",
                f"{self.path} isn't a rooms file this plugin wrote, so Linked Rooms "
                "can't use the rooms it keeps",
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
    return {"version": VERSION, "drafts": {}, "invites": {}, "installations": {}, "outbox": []}


def _well_formed(state: Any) -> TypeGuard[dict[str, Any]]:
    if (
        not isinstance(state, dict)
        or type(state.get("version")) is not int
        or state["version"] != VERSION
    ):
        return False
    if not all(
        isinstance(state.get(name), kind)
        for name, kind in (
            ("drafts", dict),
            ("invites", dict),
            ("installations", dict),
            ("outbox", list),
        )
    ):
        return False
    return (
        all(_kept_draft(draft) for draft in state["drafts"].values())
        and all(_kept_invite(invite) for invite in state["invites"].values())
        and all(isinstance(value, str) for value in state["installations"].values())
        and all(
            isinstance(item, dict)
            and all(isinstance(item.get(name), str) for name in ("id", "link", "kind"))
            and isinstance(item.get("body"), dict)
            and type(item.get("until")) is int
            for item in state["outbox"]
        )
    )


def _kept_draft(draft: Any) -> bool:
    """A draft with every field the home reads: one without them would stop every start."""
    return (
        isinstance(draft, dict)
        and all(isinstance(draft.get(name), str) for name in ("name", "status", "home_install_id"))
        and all(type(draft.get(name)) is int for name in ("created_at", "expires_at"))
        and isinstance(draft.get("start_now"), bool)
        and isinstance(draft.get("where"), dict)
        and isinstance(draft.get("routes"), dict)
        and isinstance(draft.get("own"), list)
        and all(_agent(agent) for agent in draft["own"])
        and isinstance(draft.get("links"), dict)
        and all(
            isinstance(person, dict)
            and isinstance(person.get("name"), str)
            and isinstance(person.get("status"), str)
            and isinstance(person.get("slots"), list)
            and isinstance(person.get("join"), list)
            and all(
                _agent(agent) and isinstance(agent.get("member_id"), str)
                for agent in person["join"]
            )
            for person in draft["links"].values()
        )
        and (
            draft.get("members") is None
            or (
                isinstance(draft["members"], list)
                and all(
                    _agent(member)
                    and isinstance(member.get("member_id"), str)
                    and (member.get("link") is None or member["link"] in draft["links"])
                    and member.get("status", "in") in ("in", "left", "removed")
                    for member in draft["members"]
                )
            )
        )
        and type(draft.get("attempts")) is int
        and "started_at" in draft
        and "reason" in draft
        and (draft.get("ended_at") is None or type(draft["ended_at"]) is int)
        and "ended_at" in draft
        and (draft.get("started_in") is None or _kept_where(draft["started_in"]))
        and _kept_todos(draft)
        and _kept_copies(draft)
    )


def _kept_where(value: Any) -> bool:
    try:
        _where(value)
    except RoomsError:
        return False
    return True


def _kept_todos(draft: dict[str, Any]) -> bool:
    """A started draft's route changes, each for one of its linked members."""
    todos = draft.get("route_todo", {})
    linked = {
        member["member_id"] for member in draft["members"] or () if member.get("link") is not None
    }
    return isinstance(todos, dict) and all(
        member_id in linked
        and isinstance(todo, dict)
        and todo.get("do") in _TODO_RANK
        and type(todo.get("tries")) is int
        for member_id, todo in todos.items()
    )


def _kept_copies(draft: dict[str, Any]) -> bool:
    """A started draft's copies (room_copies), each for one of its Links."""
    copies = draft.get("copies", {})
    return isinstance(copies, dict) and all(
        link_id in draft["links"]
        and isinstance(copy, dict)
        and type(copy.get("acked")) is int
        and (copy.get("state") is None or isinstance(copy["state"], str))
        and (
            copy.get("sent") is None
            or (
                isinstance(copy["sent"], dict)
                and all(type(copy["sent"].get(name)) is int for name in ("to", "tries"))
                and isinstance(copy["sent"].get("digest"), str)
                and isinstance(copy["sent"].get("at"), (int, float))
            )
        )
        for link_id, copy in copies.items()
    )


def _kept_invite(invite: Any) -> bool:
    return (
        isinstance(invite, dict)
        and all(
            isinstance(invite.get(name), str)
            for name in (
                "link",
                "room_id",
                "name",
                "from",
                "status",
                "home_install_id",
                "authority_gateway_id",
            )
        )
        and all(
            type(invite.get(name)) is int
            for name in ("expires_at", "received_at", "authority_epoch")
        )
        and all(
            isinstance(invite.get(name), list) for name in ("people", "agents", "slots", "joined")
        )
        and all(
            _agent(agent)
            and isinstance(agent.get("member_id"), str)
            and (agent.get("renew_at") is None or type(agent["renew_at"]) is int)
            for agent in invite["joined"]
        )
        and isinstance(invite.get("gone", []), list)
        and all(
            _agent(agent)
            and isinstance(agent.get("member_id"), str)
            and isinstance(agent.get("reason"), str)
            for agent in invite.get("gone", [])
        )
        and "members" in invite
        and "started_at" in invite
        and "reason" in invite
        and "ended_at" in invite
        and (invite["ended_at"] is None or type(invite["ended_at"]) is int)
    )
