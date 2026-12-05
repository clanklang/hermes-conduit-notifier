"""Route the home's Hermes requests to agents across a Link.

Only room grants leave the host. An unanswered request stays ambiguous
until Hermes retries for recovery, rather than being settled as refused.
The persisted port keeps room routes valid across restarts.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import room_bridge, room_envelope, room_links
from .bridge_home_http import MAX_BODY_BYTES as MAX_BODY_BYTES
from .bridge_home_http import MAX_WAITING as MAX_WAITING
from .bridge_home_http import PORTS as PORTS
from .bridge_home_http import REQUEST_TIMEOUT_S as REQUEST_TIMEOUT_S
from .bridge_home_http import Listener, _Server
from .bridge_home_protocol import (
    _KEY,
    _TARGET,
    _admission_status,
    _Answered,
    _Asked,
    _Asking,
    _error,
    _grant,
    _is_run_id,
    _json,
    _one,
    _outgoing,
    _passed,
    _refused,
    _response,
    _shown,
    _takes,
)
from .bridge_home_protocol import MAX_ERROR_BYTES as MAX_ERROR_BYTES
from .bridge_home_protocol import MAX_OUTPUT_BYTES as MAX_OUTPUT_BYTES
from .bridge_home_protocol import REFUSED as REFUSED
from .bridge_home_protocol import STOPPED as STOPPED
from .bridge_home_runs import CAP_S as CAP_S
from .bridge_home_runs import CAPPED as CAPPED
from .bridge_home_runs import KEPT_S as KEPT_S
from .bridge_home_runs import MAX_EARLY as MAX_EARLY
from .bridge_home_runs import OUTBOX_S as OUTBOX_S
from .bridge_home_runs import SILENT as SILENT
from .bridge_home_runs import SILENT_S as SILENT_S
from .bridge_home_runs import UNANSWERED as UNANSWERED
from .bridge_home_runs import Statuses, expire, flush, refreshed, unanswered

logger = logging.getLogger(__name__)

# Hermes' client gives a request 30 s and asks again at once after a 504:
# half of it each, so the retry has its own.
WAIT_S = 15.0

# An answer that comes after its wait is still taken this long, so an
# admission then is kept for Hermes' retry.
LATE_S = 120

PER_MINUTE = 60

WATCH_EVERY_S = 1.0

MAX_BACKOFF_S = 300

# Hermes' client asks twice before it gives a turn up as ambiguous; its next
# ask is the recovery.
MISSED_ASKS = 2

_BUSY = "Too many requests are waiting on the member's Hermes."

_NOT_TAKEN = "The rooms mailbox didn't take the request."

_UNCONFIRMED = "The member's Hermes hasn't confirmed the Link yet."


class Home:
    """The home's side for the installation at ``root``: ``send`` is
    Links.send and ``links`` Links.get (a Link as Links shows it, or None).
    ``leased`` says whether this process's loop holds the rooms lease, and
    ``linked`` whether there's a Link to listen for."""

    def __init__(
        self,
        root: Any,
        *,
        send: Callable[..., Any] | None = None,
        links: Callable[[str], Mapping[str, Any] | None] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        wait_s: float = WAIT_S,
        ports: range = PORTS,
        leased: Callable[[], bool] | None = None,
        linked: Callable[[], bool] | None = None,
    ) -> None:
        self.root = Path(root)
        self.store = room_bridge.Store(self.root)
        own = room_links.Links(self.root)
        self.send = send if send is not None else own.send
        self.links = links if links is not None else own.get
        self.leased = leased if leased is not None else (lambda: room_links.holds_lease(self.root))
        self.linked = linked if linked is not None else (lambda: bool(own.view()["links"]))
        self.clock = clock
        self.monotonic = monotonic
        self.wait_s = wait_s
        self.ports = ports
        self._listener = Listener(self.store, ports, self.leased, self.clock, self.answer)
        self._flush_lock = threading.Lock()
        self._lock = threading.Lock()
        self._asked: dict[str, _Asked] = {}
        self._waiting: collections.Counter[str] = collections.Counter()
        self._recent: dict[str, collections.deque[float]] = {}
        self._statuses = Statuses(self.store, self.clock, self.monotonic)
        # Dispatches the member left unanswered, by Link and key: when the
        # first went, and how many.
        self._missed: dict[tuple[str, str], tuple[float, int]] = {}

    # --- Requests -----------------------------------------------------------------

    def answer(self, method: str, target: str, headers: Any, body: bytes) -> tuple[int, dict]:
        """A request to the server, its headers an http.server message: the
        status and JSON object to answer with."""
        try:
            return self._answer(method, target, headers, body)
        except _Answered as answered:
            return answered.status, answered.body
        except Exception as exc:
            # Only the type: a message can quote what it was handling.
            logger.warning(
                "Linked Rooms' bridge couldn't answer a request (%s)", type(exc).__name__
            )
            return 503, _error("member_unavailable")

    def _answer(self, method: str, target: str, headers: Any, body: bytes) -> tuple[int, dict]:
        port = self.port
        if port is None or _one(headers, "Host") != f"127.0.0.1:{port}":
            return 403, _error("invalid_host")
        found = _TARGET.fullmatch(target)
        if found is None:
            return 404, _error("not_found")
        link_id, profile, path = found["link"], found["profile"], found["path"]
        grant = _grant(headers)
        if grant is None:
            # Hermes' Bearer key included (it sends one to mint an invite):
            # nothing but a room's grant leaves this host.
            return 401, _error("room_grant_required")
        route, run_id = room_bridge.route(method, path)
        if route is None:
            return 404, _error("not_found")
        if route == "approval":
            # The agent's owner answers them, on their own Hermes (decision 7).
            return 403, _error("room_approval_elsewhere")
        link = self.links(link_id)
        status = link.get("status") if isinstance(link, Mapping) else None
        if status == "waiting":
            return 503, _error("member_unavailable", _UNCONFIRMED)
        if link is None or status != "linked":
            # A Link this installation doesn't have, or has ended: N2 settles
            # the turn as cut off, since that Hermes no longer takes the room.
            return 403, _error("invalid_room_grant")
        asking = _Asking(
            link_id,
            str(link.get("name") or "The member"),
            profile,
            grant,
            room_bridge.grant_scope(grant),
        )
        payload = _json(body) if method == "POST" else {}
        if route == "dispatch":
            return self._dispatch(asking, _one(headers, "Idempotency-Key"), payload)
        if route == "read":
            assert run_id is not None
            return self._read(asking, run_id)
        if route == "stop":
            assert run_id is not None
            return self._stop(asking, run_id)
        if route == "revoke":
            return self._revoke(asking)
        if route == "capabilities":
            status_code, answer, _ = self._ask(asking, "capabilities", "GET", path)
            return _passed(status_code, answer, room_bridge.CAPABILITY_FIELDS)
        sent = {"ttl_seconds": payload["ttl_seconds"]} if "ttl_seconds" in payload else {}
        status_code, answer, _ = self._ask(asking, "refresh", "POST", path, body=sent)
        if 200 <= status_code < 300:
            refreshed(self.store, asking, answer.get("grant"))
        return _passed(status_code, answer, room_bridge.GRANT_FIELDS)

    def _dispatch(self, asking: _Asking, key: str | None, payload: dict) -> tuple[int, dict]:
        if key is not None and not _KEY.fullmatch(key):
            return 400, _error("invalid_request")
        if not isinstance(payload.get("hosted_room_dispatch"), dict):
            return 403, _error("invalid_room_dispatch")
        if key is not None and asking.scope is not None:
            kept = self.store.read()["home"]["kept"].get(f"{asking.link}/{key}")
            if kept is not None and _takes(kept, asking):
                # Hermes' retry after a 504, or its recovery a minute later.
                return 202, {"run_id": kept["run"], "status": kept["status"], "replayed": True}
            with self._lock:
                missed = self._missed.get((asking.link, key), (0.0, 0))[1]
            if kept is None and missed >= MISSED_ASKS:
                return unanswered(self.store, self.clock(), asking, key)
        try:
            status, answer = self._admission(asking, key, payload)
        except _Answered as answered:
            status, answer = answered.status, answered.body
        with self._lock:
            if key is not None and status >= 500:
                first, count = self._missed.get((asking.link, key), (self.monotonic(), 0))
                self._missed[(asking.link, key)] = (first, count + 1)
            elif key is not None:
                self._missed.pop((asking.link, key), None)
        return status, answer

    def _admission(self, asking: _Asking, key: str | None, payload: dict) -> tuple[int, dict]:
        """The member's answer to a dispatch, as Hermes' client reads it."""
        # Its input repeats the dispatch's prompt: without it, a 128 KiB
        # prompt fits the mailbox's 256 KiB.
        sent = {name: value for name, value in payload.items() if name != "input"}
        status, answer, _ = self._ask(asking, "dispatch", "POST", "/v1/runs", key=key, body=sent)
        if 200 <= status < 300:
            run_id = answer.get("run_id")
            if not _is_run_id(run_id):
                return 503, _error("member_unavailable")
            return status, {
                "run_id": run_id,
                "status": _admission_status(answer),
                "replayed": answer.get("replayed") is True,
            }
        return _refused(status, answer)

    def _read(self, asking: _Asking, run_id: str) -> tuple[int, dict]:
        run = self._run(asking, self.store.read()["home"], run_id)
        if run is not None:
            return 200, {"run_id": run_id, **run["shown"]}
        # One this side hasn't seen: its admission's answer was lost, or
        # bridge.json was. Asked of the member once, and kept from then on.
        status, answer, _ = self._ask(asking, "read", "GET", f"/v1/runs/{run_id}", run=run_id)
        if 200 <= status < 300:
            shown = _shown(answer) if answer.get("run_id") == run_id else None
            if shown is None:
                return 503, _error("member_unavailable")
            return status, {"run_id": run_id, **shown}
        return _refused(status, answer)

    def _stop(self, asking: _Asking, run_id: str) -> tuple[int, dict]:
        now, answer = self.clock(), None
        with self.store.update() as state:
            home = state["home"]
            run = self._run(asking, home, run_id)
            if run is not None:
                if run["ended"] is None:
                    # It reads cancelled at once, which ends the turn here;
                    # the member stops it whenever it reads the stop.
                    run.update(shown={"status": "cancelled"}, ended=now)
                    home["outbox"].append(
                        _outgoing(
                            asking.link,
                            asking.profile,
                            f"/v1/runs/{run_id}/stop",
                            asking.grant,
                            now,
                        )
                    )
                answer = {"run_id": run_id, "status": run["shown"]["status"]}
        if answer is not None:
            self._flush()
            return 200, answer
        status, body, _ = self._ask(asking, "stop", "POST", f"/v1/runs/{run_id}/stop")
        if 200 <= status < 300:
            if body.get("run_id") != run_id or _shown(body) is None:
                return 503, _error("member_unavailable")
            return status, {"run_id": run_id, "status": body["status"]}
        return _refused(status, body)

    def _revoke(self, asking: _Asking) -> tuple[int, dict]:
        with self._lock:
            self._take_turn(asking.link)
        now = self.clock()
        with self.store.update() as state:
            state["home"]["outbox"].append(
                _outgoing(
                    asking.link, asking.profile, "/v1/room-members/grants/revoke", asking.grant, now
                )
            )
        self._flush()
        return 200, {"revoked": True}

    def _run(self, asking: _Asking, home: dict, run_id: str) -> dict | None:
        """The run this side answers the request for (_takes); a request for
        anything else is the member's to answer."""
        run = home["runs"].get(f"{asking.link}/{run_id}")
        return run if run is not None and _takes(run, asking) else None

    def _ask(
        self,
        asking: _Asking,
        route: str,
        method: str,
        path: str,
        *,
        key: str | None = None,
        body: dict | None = None,
        run: str | None = None,
    ) -> tuple[int, dict, dict | None]:
        """The member's answer to one request: its status, body and, on an
        admission, the run's status then. _Answered with a 503 when it can't
        go, or a 504 when no answer came in time."""
        request = {
            "v": room_bridge.VERSION,
            "profile": asking.profile,
            "method": method,
            "path": path,
            "grant": asking.grant,
        }
        if key is not None:
            request["key"] = key
        if body is not None:
            request["body"] = body
        message_id = room_envelope.new_message_id()
        asked = _Asked(asking, route, run, key, self.monotonic())
        with self._lock:
            self._forget_asked()
            if self._waiting[asking.link] >= MAX_WAITING:
                raise _Answered(503, _error("member_unavailable", _BUSY))
            self._take_turn(asking.link)
            # Before it goes: the answer can come before send returns.
            self._asked[message_id] = asked
            self._waiting[asking.link] += 1
        try:
            try:
                self.send(asking.link, room_bridge.REQUEST, request, message_id=message_id)
            except Exception as exc:
                with self._lock:
                    self._asked.pop(message_id, None)
                logger.info(
                    "Linked Rooms' bridge couldn't leave a request for Link %s (%s)",
                    asking.link,
                    exc.code if isinstance(exc, room_links.LinkError) else type(exc).__name__,
                )
                raise _Answered(503, _error("member_unavailable", _NOT_TAKEN)) from None
            asked.event.wait(self.wait_s)
        finally:
            with self._lock:
                asked.waiting = False
                self._waiting[asking.link] -= 1
                answer = asked.answer
        if answer is None:
            # Never a 4xx: Hermes asks again at once, then gives the turn up
            # as ambiguous and retries to recover it.
            raise _Answered(504, _error("member_unavailable"))
        return answer

    def _take_turn(self, link_id: str) -> None:
        """Counts a request toward the Link's minute: _Answered (503) past
        PER_MINUTE. Called under the lock."""
        recent = self._recent.setdefault(link_id, collections.deque())
        now = self.monotonic()
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= PER_MINUTE:
            raise _Answered(503, _error("member_unavailable", _BUSY))
        recent.append(now)

    def _forget_asked(self) -> None:
        """Forgets requests answered or given up on more than LATE_S ago.
        Called under the lock."""
        now = self.monotonic()
        for message_id in [
            message_id
            for message_id, asked in self._asked.items()
            if not asked.waiting and now - asked.at > LATE_S
        ]:
            del self._asked[message_id]
        self._statuses.forget(now, LATE_S)
        self._missed = {
            key: missed for key, missed in self._missed.items() if now - missed[0] <= KEPT_S
        }

    # --- What the member sends --------------------------------------------------------

    def on_response(self, received: room_links.Received) -> None:
        """A roomlink.response, for a request this side left over the same
        Link: what it tells this side is kept, and its wait ends."""
        found = _response(received.body)
        if found is None:
            logger.info(
                "Linked Rooms' bridge dropped a roomlink.response from Link %s that isn't one",
                received.link_id,
            )
            return
        re_id, status, body, run = found
        with self._lock:
            asked = self._asked.get(re_id)
        if asked is None or asked.asking.link != received.link_id:
            # Asked too long ago (Hermes has asked again since), or not by this side.
            return
        if 200 <= status < 300:
            self._statuses.record(asked, body, run)
        with self._lock:
            if asked.answer is None:
                asked.answer = (status, body, run)
        asked.event.set()

    def on_status(self, received: room_links.Received) -> None:
        self._statuses.on_status(received)

    # --- Watching ----------------------------------------------------------------------

    def watch_pass(self) -> None:
        """A pass of the watching. The server runs where this copy's loop
        holds the lease, once there's a Link, and goes on while the lease is
        held; elsewhere it stops."""
        if not self.leased():
            self.close()
            return
        if self._server is None and not self.linked():
            return
        self.serve()
        self.tick()

    def tick(self) -> None:
        expire(self.store, self.clock(), self._listener.serving_since)
        self._flush()
        with self._lock:
            self._forget_asked()

    def _flush(self) -> None:
        with self._flush_lock:
            flush(self.store, self.links, self.send)

    @property
    def port(self) -> int | None:
        return self._listener.port

    @property
    def _server(self) -> _Server | None:
        return self._listener.server

    def serve(self) -> int | None:
        return self._listener.serve()

    def close(self) -> None:
        self._listener.close()


_homes: dict[str, Home] = {}

_homes_lock = threading.Lock()


def start(root: Any) -> None:
    """Starts the home's side for the installation at ``root``: its handlers
    for the member's answers and statuses on this copy of room_links, and the
    watching, which runs the server while this copy's loop holds the lease.
    Again does nothing."""
    key = str(Path(root))
    with _homes_lock:
        if key in _homes:
            return
        home = _homes[key] = Home(root)
        room_links.handles(room_bridge.RESPONSE)(_on_response)
        room_links.handles(room_bridge.STATUS)(_on_status)
    threading.Thread(
        target=_watch, args=(home,), name="conduit-room-bridge-home", daemon=True
    ).start()


def _home_for(received: room_links.Received) -> Home | None:
    home = _homes.get(str(received.root)) if received.root is not None else None
    if home is None:
        logger.info(
            "Linked Rooms dropped a %s for an installation whose bridge isn't running",
            received.kind,
        )
    return home


def _on_response(received: room_links.Received) -> None:
    home = _home_for(received)
    if home is not None:
        home.on_response(received)


def _on_status(received: room_links.Received) -> None:
    home = _home_for(received)
    if home is not None:
        home.on_status(received)


def _watch(home: Home) -> None:
    backoff = 0
    while True:
        try:
            home.watch_pass()
            backoff = 0
            time.sleep(WATCH_EVERY_S)
        except Exception as exc:
            backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
            logger.warning(
                "Linked Rooms' bridge couldn't look at the room turns it answers for (%s); trying again "
                "in %d s",
                getattr(exc, "code", type(exc).__name__),
                backoff,
            )
            time.sleep(backoff)
