"""Replay a linked room home's requests on the member's Hermes.

Room choices apply on the member's host. Approvals and raw Hermes errors
stay with the member's owner. Persisted bindings and run grants let a
restarted member resume watching runs.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import room_bridge, room_choices, room_files_link, room_links, room_rules
from .bridge_member_api import API_TIMEOUT_S as API_TIMEOUT_S
from .bridge_member_api import MAX_ANSWER_BYTES as MAX_ANSWER_BYTES
from .bridge_member_api import MAX_REFUSAL_BYTES as MAX_REFUSAL_BYTES
from .bridge_member_api import LocalAPI
from .bridge_member_protocol import NOTICE as NOTICE
from .bridge_member_protocol import PASS as PASS
from .bridge_member_protocol import REFUSED as REFUSED
from .bridge_member_protocol import _error, _key_of, _pass_id, _passed, _refused
from .bridge_member_protocol import asked as asked
from .bridge_member_protocol import bind as bind
from .bridge_member_protocol import unbind as unbind
from .bridge_member_runs import CAP_S as CAP_S
from .bridge_member_runs import CAPPED as CAPPED
from .bridge_member_runs import FAILED as FAILED
from .bridge_member_runs import HEARTBEAT_S as HEARTBEAT_S
from .bridge_member_runs import KEPT_S as KEPT_S
from .bridge_member_runs import KEY_REFUSED as KEY_REFUSED
from .bridge_member_runs import MAX_OUTPUT_BYTES as MAX_OUTPUT_BYTES
from .bridge_member_runs import OUT_OF_CREDIT as OUT_OF_CREDIT
from .bridge_member_runs import RATE_LIMITED as RATE_LIMITED
from .bridge_member_runs import RESTARTED as RESTARTED
from .bridge_member_runs import STOPPED as STOPPED
from .bridge_member_runs import Runs, _day, _shown

logger = logging.getLogger(__name__)

# Requests are answered on their own small pool, so an API server that's
# slow to answer never holds up the inbox (room_links' loop).
WORKERS = 4

# The home waits 15 s for an answer (N4b), and Hermes' client asks again at
# once after a 504: an answer up to twice that late still meets the retry.
# Anything older the home answered already, and asks again if it still needs
# to, so a member that was off for hours never runs the turns it missed.
FRESH_S = 30

WATCH_EVERY_S = 1.0

MAX_BACKOFF_S = 300

# Applied however old: the home's Stop and revoke mean the same later.
_ANY_AGE = frozenset({"stop", "revoke"})


class Member:
    """The member's side for the installation at ``root``: ``send`` is
    Links.send, ``api_url(profile)`` this Hermes' API server for a profile,
    and ``profile_home(profile)`` the home whose room choices apply."""

    def __init__(
        self,
        root: Any,
        *,
        send: Callable[..., Any] | None = None,
        api_url: Callable[[str], str] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        profile_home: Callable[[str], Path] | None = None,
        executor: Any = None,
        api_timeout: float = API_TIMEOUT_S,
    ) -> None:
        self.root = Path(root)
        self.store = room_bridge.Store(self.root)
        self.send = send if send is not None else room_links.Links(self.root).send
        self.clock = clock
        self.monotonic = monotonic
        self.profile_home = profile_home if profile_home is not None else self._profile_home
        self.executor = (
            executor
            if executor is not None
            else ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="conduit-room-bridge")
        )
        self._told: set[tuple[str, str]] = set()
        self._told_lock = threading.Lock()
        self._api = LocalAPI(self.root, api_url, api_timeout, self._tell_once)
        self._runs = Runs(self.store, self.clock, self.send, self._call)

    # --- Requests -----------------------------------------------------------------

    def handle(self, received: room_links.Received) -> None:
        """Takes a roomlink.request from the Link's loop, to answer on a worker."""
        request = room_bridge.request_from(received.body)
        if request is None:
            logger.info(
                "Linked Rooms dropped a roomlink.request from Link %s that isn't one",
                received.link_id,
            )
            return
        self.executor.submit(self._serve, received, request, self.monotonic())

    def _serve(
        self, received: room_links.Received, request: room_bridge.Request, heard: float
    ) -> None:
        try:
            answer = self._answer(received, request, heard)
        except Exception as exc:
            # Only the type: a message can quote what it was handling.
            logger.warning(
                "Linked Rooms couldn't answer a request from Link %s (%s)",
                received.link_id,
                type(exc).__name__,
            )
            answer = room_bridge.response_body(
                received.message_id, 503, _error("member_unavailable")
            )
        if answer is None:
            return
        try:
            self.send(received.link_id, room_bridge.RESPONSE, answer)
        except room_links.LinkError as exc:
            # Hermes' client asks again when the home's wait ends.
            logger.info(
                "Linked Rooms couldn't send its answer over Link %s (%s)",
                received.link_id,
                exc.code,
            )
        except Exception as exc:
            logger.warning(
                "Linked Rooms couldn't send its answer over Link %s (%s)",
                received.link_id,
                type(exc).__name__,
            )

    def _answer(
        self, received: room_links.Received, request: room_bridge.Request, heard: float
    ) -> dict | None:
        route, run_id = room_bridge.route(request.method, request.path)
        if route not in _ANY_AGE:
            # By the mailbox's clock alone (how long it waited there), then
            # this host's own for the wait for a worker.
            waited = (received.age or 0) + max(0.0, self.monotonic() - heard)
            if waited > FRESH_S:
                logger.debug(
                    "Linked Rooms dropped a request from Link %s that waited %d s",
                    received.link_id,
                    waited,
                )
                return None

        def reply(status: int, body: dict, run: dict | None = None) -> dict:
            return room_bridge.response_body(received.message_id, status, body, run=run)

        if route is None:
            return reply(404, _error("not_found"))
        if route == "approval":
            # Its owner answers on their own Hermes (decision 7), never a room's people.
            return reply(403, _error("room_approval_elsewhere"))
        scope = self._bound_scope(received.link_id, request)
        if scope is None:
            return reply(403, _error("invalid_room_grant"))
        profile, grant = request.profile, request.grant
        if route == "dispatch":
            return self._dispatch(received, request, scope, reply)
        if route == "read":
            assert run_id is not None
            return self._read(received.link_id, profile, grant, run_id, reply)
        if route == "stop":
            assert run_id is not None
            return self._stop(received.link_id, profile, grant, run_id, reply)
        if route == "capabilities":
            status, answer = self._call(profile, "GET", "/v1/room-members/capabilities", grant)
            return _passed(reply, status, answer, room_bridge.CAPABILITY_FIELDS)
        if route == "refresh":
            payload = request.body or {}
            sent = {"ttl_seconds": payload["ttl_seconds"]} if "ttl_seconds" in payload else {}
            status, answer = self._call(
                profile, "POST", "/v1/room-members/grants/refresh", grant, body=sent
            )
            return _passed(reply, status, answer, room_bridge.GRANT_FIELDS)
        status, answer = self._call(
            profile, "POST", "/v1/room-members/grants/revoke", grant, body={}
        )
        return _passed(reply, status, answer, ("revoked",))

    def _bound_scope(self, link_id: str, request: room_bridge.Request) -> dict[str, str] | None:
        """The grant's scope when it's bound to the Link and for the profile
        asked for, or None. The API server checks its signature."""
        scope = room_bridge.grant_scope(request.grant)
        if scope is None:
            self._tell_once(
                ("grant", link_id),
                "Linked Rooms refused room grants from Link %s whose payload it "
                "can't read; a Hermes that changed them needs this plugin updated",
                link_id,
            )
            return None
        if scope["target_profile"] != request.profile:
            return None
        bound = self.store.read()["member"]["bindings"].get(link_id, [])
        return scope if scope in bound else None

    def _dispatch(
        self,
        received: room_links.Received,
        request: room_bridge.Request,
        scope: dict[str, str],
        reply: Callable[..., dict],
    ) -> dict:
        body = request.body or {}
        fields = body.get("hosted_room_dispatch")
        # Hermes checks the dispatch against the grant too, but a pass run
        # is answered here, so it's checked here first, in Hermes' order and
        # refused as Hermes' refusals read to its client: one outside the
        # grant's scope as the grant's, the rest as a dispatch that wasn't
        # admitted.
        if not isinstance(fields, dict) or set(body) - {"hosted_room_dispatch", "input"}:
            return reply(403, _error("invalid_room_dispatch"))
        if any(fields.get(name) != scope[name] for name in room_bridge.SCOPE_FIELDS):
            return reply(403, _error("invalid_room_grant"))
        if request.key is None or request.key != _key_of(fields):
            return reply(403, _error("invalid_room_dispatch"))
        link_id, key, profile, room_id = (
            received.link_id,
            request.key,
            request.profile,
            scope["room_id"],
        )
        # A room of only the owner's own Hermes runs its turns here as at home: no sitting out, no turns a day.
        own = room_rules.own_guest_room(self.root, room_id, link_id)
        choices = self._choices(profile, room_id)
        sits_out = not own and (
            choices.takes_part == "listens"
            or (choices.takes_part == "asked" and not self._asked(fields.get("prompt"), room_id))
        )
        day, counted = _day(self.clock()), f"{profile}/{room_id}"
        with self.store.update() as state:
            member = state["member"]
            known = next(
                (
                    (run_id, run)
                    for run_id, run in member["runs"].items()
                    if run["link"] == link_id and run.get("key") == key
                ),
                None,
            )
            if known is not None and known[1]["kind"] == "pass":
                run_id, run = known
                return reply(
                    202,
                    {"run_id": run_id, "status": "completed", "replayed": True},
                    run={"run_id": run_id, "status": "completed", "output": run["output"]},
                )
            output = PASS if known is None and sits_out else None
            if known is None and output is None and not own:
                # Real runs a day, per profile and room: a key counts once,
                # whether Hermes' answer comes or not, and comes off again
                # when Hermes refuses it.
                today = (
                    member["days"]
                    .setdefault(day, {})
                    .setdefault(counted, {"keys": [], "notice": False})
                )
                if key in today["keys"]:
                    pass
                elif len(today["keys"]) < choices.daily_limit:
                    today["keys"].append(key)
                elif not today["notice"]:
                    today["notice"] = True
                    output = NOTICE
                else:
                    output = PASS
            if output is not None:
                run_id = _pass_id(link_id, key)
                member["runs"][run_id] = {
                    "link": link_id,
                    "kind": "pass",
                    "key": key,
                    "output": output,
                    "at": self.clock(),
                }
                return reply(
                    202,
                    {"run_id": run_id, "status": "completed", "replayed": False},
                    run={"run_id": run_id, "status": "completed", "output": output},
                )
        status, answer = self._call(
            profile,
            "POST",
            "/v1/runs",
            request.grant,
            key=key,
            body={"hosted_room_dispatch": self._localized(fields, link_id)},
        )
        if status is not None and 200 <= status < 300:
            run_id = answer.get("run_id")
            if isinstance(run_id, str) and room_bridge.RUN_ID.fullmatch(run_id):
                return reply(
                    202, *self._admitted(link_id, key, profile, request.grant, run_id, answer)
                )
        if known is None and status is not None and 400 <= status < 500:
            with self.store.update() as state:
                today = state["member"]["days"].get(day, {}).get(counted)
                if today is not None and key in today["keys"]:
                    today["keys"].remove(key)
        return _refused(reply, status, answer)

    def _localized(self, fields: dict[str, Any], link_id: str | None = None) -> dict[str, Any]:
        """The dispatch with the room files its prompt names swapped for this host's copies of them
        (room_files_link), so the agent reads them here; its digest follows the prompt, as Hermes checks it."""
        prompt = fields.get("prompt")
        if not isinstance(prompt, str):
            return fields
        try:
            local = room_files_link.localized(prompt, self.root, origin=link_id)
            if local == prompt:
                return fields
            # A lone surrogate doesn't encode: the turn keeps the home's paths and digest.
            digest = hashlib.sha256(local.encode("utf-8")).hexdigest()
        except Exception as exc:
            logger.info(
                "Linked Rooms couldn't swap in this host's room files (%s)", type(exc).__name__
            )
            return fields
        return {**fields, "prompt": local, "prompt_digest": digest}

    def _admitted(
        self, link_id: str, key: str, profile: str, grant: str, run_id: str, answer: dict
    ) -> tuple[dict, dict]:
        """An admission's answer and the run's status then: for a run this
        side watches already, the status it has; for a new one, the
        admission's, which reads ``queued`` until it's active."""
        status = answer.get("status") if isinstance(answer.get("status"), str) else "started"
        now = self.clock()
        with self.store.update() as state:
            run: dict[str, Any] | None = state["member"]["runs"].get(run_id)
            if run is None:
                shown = {"status": status if status in room_bridge.ACTIVE else "queued"}
                run = state["member"]["runs"][run_id] = {
                    "link": link_id,
                    "kind": "run",
                    "key": key,
                    "profile": profile,
                    "grant": grant,
                    "admitted": now,
                    "home_stopped": False,
                    "shown": shown,
                    "sent": shown,
                    "sent_at": now,
                    "seq": 0,
                    "ended": None,
                }
            shown = dict(run["shown"])
        return {"run_id": run_id, "status": status, "replayed": answer.get("replayed") is True}, {
            "run_id": run_id,
            **shown,
        }

    def _read(
        self, link_id: str, profile: str, grant: str, run_id: str, reply: Callable[..., dict]
    ) -> dict:
        run = self.store.read()["member"]["runs"].get(run_id)
        if run is not None and run["kind"] == "pass" and run["link"] == link_id:
            return reply(200, {"run_id": run_id, "status": "completed", "output": run["output"]})
        status, answer = self._call(profile, "GET", f"/v1/runs/{run_id}", grant)
        if status is not None and 200 <= status < 300:
            shown = self._runs.status_of(
                profile,
                grant,
                run_id,
                answer,
                home_stopped=run is not None and run.get("home_stopped") is True,
            )
            if shown is not None:
                return reply(200, {"run_id": run_id, **shown})
        return _refused(reply, status, answer)

    def _stop(
        self, link_id: str, profile: str, grant: str, run_id: str, reply: Callable[..., dict]
    ) -> dict:
        with self.store.update() as state:
            run: dict[str, Any] | None = state["member"]["runs"].get(run_id)
            if run is not None and run["kind"] == "pass" and run["link"] == link_id:
                return reply(200, {"run_id": run_id, "status": "completed"})
            if run is not None and run["kind"] == "run":
                # Before the stop goes, so the cancel it brings reads as the home's.
                run["home_stopped"] = True
        status, answer = self._call(profile, "POST", f"/v1/runs/{run_id}/stop", grant, body={})
        if status is not None and 200 <= status < 300:
            shown = _shown(answer, home_stopped=True) or {"status": "stopping"}
            return reply(200, {"run_id": run_id, "status": shown["status"]})
        return _refused(reply, status, answer)

    # --- Watching the runs it admitted ------------------------------------------------

    def watch_pass(self) -> None:
        """A tick, while this copy's loop holds the installation's lease:
        watching goes with reading the inbox, so one process does it."""
        if room_links.holds_lease(self.root):
            self.tick()

    def tick(self) -> None:
        self._runs.tick()

    def _call(
        self,
        profile: str,
        method: str,
        path: str,
        grant: str,
        *,
        key: str | None = None,
        body: dict | None = None,
    ) -> tuple[int | None, dict]:
        return self._api.call(profile, method, path, grant, key=key, body=body)

    def _profile_home(self, profile: str) -> Path:
        # Where Hermes keeps a profile (hermes_cli.profiles.get_profile_dir).
        return self.root if profile == "default" else self.root / "profiles" / profile

    def _choices(self, profile: str, room_id: str) -> room_choices.RoomChoices:
        return room_choices.ChoicesStore(self.profile_home(profile)).get(room_id)

    def _asked(self, prompt: Any, room_id: str) -> bool:
        found = asked(prompt)
        if found is None:
            self._tell_once(
                ("prompt", room_id),
                "Linked Rooms couldn't read a turn's prompt in room %s, so When "
                "asked takes it as not asked",
                room_id,
            )
        return found is True

    def _tell_once(self, key: tuple[str, str], message: str, *args: Any) -> None:
        with self._told_lock:
            if key in self._told:
                return
            self._told.add(key)
        logger.info(message, *args)


_members: dict[str, Member] = {}

_members_lock = threading.Lock()


def start(root: Any) -> None:
    """Starts the member's side for the installation at ``root``: its handler
    on this copy of room_links, and the watching of the runs it admitted,
    which runs while this copy's loop holds the lease. Again does nothing."""
    key = str(Path(root))
    with _members_lock:
        if key in _members:
            return
        member = _members[key] = Member(root)
        room_links.handles(room_bridge.REQUEST)(_on_request)
    threading.Thread(
        target=_watch, args=(member,), name="conduit-room-bridge-watch", daemon=True
    ).start()


def _on_request(received: room_links.Received) -> None:
    member = _members.get(str(received.root)) if received.root is not None else None
    if member is None:
        logger.info(
            "Linked Rooms dropped a roomlink.request for an installation whose bridge isn't running"
        )
        return
    member.handle(received)


def _watch(member: Member) -> None:
    backoff = 0
    while True:
        try:
            member.watch_pass()
            backoff = 0
            time.sleep(WATCH_EVERY_S)
        except Exception as exc:
            backoff = min(MAX_BACKOFF_S, max(5, backoff * 2))
            logger.warning(
                "Linked Rooms couldn't look at the room turns it's watching (%s); trying again in %d s",
                getattr(exc, "code", type(exc).__name__),
                backoff,
            )
            time.sleep(backoff)
