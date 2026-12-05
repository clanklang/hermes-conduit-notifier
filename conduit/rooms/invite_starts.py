"""Start draft rooms and keep their member routes current."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Any, cast

from . import room_bridge, room_copies, room_links, room_start
from .invite_locks import _start_lock
from .invite_state import _joined, _queue, _todo
from .room_membership import MAX_AGENTS, VERSION
from .room_state import Store

logger = logging.getLogger(__name__)

START = "room.start"
START_TRIES = 3


class Starts:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float],
        starter: Callable[[], Any],
        tell_once: Callable[..., None],
    ) -> None:
        self.store = store
        self.clock = clock
        self._starter = starter
        self._tell_once = tell_once

    @property
    def starter(self) -> Any:
        return self._starter()

    def start_ready(self) -> None:
        """Starts each draft that's ready: everyone answered, or Start now; then makes the route changes waiting
        in started rooms. One process at a time on this installation, whichever loop gets there first."""
        directory = self.store.directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not _start_lock.acquire(blocking=False):
            return
        try:
            with open(directory / ".start.lock", "a+b") as handle:
                if not room_links._try_lock(handle):
                    return
                try:
                    now = int(self.clock())
                    for room_id, draft in sorted(
                        self.store.read()["drafts"].items(),
                        key=lambda item: (item[1]["created_at"], item[0]),
                    ):
                        if draft["status"] == "starting" or (
                            draft["status"] == "waiting"
                            and now < draft["expires_at"]
                            and (
                                draft["start_now"]
                                or all(
                                    person["status"] != "waiting"
                                    for person in draft["links"].values()
                                )
                            )
                        ):
                            self._start(room_id)
                    self._routes()
                finally:
                    room_links._unlock(handle)
        finally:
            _start_lock.release()

    def follow_gateway(self) -> None:
        """Rooms go where the gateway keeps them. A room a separate dashboard started in the legacy service is
        moved into the root gateway's store when the gateway starts, and frozen where it was
        (gateway/hosted_rooms_gateway_import.py): its draft follows it, so its copies, posts and route changes
        reach the room that goes on. A draft still waiting to start there starts in the gateway's service
        instead, while the gateway's rooms loop runs."""
        drafts = self.store.read()["drafts"]
        started = [room_id for room_id, draft in drafts.items() if _in_legacy(draft)]
        waiting = [
            room_id
            for room_id, draft in drafts.items()
            if draft["status"] == "waiting" and draft["where"].get("kind") == "legacy"
        ]
        moved: dict[str, dict[str, Any]] = {}
        for room_id in started:
            try:
                where = self.starter.moved(room_id)
            except Exception:
                where = None
            if where is not None:
                moved[room_id] = where
        if waiting:
            try:
                to_gateway = self.starter.gateway_runs_rooms()
            except Exception:
                to_gateway = False
            if not to_gateway:
                waiting = []
        if not moved and not waiting:
            return
        with self.store.update() as state:
            for room_id, where in moved.items():
                draft = state["drafts"].get(room_id)
                if draft is not None and _in_legacy(draft):
                    draft["started_in"] = where
                    # A route given as Hermes moved the room went to the frozen copy only: each live one is
                    # made again where the room goes on, unless the move took it along.
                    for member_id, route in sorted(draft["routes"].items()):
                        if route == "live":
                            _todo(draft, member_id, "swap", unseen=True)
                    logger.info(
                        "Linked Rooms follows room %s into the gateway's store, where Hermes moved it",
                        room_id,
                    )
            for room_id in waiting:
                draft = state["drafts"].get(room_id)
                if (
                    draft is not None
                    and draft["status"] == "waiting"
                    and draft["where"].get("kind") == "legacy"
                ):
                    draft["where"] = {"kind": "any"}

    def _start(self, room_id: str) -> None:
        draft = self.store.read()["drafts"][room_id]
        try:
            found = self.starter.find(draft["where"])
        except room_start.StartError as exc:
            if exc.code == "unsupported":
                self._tell_once(
                    exc.code,
                    "Linked Rooms can't start rooms with linked people on this Hermes: it "
                    "has no room service the plugin can use (%s)",
                    exc,
                )
            elif exc.code != "elsewhere":
                self._tell_once(
                    exc.code,
                    "Linked Rooms will start rooms with linked people once Hermes' room "
                    "service runs (%s)",
                    exc,
                )
            return
        if draft["members"] is None and not self._settle_members(room_id, draft, found):
            return
        draft = self.store.read()["drafts"][room_id]
        if draft["status"] != "starting":
            return
        try:
            self.starter.create(
                found, room_id=room_id, name=draft["name"], members=self._roster(draft)
            )
        except Exception as exc:
            logger.warning(
                "Linked Rooms couldn't create room %s in Hermes' room service (%s)",
                room_id,
                type(exc).__name__,
            )
            with self.store.update() as state:
                draft = state["drafts"][room_id]
                draft["attempts"] += 1
                if draft["attempts"] >= START_TRIES:
                    end(state, room_id, "start_failed", int(self.clock()))
            return
        routes = {}
        for member in draft["members"]:
            if member["link"] is None:
                continue
            agent = _joined(draft, member)
            try:
                self.starter.register(
                    found,
                    room_id=room_id,
                    home_install_id=draft["home_install_id"],
                    link_id=member["link"],
                    agent=agent,
                )
                routes[member["member_id"]] = "live"
            except Exception as exc:
                logger.warning(
                    "Linked Rooms couldn't give %s's agent in room %s its route (%s); it's cut off",
                    member["link"],
                    room_id,
                    type(exc).__name__,
                )
                routes[member["member_id"]] = "cut_off"
        now = int(self.clock())
        with self.store.update() as state:
            draft = state["drafts"][room_id]
            if draft["status"] != "starting":
                return  # Hermes disbanded it meanwhile
            draft.update(
                status="started", started_at=now, routes=routes, started_in=_started_in(found)
            )
            members = [
                {
                    "member_id": member["member_id"],
                    "handle": member["handle"],
                    "display_name": member["display_name"],
                    "owner": None
                    if member["link"] is None
                    else draft["links"][member["link"]]["name"],
                }
                for member in draft["members"]
            ]
            seated = {member["link"] for member in draft["members"]} | set(
                room_copies.just_me(draft)
            )
            for link_id, person in draft["links"].items():
                if person["status"] == "joined" and link_id in seated:
                    body = {"v": VERSION, "room_id": room_id, "started_at": now, "members": members}
                    if person.get("just_me") is True:
                        body["you"] = person["name"]
                elif person["status"] == "declined":
                    continue
                else:
                    body = {
                        "v": VERSION,
                        "room_id": room_id,
                        "cancelled": True,
                        "reason": "refused"
                        if person["status"] == "joined"
                        else "started_without_you",
                    }
                _queue(state, link_id, START, room_id, body, now)

    def _settle_members(self, room_id: str, draft: dict[str, Any], found: room_start.Found) -> bool:
        """Who the room starts with: this installation's agents, then each joined agent its Hermes didn't
        refuse at the probe, with handles made unique (plan ruling 3). False when the start waits (for the
        bridge) or the room has too few agents to start (it ends)."""
        kept: list[dict[str, Any]] = []
        for link_id, person in draft["links"].items():
            if person["status"] != "joined":
                continue
            for agent in person["join"]:
                try:
                    answer = self.starter.probe(
                        found,
                        room_id=room_id,
                        home_install_id=draft["home_install_id"],
                        link_id=link_id,
                        agent=agent,
                    )
                except room_bridge.BridgeError as exc:
                    self._tell_once(
                        f"bridge:{room_id}",
                        "Linked Rooms will start room %s once its bridge listens (%s)",
                        room_id,
                        exc.code,
                    )
                    return False
                if answer == room_start.REFUSED:
                    logger.info(
                        "Linked Rooms left an agent of %s's out of room %s: their Hermes refused its "
                        "grant, or its catalog changed",
                        person["name"],
                        room_id,
                    )
                else:
                    kept.append({**agent, "link": link_id})
        own = [
            {
                "member_id": agent["profile"],
                "profile": agent["profile"],
                "handle": agent["handle"],
                "display_name": agent["display_name"],
                "link": None,
            }
            for agent in draft["own"]
        ]
        used: set[str] = set()
        members = []
        for member in [*own, *kept]:
            handle = _unique(cast(str, member["handle"]), used)
            used.add(handle.casefold())
            members.append(
                {
                    "member_id": member["member_id"],
                    "profile": member["profile"],
                    "handle": handle,
                    "display_name": member["display_name"],
                    "link": member["link"],
                    "status": "in",
                }
            )
        now = int(self.clock())
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            if draft is None or draft["status"] != "waiting":
                return False
            if len(members) < 2:
                end(state, room_id, "too_few", now)
                return False
            draft.update(status="starting", members=members)
        return True

    def _roster(self, draft: dict[str, Any]) -> list[dict[str, Any]]:
        """The members as Hermes' create_room takes them: a linked agent's target is its Link's peer, its
        Hermes' installation and its catalog's digest."""
        roster = []
        for member in draft["members"]:
            entry = {
                name: member[name] for name in ("member_id", "profile", "handle", "display_name")
            }
            if member["link"] is not None:
                catalog = _joined(draft, member)["catalog"]
                entry["target"] = {
                    "kind": "peer",
                    "peer_id": peer_id(member["link"]),
                    "installation_id": catalog["installation_id"],
                    "profile": member["profile"],
                    "capability_digest": catalog["catalog_digest"],
                }
            roster.append(entry)
        return roster

    # --- While a room goes on (N5b) ------------------------------------------------------

    def _routes(self) -> None:
        """The route changes waiting in started rooms (R15), each in the room service its room started in (R5): a
        member's fresh grant, or a member that left or was taken out cut off. One that fails is tried on the next
        passes, START_TRIES times in all."""
        for room_id, draft in sorted(self.store.read()["drafts"].items()):
            if draft["status"] != "started" or not draft.get("route_todo"):
                continue
            where = draft.get("started_in") or draft["where"]
            try:
                found = self.starter.find(where)
            except room_start.StartError:
                continue  # its service runs in another process, or isn't running yet
            for member_id in sorted(draft["route_todo"]):
                self._route(room_id, member_id, found, where)

    def _route(
        self, room_id: str, member_id: str, found: room_start.Found, where: dict[str, Any]
    ) -> None:
        """The change waiting for a member's route as it is when its turn comes, not as the pass read it (R23): a
        leave, a take-out or the end since stops a fresh grant, and one that comes while it's made has its own
        change made after it."""
        draft = self.store.read()["drafts"].get(room_id)
        todo = (
            draft.get("route_todo", {}).get(member_id)
            if draft is not None and draft["status"] == "started"
            else None
        )
        if todo is None or (draft.get("started_in") or draft["where"]) != where:
            return  # made meanwhile, the room ended, or it moved: the next pass finds where it is
        member = next(each for each in draft["members"] if each["member_id"] == member_id)
        agent = _joined(draft, member)
        failed = None
        try:
            if todo["do"] == "swap":
                self.starter.swap(
                    found,
                    room_id=room_id,
                    home_install_id=draft["home_install_id"],
                    link_id=member["link"],
                    agent=agent,
                    registered=draft["routes"].get(member_id) == "live" and not todo.get("unseen"),
                )
            elif todo["do"] == "revoke":
                self.starter.revoke(found, room_id=room_id, member_id=member_id)
            else:
                self.starter.cut_off(found, room_id=room_id, member_id=member_id)
        except Exception as exc:
            failed = type(exc).__name__
        with self.store.update() as state:
            draft = state["drafts"].get(room_id)
            todos = draft.get("route_todo", {}) if draft is not None else {}
            current = todos.get(member_id)
            moved = draft is not None and (draft.get("started_in") or draft["where"]) != where
            if (
                current is None
                or moved
                or current["do"] != todo["do"]
                or current.get("unseen") != todo.get("unseen")
                or (todo["do"] == "swap" and _joined(draft, member)["grant"] != agent["grant"])
            ):
                return  # another change came meanwhile: the next pass makes it
            if failed is None:
                draft["routes"][member_id] = "live" if todo["do"] == "swap" else "cut_off"
                del todos[member_id]
            else:
                current["tries"] += 1
                if current["tries"] >= START_TRIES:
                    del todos[member_id]
                    if todo.get("unseen"):
                        # The room's service may not have its route at all: it's shown cut off, and the
                        # member's next fresh grant gives it there as at a start.
                        draft["routes"][member_id] = "cut_off"
                        logger.warning(
                            "Linked Rooms couldn't give member %s its route in room %s where Hermes "
                            "moved it (%s); it's cut off until its next grant",
                            member_id,
                            room_id,
                            failed,
                        )
                    elif todo["do"] == "swap":
                        logger.warning(
                            "Linked Rooms couldn't give member %s in room %s its fresh grant (%s); its "
                            "route keeps the one it has",
                            member_id,
                            room_id,
                            failed,
                        )
                    else:
                        logger.warning(
                            "Linked Rooms couldn't cut off member %s in room %s (%s); its Hermes refuses "
                            "its turns instead",
                            member_id,
                            room_id,
                            failed,
                        )
            if not todos:
                draft.pop("route_todo", None)


def peer_id(link_id: str) -> str:
    """The peer a Link's agents are in a room this Hermes hosts (their target's ``peer_id``, which Hermes logs
    as their messages' connection): the slots' prefix, since a Link's id isn't one of Hermes' identifiers."""
    return f"l{hashlib.sha256(link_id.encode('utf-8')).hexdigest()[:12]}"


def _unique(handle: str, used: set[str]) -> str:
    """``handle``, or with ``-2``, ``-3``... when the room has it already (casefolded, as Hermes' are)."""
    if handle.casefold() not in used:
        return handle
    for n in range(2, MAX_AGENTS + 2):
        suffix = f"-{n}"
        candidate = f"{handle[: 64 - len(suffix)]}{suffix}"
        if candidate.casefold() not in used:
            return candidate
    raise AssertionError("a room has at most six agents")


def end(state: dict[str, Any], room_id: str, reason: str, now: int) -> None:
    """A draft that won't start, and everyone who answered or hasn't told so."""
    draft = state["drafts"][room_id]
    draft.update(status="ended", reason=reason, ended_at=now)
    for link_id, person in draft["links"].items():
        if person["status"] != "declined":
            _queue(
                state,
                link_id,
                START,
                room_id,
                {"v": VERSION, "room_id": room_id, "cancelled": True, "reason": reason},
                now,
            )


def _in_legacy(draft: dict[str, Any]) -> bool:
    """Whether a started room is in the legacy service: where it started, or, for one started before the
    plugin kept that, where its draft said."""
    return (
        draft["status"] == "started"
        and (draft.get("started_in") or draft["where"]).get("kind") == "legacy"
    )


def _started_in(found: room_start.Found) -> dict[str, Any] | None:
    """Where a room started, so its route changes go to the same room service (R5); None for a canonical one
    whose home isn't known, whose changes go where its draft said."""
    if found.kind != "canonical":
        return {"kind": "legacy"}
    if (
        isinstance(found.home, str)
        and found.home
        and isinstance(found.subject, str)
        and found.subject
    ):
        return {"kind": "canonical", "home": found.home, "subject": found.subject}
    return None
