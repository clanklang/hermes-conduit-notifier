"""Expire home run state and retry stops and revokes."""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable, Mapping
from typing import Any

from . import room_bridge, room_links
from .bridge_home_protocol import (
    _admission_status,
    _Answered,
    _apply,
    _Asked,
    _Asking,
    _digest,
    _error,
    _is_run_id,
    _outgoing,
    _shown,
    _status,
    _take,
    _takes,
)

logger = logging.getLogger(__name__)

KEPT_S = 3600
SILENT_S = 180
CAP_S = 12 * 60
OUTBOX_S = 3600
SILENT = "{name}'s Hermes stopped answering during this turn."
CAPPED = "This turn ran past 12 minutes on {name}'s Hermes."
MAX_EARLY = 256
UNANSWERED = "{name}'s Hermes didn't answer."


def unanswered(store: room_bridge.Store, now: float, asking: _Asking, key: str) -> tuple[int, dict]:
    """Hermes' recovery of a dispatch the member left unanswered (or
    answered 5xx) twice: a run of this side's own, which reads failed.
    Hermes holds the room until the recovery succeeds, and asking the
    member again could start a turn the room has moved past; what it
    missed, it drops. Kept as an admission, so asking again gets it."""
    run_id = f"unanswered_{secrets.token_hex(12)}"
    with store.update() as state:
        home = state["home"]
        kept = home["kept"].get(f"{asking.link}/{key}")
        if kept is None:
            kept = home["kept"][f"{asking.link}/{key}"] = {
                "run": run_id,
                "status": "started",
                "at": now,
                "profile": asking.profile,
                "grants": [asking.digest],
                "own": True,
            }
            home["runs"][f"{asking.link}/{run_id}"] = {
                "link": asking.link,
                "run": run_id,
                "profile": asking.profile,
                "grant": asking.grant,
                "grants": [asking.digest],
                "name": asking.name,
                "admitted": now,
                "heard": now,
                "seq": 0,
                "shown": {"status": "failed", "error": UNANSWERED.format(name=asking.name)},
                "ended": now,
            }
            logger.info(
                "Linked Rooms' bridge settled a turn over Link %s as unanswered", asking.link
            )
        elif not _takes(kept, asking):
            # Kept meanwhile, for another grant.
            raise _Answered(503, _error("member_unavailable"))
    return 202, {
        "run_id": kept["run"],
        "status": kept["status"],
        "replayed": kept["run"] != run_id,
    }


def refreshed(store: room_bridge.Store, asking: _Asking, grant: Any) -> None:
    """A grant the member gave in place of the request's: what took the
    request's grant takes it too. A refreshed grant keeps the scope."""
    if (
        asking.scope is None
        or not isinstance(grant, str)
        or room_bridge.grant_scope(grant) != asking.scope
    ):
        return
    digest = _digest(grant)
    with store.update() as state:
        for entries in (state["home"]["runs"], state["home"]["kept"]):
            for name, entry in entries.items():
                if name.startswith(f"{asking.link}/") and _takes(entry, asking):
                    _take(entry, digest)


class Statuses:
    def __init__(
        self, store: room_bridge.Store, clock: Callable[[], float], monotonic: Callable[[], float]
    ) -> None:
        self.store = store
        self.clock = clock
        self.monotonic = monotonic
        self._lock = threading.Lock()
        # A status can arrive before its admission response.
        self._early: dict[tuple[str, str], tuple[float, int, dict]] = {}

    def forget(self, now: float, age: float) -> None:
        with self._lock:
            self._early = {
                key: early for key, early in self._early.items() if now - early[0] <= age
            }

    def record(self, asked: _Asked, body: dict, run: dict | None) -> None:
        """What a 2xx answer tells this side: an admission's run, and the
        admission for Hermes' retry; or the status of a run it read."""
        if asked.asking.scope is None or asked.route not in ("dispatch", "read"):
            return
        run_id = body.get("run_id")
        if not _is_run_id(run_id) or (asked.route == "read" and run_id != asked.run):
            return
        source = run if asked.route == "dispatch" else body
        shown = (
            _shown(source)
            if isinstance(source, Mapping) and source.get("run_id") == run_id
            else None
        )
        if shown is None and asked.route == "read":
            return
        with self._lock:
            early = self._early.pop((asked.asking.link, run_id), None)
        asking, now = asked.asking, self.clock()
        with self.store.update() as state:
            home = state["home"]
            key = f"{asking.link}/{run_id}"
            if key in home["runs"]:
                if home["runs"][key]["profile"] == asking.profile:
                    # The member took this grant for the run.
                    _take(home["runs"][key], asking.digest)
            else:
                record: dict[str, Any] = {
                    "link": asking.link,
                    "run": run_id,
                    "profile": asking.profile,
                    "grant": asking.grant,
                    "grants": [asking.digest],
                    "name": asking.name,
                    "admitted": now,
                    "heard": now,
                    "seq": 0,
                    "shown": shown or {"status": "queued"},
                    "ended": None,
                }
                home["runs"][key] = record
                if record["shown"]["status"] in room_bridge.ENDED:
                    record["ended"] = now
                if early is not None:
                    _apply(record, early[1], early[2], now)
                kept = (
                    home["kept"].get(f"{asking.link}/{asked.key}")
                    if asked.route == "dispatch"
                    else None
                )
                if kept is not None and kept["own"] and record["ended"] is None:
                    # Hermes has settled the turn as unanswered: the member's run stops.
                    record.update(shown={"status": "cancelled"}, ended=now)
                    home["outbox"].append(
                        _outgoing(
                            asking.link,
                            asking.profile,
                            f"/v1/runs/{run_id}/stop",
                            asking.grant,
                            now,
                        )
                    )
            if asked.route == "dispatch" and asked.key is not None:
                kept = home["kept"].setdefault(
                    f"{asking.link}/{asked.key}",
                    {
                        "run": run_id,
                        "status": _admission_status(body),
                        "at": now,
                        "profile": asking.profile,
                        "grants": [],
                        "own": False,
                    },
                )
                if (kept["run"], kept["profile"]) == (run_id, asking.profile):
                    _take(kept, asking.digest)

    def on_status(self, received: room_links.Received) -> None:
        """A roomlink.status: a run's status as the member shows it, newer
        than the last one by its seq."""
        found = _status(received.body)
        if found is None:
            logger.info(
                "Linked Rooms' bridge dropped a roomlink.status from Link %s that isn't one",
                received.link_id,
            )
            return
        run_id, seq, shown = found
        now = self.clock()
        with self.store.update() as state:
            run = state["home"]["runs"].get(f"{received.link_id}/{run_id}")
            if run is not None:
                _apply(run, seq, shown, now)
                return
        with self._lock:
            key = (received.link_id, run_id)
            known = self._early.get(key)
            if known is None and len(self._early) >= MAX_EARLY:
                return
            if known is None or seq > known[1]:
                self._early[key] = (self.monotonic(), seq, shown)


def expire(store: room_bridge.Store, now: float, serving_since: float) -> None:
    """Expire retained bridge state and stop runs that outlast their member."""
    with store.update() as state:
        home = state["home"]
        for run in home["runs"].values():
            if run["ended"] is not None:
                continue
            if now - run["admitted"] >= CAP_S:
                why = CAPPED
            elif now - max(run["heard"], serving_since) >= SILENT_S:
                # Counted from when this side was there to hear it.
                why = SILENT
            else:
                continue
            run.update(shown={"status": "failed", "error": why.format(name=run["name"])}, ended=now)
            home["outbox"].append(
                _outgoing(
                    run["link"],
                    run["profile"],
                    f"/v1/runs/{run['run']}/stop",
                    run["grant"],
                    now,
                )
            )
        home["runs"] = {
            key: run
            for key, run in home["runs"].items()
            if run["ended"] is None or now - run["ended"] <= KEPT_S
        }
        home["kept"] = {
            key: kept for key, kept in home["kept"].items() if now - kept["at"] <= KEPT_S
        }
        home["outbox"] = [item for item in home["outbox"] if now - item["at"] <= OUTBOX_S]


def flush(store: room_bridge.Store, links: Callable[..., Any], send: Callable[..., Any]) -> None:
    """Sends the stops and revokes waiting: each goes once the mailbox
    takes it, or when its Link has ended. A Link that refuses one gets
    no more this pass."""
    gone, down = set(), set()
    for item in store.read()["home"]["outbox"]:
        link_id = item["link"]
        if link_id in down:
            continue
        link = links(link_id)
        status = link.get("status") if isinstance(link, Mapping) else None
        if status == "waiting":
            continue
        if status == "linked":
            try:
                send(link_id, room_bridge.REQUEST, item["request"], message_id=item["id"])
            except room_links.LinkError as exc:
                logger.debug(
                    "Linked Rooms' bridge couldn't send a stop or revoke over Link %s (%s)",
                    link_id,
                    exc.code,
                )
                down.add(link_id)
                continue
        gone.add(item["id"])
    if gone:
        with store.update() as state:
            state["home"]["outbox"] = [
                item for item in state["home"]["outbox"] if item["id"] not in gone
            ]
