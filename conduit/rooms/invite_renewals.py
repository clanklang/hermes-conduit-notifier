"""Renew a joined agent's grant and follow the home's authority epoch."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from . import room_join, room_links
from .invite_locks import _answer_lock
from .invite_state import _queue
from .room_membership import VERSION
from .room_state import Store

logger = logging.getLogger(__name__)
GRANT = "room.grant"
RENEW_S = 12 * 3600
RETRY_S = 60
_RENEW_LATER = {
    "api_server": (RETRY_S, "trying again in a minute"),
    "policy_changed": (RENEW_S, "trying again in 12 hours"),
    "unsupported": (RENEW_S, "trying again in 12 hours"),
}


class Renewals:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float],
        link: Callable[..., Any],
        joiner: Callable[[], Any],
        leave: Callable[..., None],
        tell_once: Callable[..., None],
    ) -> None:
        self.store = store
        self.clock = clock
        self.link = link
        self._joiner = joiner
        self._leave = leave
        self._tell_once = tell_once
        self._api_waits: dict[str, int] = {}

    def renew(self) -> None:
        """Fresh grants for this installation's agents in rooms over Links, each 12 hours after its last (R3,
        R13): one renewer at a time on the installation, under the answer lock, which a pass never waits for."""
        now = int(self.clock())
        due = [
            (key, agent["member_id"])
            for key, invite in sorted(self.store.read()["invites"].items())
            if invite["status"] in ("joined", "started")
            for agent in invite["joined"]
            if _due(agent, now)
        ]
        if not due or not _answer_lock.acquire(blocking=False):
            return
        try:
            with open(self.store.directory / ".answer.lock", "a+b") as handle:
                if not room_links._try_lock(handle):
                    return
                try:
                    for key, member_id in due:
                        self._renew_one(key, member_id)
                finally:
                    room_links._unlock(handle)
        finally:
            _answer_lock.release()

    def _renew_one(self, key: str, member_id: str) -> None:
        """One agent's fresh grant, sent to the home in a room.grant. One that can't be made waits, or stops
        (R3, R16), and never revokes anything; one whose agent went out of the room meanwhile is revoked."""
        now = int(self.clock())
        invite = self.store.read()["invites"].get(key)
        agent = _agent_in(invite, member_id)
        if agent is None or not _due(agent, now) or self._api_waits.get(agent["profile"], 0) > now:
            return
        link_id, room_id, epoch = invite["link"], invite["room_id"], invite["authority_epoch"]
        shown = self.link(link_id)
        if shown is None or shown.get("status") != "linked":
            self._tell_once(
                f"unlinked:{key}",
                "Linked Rooms couldn't renew an agent's grant in room %s: this Hermes "
                "isn't linked with its host any more",
                room_id,
            )
            self._renew_at(key, member_id, None)
            return
        try:
            fresh = self._joiner().renew(agent["grant"], epoch=epoch)
        except room_join.JoinError as exc:
            wait, then = _RENEW_LATER.get(exc.code, (None, "it isn't renewed again"))
            if exc.code == "api_server":
                self._api_waits[agent["profile"]] = now + RETRY_S
            self._tell_once(
                f"renew:{key}:{member_id}:{exc.code}",
                "Linked Rooms couldn't renew an agent's grant in room %s (%s); %s",
                room_id,
                exc.code,
                then,
            )
            self._renew_at(key, member_id, None if wait is None else now + wait)
            return
        except Exception as exc:
            self._tell_once(
                f"renew:{key}:{member_id}:{type(exc).__name__}",
                "Linked Rooms couldn't renew an agent's "
                "grant in room %s (%s); trying again in a minute",
                room_id,
                type(exc).__name__,
            )
            self._renew_at(key, member_id, now + RETRY_S)
            return
        with self.store.update() as state:
            current = _agent_in(state["invites"].get(key), member_id)
            if current is not None and state["invites"][key]["authority_epoch"] != epoch:
                # The room went on at a later epoch while this grant was made (follow_epoch): it's for the
                # one before, which the room's turns no longer carry. The agent stays due, for the new one.
                current["renew_at"] = now
                return
            if current is not None:
                current.update(
                    grant=fresh["grant"],
                    status_expires_at=fresh["status_expires_at"],
                    renew_at=now + RENEW_S,
                )
                # One still to go is older: only the newest goes.
                state["outbox"] = [
                    item
                    for item in state["outbox"]
                    if not (
                        item["kind"] == GRANT
                        and item["link"] == link_id
                        and item["body"].get("room_id") == room_id
                        and item["body"].get("member_id") == member_id
                    )
                ]
                _queue(
                    state,
                    link_id,
                    GRANT,
                    room_id,
                    {
                        "v": VERSION,
                        "room_id": room_id,
                        "member_id": member_id,
                        "grant": fresh["grant"],
                    },
                    now,
                    parts=(member_id, fresh["issued_at"]),
                )
        if current is None:
            # It left the room, or was taken out, while its grant was made: the fresh one goes too.
            self._leave(link_id, {"grant": fresh["grant"]})

    def follow_epoch(self, key: str, epoch: int) -> None:
        """The room at the other end of an invite goes on at a later authority epoch: Hermes moved it into its
        gateway's store (gateway/hosted_rooms_gateway_import.py), and a turn it sends now carries that epoch. The
        invite takes it, and its agents get fresh grants for it on the rooms loop's next pass, which go to the
        home in a room.grant as a renewal's do."""
        now = int(self.clock())
        with self.store.update() as state:
            invite = state["invites"].get(key)
            if invite is None or type(epoch) is not int or epoch <= invite["authority_epoch"]:
                return
            invite["authority_epoch"] = epoch
            for agent in invite["joined"]:
                if agent.get("renew_at") is not None or agent.get("grant"):
                    agent["renew_at"] = now
        logger.info(
            "Linked Rooms' room %s goes on at authority epoch %d: its agents get grants for it",
            key.split("/", 1)[-1],
            epoch,
        )

    def _renew_at(self, key: str, member_id: str, when: int | None) -> None:
        with self.store.update() as state:
            agent = _agent_in(state["invites"].get(key), member_id)
            if agent is not None:
                agent["renew_at"] = when


def _agent_in(invite: dict[str, Any] | None, member_id: str) -> dict[str, Any] | None:
    """An invite's agent still joined to its room, started or not yet."""
    if invite is None or invite["status"] not in ("joined", "started"):
        return None
    return next((agent for agent in invite["joined"] if agent["member_id"] == member_id), None)


def _due(agent: dict[str, Any], now: int) -> bool:
    """Whether an agent's grant is due a renewal: one from before renewals (N5a's) is due now, and one whose
    renewals stopped never."""
    renew_at = agent.get("renew_at", 0)
    return renew_at is not None and renew_at <= now
