"""Hermes calls you (#449): call watches, the scheduled checks that phone the
user when something happens ("call me if the homelab is down for more than
10 minutes").

The bookkeeping lives here, not in the model's prompt, so a small model
can't get it wrong. Two tools:

- ``conduit_call_watch`` (in chats) lists, sets, syncs and removes the
  user's call watches. Each is a Hermes cron job named "Call watch: <what>",
  written through Hermes's own ``cronjob`` function (the one
  ``cronjob_manage`` runs) with a run prompt this module writes. A watch
  with the same name is the same watch, so asking twice never adds a second
  job, and ``sync`` makes the whole set match the user's What's worth a
  call note in one call.
- ``conduit_watch_report`` (in a run of a watch) takes whether the thing is
  happening. This module keeps the incident per job (first seen, called),
  waits out ``for_minutes`` and the allowed hours, calls once per incident
  through the usual call path (``calls.tool_watch``), and tells the run
  exactly what to reply.

What each watch waits for, and its open incident, live in the profile's
``conduit-call-watches.json``, keyed by cron job id. Watches set up before
0.17.0 (cron jobs that load the calling skill) show up as older watches;
setting one by its id moves it onto this module's prompt.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

from ...calls_store import _exclusive  # ty: ignore[import-not-found]
from . import calls
from .watch_report import RUN_NOTE as RUN_NOTE
from .watch_report import _cron_job_of as _cron_job_of
from .watch_report import _report as _report
from .watch_report import is_watch_run as is_watch_run
from .watch_report import report as report
from .watch_report import run_note as run_note
from .watch_schema import CONFIG_KEYS as CONFIG_KEYS
from .watch_schema import EVENT_KEYS as EVENT_KEYS
from .watch_schema import EVERY_BOUNDS as EVERY_BOUNDS
from .watch_schema import MAX_FOR_MINUTES as MAX_FOR_MINUTES
from .watch_schema import MAX_HOW_CHARS as MAX_HOW_CHARS
from .watch_schema import MAX_SAW_CHARS as MAX_SAW_CHARS
from .watch_schema import MAX_UNLESS_CHARS as MAX_UNLESS_CHARS
from .watch_schema import MAX_WATCHES as MAX_WATCHES
from .watch_schema import MAX_WHAT_CHARS as MAX_WHAT_CHARS
from .watch_schema import NAME_PREFIX as NAME_PREFIX
from .watch_schema import OLDER_SKILL as OLDER_SKILL
from .watch_schema import PROMPT_VERSION as PROMPT_VERSION
from .watch_schema import REPORT_EXAMPLE as REPORT_EXAMPLE
from .watch_schema import REPORT_RETRY as REPORT_RETRY
from .watch_schema import REPORT_SCHEMA as REPORT_SCHEMA
from .watch_schema import REPORT_SHAPE as REPORT_SHAPE
from .watch_schema import REPORT_TOOL as REPORT_TOOL
from .watch_schema import SETTINGS_LINK as SETTINGS_LINK
from .watch_schema import SETUP_SCHEMA as SETUP_SCHEMA
from .watch_schema import SETUP_TOOL as SETUP_TOOL
from .watch_schema import STALE_S as STALE_S
from .watch_schema import TOOLSET as TOOLSET
from .watch_store import FILE_NAME as FILE_NAME
from .watch_store import WatchStore as WatchStore
from .watch_text import _clip as _clip
from .watch_text import _hours_text as _hours_text
from .watch_text import _key as _key
from .watch_text import _line as _line
from .watch_text import _minutes as _minutes
from .watch_text import _tell as _tell
from .watch_text import _text as _text
from .watch_text import default_every as default_every
from .watch_text import in_hours as in_hours
from .watch_text import parse_hours as parse_hours
from .watch_text import run_prompt as run_prompt

logger = logging.getLogger("hermes.plugins.conduit_push")


_thread_lock = threading.Lock()
_setup_thread_lock = threading.Lock()


# --- Registration --------------------------------------------------------------


def register(ctx: Any, *, is_child: Callable[[Any], bool] = lambda _: False) -> None:
    """Registers both tools, if this Hermes supports plugin tools. A Hermes
    that refuses them keeps everything else working."""
    if not hasattr(ctx, "register_tool"):
        return

    def _setup_handler(args: Any, session_id: Any = None, task_id: Any = None, **_: Any) -> str:
        return setup(args, session_id=session_id, task_id=task_id, is_child=is_child)

    for name, schema, handler, check, emoji in (
        (SETUP_TOOL, SETUP_SCHEMA, _setup_handler, setup_available, "⏰"),
        (REPORT_TOOL, REPORT_SCHEMA, _report_handler, report_available, "📋"),
    ):
        tool = {
            "name": name,
            "toolset": TOOLSET,
            "schema": schema,
            "handler": handler,
            "check_fn": check,
        }
        try:
            try:
                ctx.register_tool(**tool, description=schema["description"], emoji=emoji)
            except TypeError:
                ctx.register_tool(**tool)
        except Exception:
            logger.warning("conduit_push: could not register %s", name, exc_info=True)


def _report_handler(args: Any, session_id: Any = None, task_id: Any = None, **_: Any) -> str:
    return report(args, session_id=session_id, task_id=task_id)


# Hermes caches a tool's availability for the whole process for a while,
# across chats and cron runs, so these can't depend on which one is asking:
# the handlers check the session instead.


def setup_available() -> bool:
    """For a profile whose calls can ring (calls.can_ring) on a Hermes with cron jobs."""
    try:
        return calls.can_ring() and _cronjob() is not None
    except Exception:
        return False


def report_available() -> bool:
    """For a profile whose calls can ring (calls.can_ring)."""
    try:
        return calls.can_ring()
    except Exception:
        return False


def _cronjob() -> Callable[..., str] | None:
    """Hermes's own cron job function, or None on a Hermes without it."""
    try:
        from tools.cronjob_tools import cronjob  # ty: ignore[import-not-found]
    except Exception:
        return None
    return cronjob


def _now() -> datetime:
    """The time in Hermes's configured zone, else the host's."""
    try:
        from hermes_time import now  # ty: ignore[import-not-found]

        return now()
    except Exception:
        return datetime.now().astimezone()


def _clock() -> float:
    return time.time()


def _store() -> WatchStore:
    return WatchStore(get_hermes_home(), clock=_clock)


# --- Setting watches up ----------------------------------------------------------


class JobsUnavailable(Exception):
    """Hermes couldn't list its scheduled jobs."""


def setup(
    args: Any,
    *,
    session_id: Any = None,
    task_id: Any = None,
    is_child: Callable[[Any], bool] = lambda _: False,
) -> str:
    try:
        return _answer(
            **_setup(args if isinstance(args, dict) else {}, session_id, is_child, task_id=task_id)
        )
    except JobsUnavailable as error:
        return _answer(
            ok=False,
            error="unavailable",
            note=f"The scheduled jobs couldn't be read ({error}), so nothing was changed. Tell the user.",
        )
    except Exception:
        logger.warning("%s failed", SETUP_TOOL, exc_info=True)
        return _answer(
            ok=False,
            error="unavailable",
            note="The call watches couldn't be changed. Tell the user in your reply.",
        )


def _setup(
    args: dict[str, Any],
    session_id: Any,
    is_child: Callable[[Any], bool] = lambda _: False,
    task_id: Any = None,
) -> dict[str, Any]:
    if _cron_job_of(session_id, task_id) is not None:
        return {
            "ok": False,
            "error": "in_a_run",
            "note": f"A scheduled run can't set up call watches. In a call watch's run, report with {REPORT_TOOL}.",
        }
    action = str(args.get("action") or "").strip().lower()
    # A subagent can be steered by what its tools read, and a watch is a
    # scheduled job that may call the user, so changes come only from the
    # main conversation, as calls and settings do.
    if action != "list" and is_child(session_id.strip() if isinstance(session_id, str) else ""):
        return {
            "ok": False,
            "error": "subagent",
            "note": "Only the main conversation can change call watches. Report back; the main agent can ask.",
        }
    if not calls.can_ring():
        return {
            "ok": False,
            "error": "not_paired",
            "note": (
                "This Hermes profile isn't paired with the Conduit app on an iPhone, and Conduit on a computer "
                "hasn't asked for calls lately, so it can't call. Say so in your reply."
            ),
        }
    cronjob = _cronjob()
    if cronjob is None:
        return {
            "ok": False,
            "error": "unavailable",
            "note": "This Hermes can't schedule jobs, so it can't keep a call watch. Say so in your reply.",
        }
    with _one_setup_at_a_time():
        if action == "list":
            return _list(cronjob)
        if action == "set":
            return _set(cronjob, args.get("watch"))
        if action == "sync":
            return _sync(cronjob, args.get("watches"))
        if action == "remove":
            return _remove(cronjob, args.get("id"))
    return {"ok": False, "error": "invalid", "note": "Use action list, set, sync or remove."}


@contextmanager
def _one_setup_at_a_time() -> Generator[None]:
    # Two chats of the profile (or the gateway and the CLI) each list the
    # jobs, then create or change them: without this, both would create the
    # same watch, or a list would drop the config of a watch created
    # meanwhile. Its own lock file: each config write takes the store's.
    path = _store().path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _setup_thread_lock,
        open(path.with_name(f".{path.name}.setup.lock"), "a+b") as handle,
        _exclusive(handle),
    ):
        yield


def _list(cronjob: Callable[..., str]) -> dict[str, Any]:
    found = _call_watches(cronjob)
    finished = _store().done()
    watches = [
        {**_view(job, config), **({"finished": True} if job["job_id"] in finished else {})}
        for job, config in found
    ]
    note = (
        "The user has no call watches yet."
        if not watches
        else (
            "These are the user's call watches. Older ones were set up before this tool: set one by its id to keep "
            "it up to date here."
        )
        if any(view.get("older") for view in watches)
        else "These are the user's call watches."
    )
    if finished & {job["job_id"] for job, _ in found}:
        note += (
            " Finished ones were one-time watches that already called and stopped: setting one again starts "
            "it over, and the user can have you remove them."
        )
    # A finished watch's runs are paused: setting it again to fix them
    # would start it over and ring again for an event that's over.
    if any(
        _toolsets_with_conduit(job) is not None for job, _ in found if job["job_id"] not in finished
    ):
        note += (
            f" Some can't report: their runs don't get the {TOOLSET} tools. Set each of those again to fix "
            "it (the same watch is fine)."
        )
    return {"ok": True, "watches": watches, "note": note}


def _set(cronjob: Callable[..., str], raw: Any) -> dict[str, Any]:
    watch, problem = _watch(raw)
    if problem:
        return {"ok": False, "error": "invalid", "note": problem}
    existing = _call_watches(cronjob)
    result, problem = _apply(cronjob, watch, existing)
    if problem:
        return {"ok": False, "error": "invalid", "note": problem}
    lead = {
        "created": "The watch is set up.",
        "changed": "The watch is changed.",
        "unchanged": "The watch was already like this.",
    }[result["result"]]
    return {"ok": True, **result, "note": _tell(lead)}


def _sync(cronjob: Callable[..., str], raw: Any) -> dict[str, Any]:
    if not isinstance(raw, list):
        return {
            "ok": False,
            "error": "invalid",
            "note": "Pass watches: a list with every watch the note describes (it can be empty).",
        }
    if len(raw) > MAX_WATCHES:
        return {"ok": False, "error": "invalid", "note": f"Up to {MAX_WATCHES} watches."}
    wanted = []
    for index, item in enumerate(raw, start=1):
        watch, problem = _watch(item)
        if problem:
            return {
                "ok": False,
                "error": "invalid",
                "note": f"Watch {index}: {problem} Nothing was changed.",
            }
        if any(_key(watch["what"]) == _key(other["what"]) for other in wanted):
            return {
                "ok": False,
                "error": "invalid",
                "note": f'Two watches are named "{watch["what"]}": make them one. Nothing was changed.',
            }
        wanted.append(watch)
    existing = _call_watches(cronjob)
    # Check every id before changing anything, so a bad one changes nothing.
    ids = {job["job_id"] for job, _ in existing}
    for index, watch in enumerate(wanted, start=1):
        if watch["id"] and watch["id"] not in ids:
            return {
                "ok": False,
                "error": "invalid",
                "note": f"Watch {index}: no call watch has the id {watch['id']} (see list). Nothing was changed.",
            }
    done: dict[str, list[dict[str, Any]]] = {"created": [], "changed": [], "unchanged": []}
    touched: set[str] = set()
    for watch in wanted:
        result, problem = _apply(cronjob, watch, existing, restart=False)
        if problem:
            done_so_far = {key: [view["what"] for view in views] for key, views in done.items()}
            return {
                "ok": False,
                "error": "invalid",
                **done_so_far,
                "note": f'"{watch["what"]}": {problem} The ones listed were already done.',
            }
        done[result["result"]].append(result["watch"])
        job_id = result["watch"]["id"]
        touched.add(job_id)
        # As the jobs are now, without listing them again.
        config = {key: watch[key] for key in CONFIG_KEYS}
        previous = next((job for job, _ in existing if job["job_id"] == job_id), {})
        existing = [entry for entry in existing if entry[0]["job_id"] != job_id]
        existing.append(
            ({**previous, "job_id": job_id, "name": NAME_PREFIX + watch["what"]}, config)
        )
    left = [
        {"id": job["job_id"], "what": _what_of(job, config)}
        for job, config in existing
        if job["job_id"] not in touched
    ]
    note = "Tell the user what you created and changed, or that nothing needed changing."
    if left:
        note += (
            " The note no longer mentions the watches in not_in_note; they may have been set up in a chat. "
            "Name them and ask whether to stop them. Remove one only after a yes."
        )
    return {"ok": True, **done, "not_in_note": left, "note": _tell(note)}


def _remove(cronjob: Callable[..., str], raw_id: Any) -> dict[str, Any]:
    job_id = str(raw_id or "").strip()
    for job, config in _call_watches(cronjob):
        if job["job_id"] == job_id:
            answer = _call(cronjob, action="remove", job_id=job_id)
            if not answer.get("success"):
                return {
                    "ok": False,
                    "error": "unavailable",
                    "note": f"It couldn't be removed: {answer.get('error') or 'unknown error'}.",
                }
            _store().drop(job_id)
            return {
                "ok": True,
                "removed": _what_of(job, config),
                "note": "Tell the user it's stopped.",
            }
    return {
        "ok": False,
        "error": "invalid",
        "note": "No call watch has that id. Use list to see them.",
    }


def _apply(
    cronjob: Callable[..., str],
    watch: dict[str, Any],
    existing: list[tuple[dict[str, Any], dict[str, Any] | None]],
    *,
    restart: bool = True,
) -> tuple[dict[str, Any], str | None]:
    """Changes the matching watch, or creates it. ``(result, problem)``.
    A one-time watch that had its call starts over when ``restart`` (the
    user set it again) or when what it watches changed; a sync of a note
    that still describes it unchanged leaves it finished, so it never rings
    twice for the same event."""
    match = None
    for job, config in existing:
        if watch["id"] and job["job_id"] == watch["id"]:
            match = (job, config)
            break
        if not watch["id"] and _key(_what_of(job, config)) == _key(watch["what"]):
            match = (job, config)
            break
    if watch["id"] and match is None:
        return {}, f"No call watch has the id {watch['id']}. Use list to see them."
    config = {key: watch[key] for key in CONFIG_KEYS}
    fields = {
        "name": NAME_PREFIX + watch["what"],
        "prompt": run_prompt(config),
        "schedule": f"every {config['every_minutes']}m",
    }
    # Its runs need the report: a job whose runs wouldn't get it lists the
    # toolsets they'd have, plus this plugin's.
    toolsets = _toolsets_with_conduit(match[0] if match else None)
    if toolsets is not None:
        fields["enabled_toolsets"] = toolsets
    finished = _store().done()
    if match is None:
        if len([job for job, _ in existing if job["job_id"] not in finished]) >= MAX_WATCHES:
            return (
                {},
                f"There are already {MAX_WATCHES} call watches. Ask the user which one to stop first.",
            )
        answer = _call(cronjob, action="create", **fields)
        job_id = str(answer.get("job_id") or "")
        if not answer.get("success") or not job_id:
            return {}, f"The job couldn't be created: {answer.get('error') or 'unknown error'}."
        _store().put(job_id, config)
        return {"result": "created", "watch": _summary(job_id, config)}, None
    job, stored = match
    job_id = job["job_id"]
    summary = _summary(job_id, config, state=job.get("state"))
    if job_id in finished:
        if (
            not restart
            and stored is not None
            and all(stored.get(key) == config[key] for key in EVENT_KEYS)
        ):
            # The note still describes the same event (how often it checks
            # aside): it already called about it.
            return {"result": "unchanged", "watch": {**summary, "finished": True}}, None
        if len([other for other, _ in existing if other["job_id"] not in finished]) >= MAX_WATCHES:
            return (
                {},
                f"There are already {MAX_WATCHES} call watches. Ask the user which one to stop first.",
            )
        # Set again: it checks from now on, as a new watch.
        answer = _call(cronjob, action="update", job_id=job_id, **fields)
        if not answer.get("success"):
            return {}, f"The job couldn't be changed: {answer.get('error') or 'unknown error'}."
        store = _store()
        if not _call(cronjob, action="resume", job_id=job_id).get("success"):
            # The job has the new details but stays paused: so does the store.
            store.put(job_id, config, reset=True)
            store.finish(job_id)
            return (
                {},
                "The job was changed but couldn't be resumed, so it stays stopped. Tell the user.",
            )
        store.put(job_id, config, reset=True)
        summary.pop("state", None)
        return {"result": "changed", "watch": summary}, None
    if stored == config and job.get("name") == fields["name"] and toolsets is None:
        return {"result": "unchanged", "watch": summary}, None
    if stored is None:
        # An older watch: it loaded the calling skill and kept its own state,
        # maybe in a script that skips quiet runs. The report needs every run.
        fields.update(skills=[], script="", monitor_script="", monitor_url="")
    answer = _call(cronjob, action="update", job_id=job_id, **fields)
    if not answer.get("success"):
        return {}, f"The job couldn't be changed: {answer.get('error') or 'unknown error'}."
    # What counts as happening changed: an open incident starts over.
    _store().put(
        job_id,
        config,
        reset=stored is None or any(stored.get(key) != config[key] for key in EVENT_KEYS),
    )
    return {"result": "changed", "watch": summary}, None


def _call_watches(
    cronjob: Callable[..., str],
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """The user's call watches as ``(job, config)``: the jobs this module
    set up, and older ones (named "Call watch: ..." or loading the calling
    skill) with no config. Configs of jobs that are gone are dropped."""
    answer = _call(cronjob, action="list", include_disabled=True)
    if not answer.get("success") or not isinstance(answer.get("jobs"), list):
        # Never guess from an empty list: every watch would look missing.
        raise JobsUnavailable(str(answer.get("error") or "the scheduled jobs couldn't be read"))
    jobs = [job for job in answer["jobs"] if isinstance(job, dict) and job.get("job_id")]
    store = _store()
    configs = store.configs()
    present = {str(job["job_id"]) for job in jobs}
    gone = [job_id for job_id in configs if job_id not in present]
    if gone:
        store.drop(*gone)
    watches = []
    for job in jobs:
        job_id = str(job["job_id"])
        name = str(job.get("name") or "")
        older = name.casefold().startswith(NAME_PREFIX.casefold()) or OLDER_SKILL in (
            job.get("skills") or []
        )
        if job_id in configs or older:
            watches.append(({**job, "job_id": job_id}, configs.get(job_id)))
    return watches


def _call(cronjob: Callable[..., str], **kwargs: Any) -> dict[str, Any]:
    try:
        answer = json.loads(cronjob(**kwargs))
    except Exception:
        # The details stay in the log: the note may be read out to the user.
        logger.warning("conduit_push: cronjob %s failed", kwargs.get("action"), exc_info=True)
        return {"success": False, "error": "Hermes's scheduler failed"}
    return answer if isinstance(answer, dict) else {"success": False, "error": "unexpected answer"}


def _watch(raw: Any) -> tuple[dict[str, Any], str | None]:
    """A checked watch from the model's arguments, or a problem to tell it."""
    if not isinstance(raw, dict):
        return {}, "Pass the watch with at least what and how."
    what = _line(raw.get("what"))
    if what.casefold().startswith(NAME_PREFIX.casefold()):
        what = what[len(NAME_PREFIX) :].strip()
    if not what:
        return {}, 'Give what: a few words naming what\'s watched ("homelab down").'
    if len(what) > MAX_WHAT_CHARS:
        return {}, f"Keep what to a few words (up to {MAX_WHAT_CHARS} characters)."
    how = _text(raw.get("how"))
    if not how:
        return {}, (
            "Give how: how a run checks it on its own (the command, address or page, and what counts). "
            "If you don't know, ask the user."
        )
    if len(how) > MAX_HOW_CHARS:
        return {}, f"Keep how under {MAX_HOW_CHARS} characters."
    unless = _text(raw.get("unless"))
    if len(unless) > MAX_UNLESS_CHARS:
        return {}, f"Keep unless under {MAX_UNLESS_CHARS} characters."
    for_minutes = _minutes(raw.get("for_minutes"), 0)
    if for_minutes is None or not 0 <= for_minutes <= MAX_FOR_MINUTES:
        return {}, f"for_minutes is a whole number of minutes from 0 to {MAX_FOR_MINUTES}."
    every = _minutes(raw.get("every_minutes"), default_every(for_minutes))
    if every is None or not EVERY_BOUNDS[0] <= every <= EVERY_BOUNDS[1]:
        return (
            {},
            f"every_minutes is a whole number from {EVERY_BOUNDS[0]} to {EVERY_BOUNDS[1]}, or leave it out.",
        )
    hours = _line(raw.get("hours"))
    if hours and parse_hours(hours) is None:
        return {}, (
            'hours is local time as HH:MM-HH:MM ("09:00-24:00" for "never before 9 am"), or leave it '
            "out for any time."
        )
    once = raw.get("once")
    if isinstance(once, str) and once.strip().casefold() in ("true", "false"):
        once = once.strip().casefold() == "true"
    if once is not None and not isinstance(once, bool):
        return {}, "once is true or false, or leave it out."
    return {
        "id": _line(raw.get("id")),
        "what": what,
        "how": how,
        "unless": unless,
        "for_minutes": for_minutes,
        "every_minutes": every,
        "hours": _hours_text(hours) if hours else "",
        "once": once is True,
    }, None


def _toolsets_with_conduit(job: dict[str, Any] | None) -> list[str] | None:
    """The toolsets a watch's job needs so its runs get this plugin's, or
    None when they already do (or it can't be told)."""
    own = (job or {}).get("enabled_toolsets")
    if isinstance(own, list):
        return None if TOOLSET in own else [*own, TOOLSET]
    cron = _cron_toolsets()
    return None if cron is None else [*cron, TOOLSET]


def _cron_toolsets() -> list[str] | None:
    """The toolsets a job without its own list runs with (the cron
    platform's), when they leave this plugin's out; else None. Uses Hermes's
    own helpers (hermes_cli.tools_config, as of hermes-agent c5733167): if
    they change, this answers None and jobs keep cron's toolsets."""
    try:
        from hermes_cli.config import load_config  # ty: ignore[import-not-found]
        from hermes_cli.tools_config import _get_platform_tools, _get_plugin_toolset_keys  # ty: ignore[import-not-found]

        if TOOLSET not in _get_plugin_toolset_keys():
            return None  # Hermes hasn't seen this plugin's toolset: it can't say
        tools = _get_platform_tools(load_config(), "cron")
    except Exception:
        return None
    return None if TOOLSET in tools else sorted(tools)


def _summary(job_id: str, config: dict[str, Any], state: Any = None) -> dict[str, Any]:
    view = {
        "id": job_id,
        "name": NAME_PREFIX + config["what"],
        "what": config["what"],
        "checks_every_minutes": config["every_minutes"],
        "calls_after_minutes": config["for_minutes"],
    }
    if config["hours"]:
        view["calls_only_between"] = config["hours"]
    if config["unless"]:
        view["unless"] = config["unless"]
    if config["once"]:
        view["stops_after_its_call"] = True
    if state and state != "scheduled":
        # Paused, say: it doesn't check until it's resumed.
        view["state"] = state
    return view


def _view(job: dict[str, Any], config: dict[str, Any] | None) -> dict[str, Any]:
    if config is None:
        view = {
            "id": job["job_id"],
            "name": str(job.get("name") or ""),
            "what": _what_of(job, None),
            "older": True,
            "prompt_preview": str(job.get("prompt_preview") or ""),
        }
    else:
        view = {**_summary(job["job_id"], config), "how": config["how"]}
    view["schedule"] = job.get("schedule")
    if job.get("state") and job.get("state") != "scheduled":
        view["state"] = job["state"]
    return view


def _what_of(job: dict[str, Any], config: dict[str, Any] | None) -> str:
    if config is not None:
        return config["what"]
    name = str(job.get("name") or "")
    return (
        name[len(NAME_PREFIX) :].strip()
        if name.casefold().startswith(NAME_PREFIX.casefold())
        else name
    )


# --- Reporting from a run -------------------------------------------------------------


# --- Storage ---------------------------------------------------------------------------


def _answer(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)
