"""The report a call watch's cron run makes, and the call it places."""

from __future__ import annotations

import json
import logging
from typing import Any

from ... import cron_runs  # ty: ignore[import-not-found]
from . import call_watches, calls
from .watch_schema import (
    MAX_SAW_CHARS,
    REPORT_EXAMPLE,
    REPORT_RETRY,
    REPORT_SHAPE,
    REPORT_TOOL,
    SETTINGS_LINK,
    SETUP_TOOL,
)
from .watch_store import (
    WatchStore,
)
from .watch_text import _clip, _line, run_prompt

logger = logging.getLogger("hermes.plugins.conduit_push")


def report(args: Any, *, session_id: Any = None, task_id: Any = None) -> str:
    try:
        return call_watches._answer(
            **_report(args if isinstance(args, dict) else {}, session_id, task_id)
        )
    except Exception:
        logger.warning("%s failed", REPORT_TOOL, exc_info=True)
        return call_watches._answer(
            ok=False,
            error="unavailable",
            reply="[SILENT]",
            note="The report couldn't be kept. Reply with exactly [SILENT].",
        )


NO_FIELDS = (
    f"happening didn't reach {REPORT_TOOL}, so nothing was reported. Through tool_call its fields go under "
    'arguments: anything under "parameters", or beside arguments, is dropped on the way. Don\'t resend '
    f"the same call: send exactly this, with your own values: {REPORT_EXAMPLE}"
)


# Where a model nests the report's fields one level down in a direct call.
NESTED_FIELDS = ("arguments", "parameters", "args", "input")


def _report_fields(args: dict[str, Any]) -> dict[str, Any]:
    """The report's fields, also when a model wrapped them one level down
    ({"parameters": {"happening": false}}), as text or not."""
    if "happening" in args:
        return args
    for key in NESTED_FIELDS:
        inner = args.get(key)
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                continue
        if isinstance(inner, dict) and "happening" in inner:
            # A field left beside the wrapper ("saw" at the top) still counts;
            # the nested copy wins where both have one.
            return {**{k: v for k, v in args.items() if k != key}, **inner}
    return args


SILENT = "Reply with exactly [SILENT] and nothing else: it tells Hermes there's nothing to send."


def _report(args: dict[str, Any], session_id: Any, task_id: Any = None) -> dict[str, Any]:
    job_id = _cron_job_of(session_id, task_id)
    if job_id is None:
        return {
            "ok": False,
            "error": "not_a_watch_run",
            "note": f"{REPORT_TOOL} is only for a run of a call watch. To set one up, use {SETUP_TOOL}.",
        }
    args = _report_fields(args)
    if "happening" not in args:
        # Through tool_call, fields anywhere but under arguments are dropped
        # before they get here: say so, with the call to copy.
        logger.info(
            "conduit_push: a call watch report arrived without happening (keys: %s)",
            ", ".join(sorted(map(str, args))) or "none",
        )
        return {"ok": False, "error": "no_fields", "note": NO_FIELDS}
    happening = args.get("happening")
    if isinstance(happening, str) and happening.strip().casefold() in ("true", "false"):
        # Weaker models quote it ("False"), above all through tool_call.
        happening = happening.strip().casefold() == "true"
    if not isinstance(happening, bool):
        return {"ok": False, "error": "invalid", "note": "Pass happening: true or false."}
    saw = _clip(_line(args.get("saw")), MAX_SAW_CHARS)
    store = call_watches._store()
    if happening and not saw:
        # Refusing would drop the call this run may owe: the watch's own
        # name says what it found instead.
        config = store.configs().get(job_id) or {}
        saw = _clip(
            f"Your call watch went off: {config['what']}."
            if config.get("what")
            else "Your call watch went off.",
            MAX_SAW_CHARS,
        )
    decision = store.report(job_id, happening, call_watches._now())
    status = decision["status"]
    if status == "older":
        # Set up before 0.17.0 (or by hand): its prompt says how it calls.
        return {
            "ok": False,
            "error": "older_watch",
            "note": (
                "This scheduled job wasn't set up with conduit_call_watch, so the report doesn't keep it. Do what its "
                "own prompt says, calling conduit_call_user if it says to."
            ),
        }
    if status == "quiet":
        return {
            "ok": True,
            "status": status,
            "reply": "[SILENT]",
            "note": f"Nothing to report. {SILENT}",
        }
    if status == "cleared":
        return {
            "ok": True,
            "status": status,
            "note": (
                "It has stopped happening since this watch last reported it. End with one short line saying it's "
                "over. Don't call."
            ),
        }
    if status == "waiting":
        return {
            "ok": True,
            "status": status,
            "reply": "[SILENT]",
            "note": (
                f"It has been happening for {decision['minutes']} of the {decision['for_minutes']} minutes this watch "
                f"waits before calling. Don't call yet. {SILENT}"
            ),
        }
    if status == "outside_hours":
        return {
            "ok": True,
            "status": status,
            "reply": "[SILENT]",
            "note": (
                f"It's outside the hours the user allows calls ({decision['hours']}). A run inside them calls if it's "
                f"still happening. {SILENT}"
            ),
        }
    if status == "already_called":
        return {
            "ok": True,
            "status": status,
            "reply": "[SILENT]",
            "note": f"You already called about this, and it's still happening. Don't call again. {SILENT}",
        }
    if status == "done":
        _pause(job_id)
        return {
            "ok": True,
            "status": status,
            "reply": "[SILENT]",
            "note": f"This one-time watch already called and has stopped. Don't call. {SILENT}",
        }
    answer = _place_call(store, job_id, session_id, saw, once=bool(decision.get("once")))
    if answer["status"] != "busy" and decision.get("once"):
        # Its call is placed (or the user is told why not): it checks no more.
        # Marked only now, so a list meanwhile can't remove a watch whose
        # call may still be refused by a full queue and tried again.
        store.finish(job_id)
        _pause(job_id)
        answer["note"] += (
            " This watch was for a one-time event, so it has stopped: say so in a few words."
        )
    return answer


def _pause(job_id: str) -> None:
    """Stops a one-time watch's runs. Paused, not removed: an older Hermes
    cancels a run that removes its own job, and the call rings only when the
    run ends. It stays listed as finished, so a sync of a note that still
    describes it leaves it be; setting it again starts it over."""
    cronjob = call_watches._cronjob()
    if cronjob is not None:
        call_watches._call(
            cronjob, action="pause", job_id=job_id, reason="Its one-time call is done."
        )


def _place_call(
    store: WatchStore, job_id: str, session_id: Any, saw: str, *, once: bool = False
) -> dict[str, Any]:
    # Time to call: the store already counts it as called, so a failure
    # below never rings twice. At most once per incident is the point: only
    # a full queue (which clears soon) tries again; anything else lasting
    # would post the same message every run, so this run's reply tells the
    # user once instead.
    if not isinstance(session_id, str) or not session_id:
        # A run known only by its task id: no turn end would match a call
        # keyed to it, so the user would never be rung.
        return {
            "ok": True,
            "status": "not_called",
            "note": (
                "It's time to call, but the call couldn't be set up. End with what you found in a few short lines."
            ),
        }
    try:
        calls.tool_watch(session_id, saw, asked=True)
    except Exception as error:
        if isinstance(error, ValueError) and str(error) == "calls_off":
            return {
                "ok": True,
                "status": "calls_off",
                "note": (
                    "It's time to call, but calls the user asks for are off in Conduit. End with what you found in a "
                    f"few short lines, and that they turn on Call when I ask in {SETTINGS_LINK} "
                    + (
                        "and then ask you to set this watch up again if it still matters."
                        if once
                        else "for this watch to ring."
                    )
                ),
            }
        if isinstance(error, ValueError) and str(error) == "too_many":
            # Other calls fill the queue for now: the next run calls.
            store.uncall(job_id)
            return {
                "ok": True,
                "status": "busy",
                "reply": "[SILENT]",
                "note": f"Too many calls are waiting right now; the next run tries again. {SILENT}",
            }
        if not isinstance(error, ValueError):
            logger.warning("conduit_push: a call watch couldn't place its call", exc_info=True)
        return {
            "ok": True,
            "status": "not_called",
            "note": (
                "It's time to call, but the call couldn't be set up. End with what you found in a few short lines."
            ),
        }
    return {
        "ok": True,
        "status": "calling",
        "note": (
            "The user's iPhone, or Conduit on their computer, rings when this run ends, unless their call limits hold it back, they're already in a "
            "voice call with you, or, with no iPhone, Conduit isn't open on their computer. End with what you found in a few short lines: the call opens on it. Don't say the phone is ringing."
        ),
    }


RUN_NOTE = (
    f"Report before you reply. If {REPORT_TOOL} isn't among your tools, call it through tool_call: "
    f"{REPORT_EXAMPLE} {REPORT_SHAPE} {REPORT_RETRY} Never reply [SILENT] only because it isn't listed: "
    "report first."
)


def run_note(session_id: Any, task_id: Any = None) -> str | None:
    """For a run of a watch whose job still carries an older prompt (set up
    before PROMPT_VERSION): puts the current prompt on the job for its next
    runs, and returns what this run, started on the old one, needs to know.
    None for every other turn."""
    job_id = _cron_job_of(session_id, task_id)
    if job_id is None:
        return None
    store = call_watches._store()
    if job_id not in store.stale_prompts():
        return None
    cronjob = call_watches._cronjob()
    # Under the setup lock, read again: a set or sync meanwhile wrote the
    # current prompt with its new config, which this mustn't put back.
    with call_watches._one_setup_at_a_time():
        config = store.stale_prompts().get(job_id)
        if config is None:
            # Refreshed meanwhile, but this run started on the old prompt.
            return RUN_NOTE
        if cronjob is not None and call_watches._call(
            cronjob, action="update", job_id=job_id, prompt=run_prompt(config)
        ).get("success"):
            store.mark_prompt(job_id)
    return RUN_NOTE


def _cron_job_of(session_id: Any, task_id: Any = None) -> str | None:
    # A gateway-owned run names its job only in the task id.
    return cron_runs.job_id(session_id, task_id)


def is_watch_run(session_id: Any, task_id: Any = None) -> bool:
    """Whether ``session_id`` (or ``task_id``) is a run of a watch this module set up."""
    job_id = _cron_job_of(session_id, task_id)
    if job_id is None:
        return False
    try:
        return job_id in call_watches._store().configs()
    except Exception:
        return False
