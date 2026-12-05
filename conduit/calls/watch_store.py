"""Call watches saved on disk, one file per Hermes home."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ... import cron_store  # ty: ignore[import-not-found]
from ...calls_store import _exclusive  # ty: ignore[import-not-found]
from . import call_watches
from .watch_schema import PROMPT_VERSION, STALE_S
from .watch_text import in_hours

FILE_NAME = "conduit-call-watches.json"


VERSION = 1


class WatchStore:
    """Each watch's config and open incident, keyed by cron job id."""

    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def configs(self) -> dict[str, dict[str, Any]]:
        return {job_id: entry["config"] for job_id, entry in self._load()["watches"].items()}

    def put(self, job_id: str, config: dict[str, Any], *, reset: bool = False) -> None:
        with self._locked() as state:
            entry: dict[str, Any] = state["watches"].get(job_id) or {
                "config": None,
                "incident": None,
            }
            entry["config"] = dict(config)
            entry["prompt"] = PROMPT_VERSION  # set and sync write the current prompt
            if reset:
                entry["incident"] = None
            entry.pop("done", None)
            state["watches"][job_id] = entry

    def stale_prompts(self) -> dict[str, dict[str, Any]]:
        """The watches whose job still carries an older run_prompt."""
        return {
            job_id: entry["config"]
            for job_id, entry in self._load()["watches"].items()
            if entry.get("prompt") != PROMPT_VERSION
        }

    def mark_prompt(self, job_id: str) -> None:
        with self._locked() as state:
            entry = state["watches"].get(job_id)
            if entry is not None:
                entry["prompt"] = PROMPT_VERSION

    def uncall(self, job_id: str) -> None:
        """The call couldn't be queued yet: the next run tries again."""
        with self._locked() as state:
            entry = state["watches"].get(job_id) or {}
            incident = entry.get("incident")
            # A one-time watch another run of it finished meanwhile stays
            # finished: its job is paused, and it must never ring again.
            if incident is not None and not entry.get("done"):
                incident["called"] = False

    def finish(self, job_id: str) -> None:
        """A one-time watch had its call (or its run told the user why not)."""
        with self._locked() as state:
            entry = state["watches"].get(job_id)
            if entry is not None:
                entry["done"] = True

    def done(self) -> set[str]:
        """The one-time watches that have had their call."""
        return {job_id for job_id, entry in self._load()["watches"].items() if entry.get("done")}

    def drop(self, *job_ids: str) -> None:
        with self._locked() as state:
            for job_id in job_ids:
                state["watches"].pop(job_id, None)

    def report(self, job_id: str, happening: bool, when: datetime) -> dict[str, Any]:
        """What this run's finding means, with the incident updated."""
        now = self.clock()
        with self._locked() as state:
            entry = state["watches"].get(job_id)
            if entry is None:
                # Not one of these watches, or removed since the run began.
                return {"status": "older"}
            if entry.get("done"):
                # A one-time watch that already called: a run already under
                # way, or the job resumed by hand, never rings again.
                return {"status": "done"}
            config = entry["config"]
            incident = entry["incident"]
            if config["once"] and incident is not None and incident["called"]:
                # Its event stays true once it came, and a run that later
                # reads it as over ("the reminder was sent") would open a
                # new incident and ring again (notifier #775). Also a watch
                # changed to once after its call.
                entry["done"] = True
                return {"status": "done"}
            if not happening:
                entry["incident"] = None
                return {"status": "cleared" if incident and incident["called"] else "quiet"}
            every_s = int(config["every_minutes"]) * 60
            if (
                incident is not None
                and not incident["called"]
                and now - incident["last_seen"] > max(3 * every_s, STALE_S)
            ):
                # No run saw it for a long while (Hermes was down, the job
                # paused): what lasted then isn't known, so it starts over.
                incident = None
            if incident is None:
                incident = entry["incident"] = {"since": now, "last_seen": now, "called": False}
            incident["last_seen"] = now
            if incident["called"]:
                return {"status": "already_called"}
            for_minutes = int(config["for_minutes"])
            minutes = int((now - incident["since"]) // 60)
            if now - incident["since"] < for_minutes * 60:
                return {"status": "waiting", "minutes": minutes, "for_minutes": for_minutes}
            hours = config["hours"]
            if not in_hours(hours, when):
                return {"status": "outside_hours", "hours": hours}
            incident["called"] = True
            return {"status": "call", "once": config["once"]}

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the watches it couldn't read, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw)

    @contextmanager
    def _locked(self) -> Generator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with call_watches._thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            after = _encoded(state)
            if after != before or not self.path.exists():
                temporary = self.path.with_name(
                    f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    file.write(after)
                temporary.chmod(0o600)
                temporary.replace(self.path)
                self.path.chmod(0o600)


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"


def _normalized(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    watches: dict[str, dict[str, Any]] = {}
    stored: dict[str, Any] = raw["watches"] if isinstance(raw.get("watches"), dict) else {}
    for job_id, entry in stored.items():
        # The cron contract's own id rule, as run detection reads it.
        if cron_store.valid_job_id(job_id) is None or not isinstance(entry, dict):
            continue
        config = _stored_config(entry.get("config"))
        if config is not None:
            watches[job_id] = {
                "config": config,
                "incident": _stored_incident(entry.get("incident")),
            }
            if isinstance(entry.get("prompt"), int) and not isinstance(entry.get("prompt"), bool):
                watches[job_id]["prompt"] = entry["prompt"]
            if entry.get("done") is True:
                watches[job_id]["done"] = True
    return {"v": VERSION, "watches": watches}


def _stored_config(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    config, problem = call_watches._watch({**value, "id": ""})
    if problem:
        return None
    del config["id"]
    return config


def _stored_incident(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    since, last_seen = value.get("since"), value.get("last_seen")
    if not all(
        isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
        for at in (since, last_seen)
    ):
        return None
    return {
        "since": float(since),
        "last_seen": float(last_seen),
        "called": value.get("called") is True,
    }
