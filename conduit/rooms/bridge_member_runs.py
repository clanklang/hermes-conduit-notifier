"""Track member bridge runs and render their statuses."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from . import room_bridge, room_links

logger = logging.getLogger(__name__)

HEARTBEAT_S = 60

CAP_S = 10 * 60

KEPT_S = 3600

MAX_OUTPUT_BYTES = 64 * 1024

FAILED = "The turn failed on this agent's Hermes."

OUT_OF_CREDIT = (
    "This agent's model provider is out of credit, so it can't answer until its owner tops it up."
)

RATE_LIMITED = "This agent's model provider is rate limiting it. Try again in a little while."

KEY_REFUSED = "This agent's model provider refused its API key."

CAPPED = "This agent's Hermes stopped the turn after 10 minutes."

RESTARTED = "This agent's Hermes restarted during the turn."

STOPPED = "The turn was stopped on this agent's Hermes."


class Runs:
    def __init__(
        self,
        store: room_bridge.Store,
        clock: Callable[[], float],
        send: Callable[..., Any],
        call: Callable[..., tuple[int | None, dict]],
    ) -> None:
        self.store = store
        self.clock = clock
        self.send = send
        self._call = call

    def tick(self) -> None:
        """One look at the runs this side admitted: each one's status read
        until it ends, a change or a minute's heartbeat sent, a turn past
        10 minutes stopped, and what ended an hour ago forgotten."""
        now = self.clock()
        down: set[str] = set()
        for run_id, run in self.store.read()["member"]["runs"].items():
            if run["kind"] != "run":
                continue
            if run.get("ended") is None:
                run = self._look(run_id, run, now)
            if (
                run is not None
                and run["link"] not in down
                and _due(run, now)
                and not self._report(run_id, run, now)
            ):
                # One refused send a Link a pass: the rest wait for the next.
                down.add(run["link"])
        with self.store.update() as state:
            member = state["member"]
            member["runs"] = {
                run_id: run for run_id, run in member["runs"].items() if not _forgotten(run, now)
            }
            member["days"] = {
                day: counts for day, counts in member["days"].items() if day == _day(now)
            }

    def _look(self, run_id: str, run: dict, now: float) -> dict | None:
        """Reads the run's status: the run as it is now, or None when it's gone."""
        profile, grant = run["profile"], run["grant"]
        status, answer = self._call(profile, "GET", f"/v1/runs/{run_id}", grant)
        fixed: dict | None = None
        if status == 404:
            # The API server lost it: it restarted without its record.
            fixed = {"status": "interrupted", "error": RESTARTED}
        elif status is not None and 200 <= status < 300 and answer.get("status") == "unknown":
            fixed = self.status_of(profile, grant, run_id, answer, home_stopped=False)
        read = status is not None and 200 <= status < 300 and fixed is None
        if (
            fixed is None
            and now - run["admitted"] >= CAP_S
            and not (read and answer.get("status") in room_bridge.ENDED)
        ):
            self._call(profile, "POST", f"/v1/runs/{run_id}/stop", grant, body={})
            fixed = {"status": "interrupted", "error": CAPPED}
        with self.store.update() as state:
            fresh = state["member"]["runs"].get(run_id)
            if fresh is not None and fresh.get("ended") is None:
                # Whether a cancel was the home's is read now: its Stop can
                # have come while this read was out.
                shown = (
                    fixed
                    if fixed is not None
                    else (
                        _shown(answer, home_stopped=fresh.get("home_stopped") is True)
                        if read
                        else None
                    )
                )
                if shown is not None:
                    fresh["shown"] = shown
                    if shown["status"] in room_bridge.ENDED:
                        fresh["ended"] = now
            return None if fresh is None else dict(fresh)

    def _report(self, run_id: str, run: dict, now: float) -> bool:
        """Sends the run's status: False when the Link didn't take it."""
        seq = run["seq"] + 1
        try:
            self.send(
                run["link"],
                room_bridge.STATUS,
                room_bridge.status_body(run_id, seq, run["shown"]),
                message_id=f"st.{run_id}.{seq}",
            )
        except room_links.LinkError as exc:
            logger.debug(
                "Linked Rooms couldn't send a run's status over Link %s (%s)", run["link"], exc.code
            )
            return False
        with self.store.update() as state:
            fresh = state["member"]["runs"].get(run_id)
            if fresh is not None and fresh["seq"] < seq:
                fresh.update(seq=seq, sent=run["shown"], sent_at=now)
        return True

    def status_of(
        self, profile: str, grant: str, run_id: str, answer: dict, *, home_stopped: bool
    ) -> dict | None:
        """A status this Hermes read, as the home hears it. A run it reads
        ``unknown`` (it restarted mid-turn, and holds later turns behind it)
        is resolved there first, as Hermes' client does."""
        if answer.get("status") == "unknown":
            self._call(
                profile,
                "POST",
                f"/v1/runs/{run_id}/resolve-unknown",
                grant,
                body={
                    "admission_id": answer.get("admission_id"),
                    "execution_generation": answer.get("execution_generation"),
                },
            )
            return {"status": "interrupted", "error": RESTARTED}
        return _shown(answer, home_stopped=home_stopped)


def _day(now: float) -> str:
    """The day on this host's clock."""
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _forgotten(run: dict, now: float) -> bool:
    """Whether a run ended (a pass run, was made) more than KEPT_S ago."""
    ended = run["at"] if run["kind"] == "pass" else run.get("ended")
    return ended is not None and now - ended > KEPT_S


def _due(run: dict, now: float) -> bool:
    shown = run.get("shown")
    if shown is None:
        return False
    return shown != run.get("sent") or (
        shown["status"] in room_bridge.ACTIVE and now - run["sent_at"] >= HEARTBEAT_S
    )


def _shown(answer: Any, *, home_stopped: bool) -> dict | None:
    """A run's status as the home hears it: a completed run's final reply,
    a fixed sentence for a run that didn't complete, and nothing about an
    approval it waits on. The home's own Stop reads ``cancelled``; any other
    cancel ``interrupted``, which gives the home a reply to settle. None
    for an answer with no status."""
    status = answer.get("status") if isinstance(answer, Mapping) else None
    if not isinstance(status, str) or not status:
        return None
    if status == "completed":
        output = answer.get("output")
        return {
            "status": "completed",
            "output": room_bridge.cut(output if isinstance(output, str) else "", MAX_OUTPUT_BYTES),
        }
    if status == "failed":
        return {"status": "failed", "error": _failure(answer.get("error"))}
    if status in ("interrupted", "unknown"):
        # Hermes interrupts a run only when it restarts or shuts down.
        return {"status": "interrupted", "error": RESTARTED}
    if status == "cancelled":
        return (
            {"status": "cancelled"} if home_stopped else {"status": "interrupted", "error": STOPPED}
        )
    # A state this plugin doesn't know is one Hermes' client wouldn't: the
    # run's still on, until it ends or the cap stops it.
    return {"status": status if status in room_bridge.ACTIVE else "running"}


# What a failed run's error says, read for its kind only: Hermes writes the
# provider's refusal into it as "HTTP <status>: <the provider's message>"
# ("HTTP 429: Insufficient balance ..."), and the home hears one of these
# fixed sentences, never the text. Only an error that starts that way is
# read, so a traceback quoting a word like "billing" stays a failed turn.
# Credit comes before rate limits: providers send a spent balance as a 429.
_PROVIDER_REFUSAL = re.compile(r"\s*http (\d{3})\b:?(.*)", re.I | re.S)

_OUT_OF_CREDIT = re.compile(
    r"\binsufficient[ _](balance|credits?|funds|quota)\b|\bout of credits?\b|\bno resource package\b"
    r"|\brecharge\b|\btop[ -]?up\b|\bbilling\b|\bpayment required\b|\bcredit balance\b"
    r"|\bexceeded your current quota\b",
    re.I,
)


def _failure(error: Any) -> str:
    """The fixed sentence for a failed run's error: why, when it's the model provider's refusal."""
    found = _PROVIDER_REFUSAL.match(error[:4096]) if isinstance(error, str) else None
    if found is None:
        return FAILED
    status, said = int(found.group(1)), found.group(2)
    if status == 402 or (status in (400, 403, 429) and _OUT_OF_CREDIT.search(said)):
        return OUT_OF_CREDIT
    if status == 401:
        return KEY_REFUSED
    if status == 429:
        return RATE_LIMITED
    return FAILED
