"""Validate and reconcile scheduled Call Me watches."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

from . import call_watches as _runtime
from . import calls
from .calls_store import _exclusive
from .watch_report import _cron_job_of
from .watch_schema import (
    CONFIG_KEYS,
    NAME_PREFIX,
    REPORT_TOOL,
    SETUP_TOOL,
    TOOLSET,
)
from .watch_text import (
    _key,
    _tell,
)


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
        return _runtime._answer(
            **_setup(args if isinstance(args, dict) else {}, session_id, is_child, task_id=task_id)
        )
    except JobsUnavailable as error:
        return _runtime._answer(
            ok=False,
            error="unavailable",
            note=f"The scheduled jobs couldn't be read ({error}), so nothing was changed. Tell the user.",
        )
    except Exception:
        _runtime.logger.warning("%s failed", SETUP_TOOL, exc_info=True)
        return _runtime._answer(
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
    cronjob = _runtime._cronjob()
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
    path = _runtime._store().path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _runtime._setup_thread_lock,
        open(path.with_name(f".{path.name}.setup.lock"), "a+b") as handle,
        _exclusive(handle),
    ):
        yield


def _list(cronjob: Callable[..., str]) -> dict[str, Any]:
    found = _runtime._call_watches(cronjob)
    finished = _runtime._store().done()
    watches = [
        {**_runtime._view(job, config), **({"finished": True} if job["job_id"] in finished else {})}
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
        _runtime._toolsets_with_conduit(job) is not None
        for job, _ in found
        if job["job_id"] not in finished
    ):
        note += (
            f" Some can't report: their runs don't get the {TOOLSET} tools. Set each of those again to fix "
            "it (the same watch is fine)."
        )
    return {"ok": True, "watches": watches, "note": note}


def _set(cronjob: Callable[..., str], raw: Any) -> dict[str, Any]:
    watch, problem = _runtime._watch(raw)
    if problem:
        return {"ok": False, "error": "invalid", "note": problem}
    existing = _runtime._call_watches(cronjob)
    result, problem = _runtime._apply(cronjob, watch, existing)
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
    if len(raw) > _runtime.MAX_WATCHES:
        return {"ok": False, "error": "invalid", "note": f"Up to {_runtime.MAX_WATCHES} watches."}
    wanted = []
    for index, item in enumerate(raw, start=1):
        watch, problem = _runtime._watch(item)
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
    existing = _runtime._call_watches(cronjob)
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
        result, problem = _runtime._apply(cronjob, watch, existing, restart=False)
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
        config = {key: watch[key] for key in CONFIG_KEYS}
        previous = next((job for job, _ in existing if job["job_id"] == job_id), {})
        existing = [entry for entry in existing if entry[0]["job_id"] != job_id]
        existing.append(
            ({**previous, "job_id": job_id, "name": NAME_PREFIX + watch["what"]}, config)
        )
    left = [
        {"id": job["job_id"], "what": _runtime._what_of(job, config)}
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
    for job, config in _runtime._call_watches(cronjob):
        if job["job_id"] == job_id:
            answer = _runtime._call(cronjob, action="remove", job_id=job_id)
            if not answer.get("success"):
                return {
                    "ok": False,
                    "error": "unavailable",
                    "note": f"It couldn't be removed: {answer.get('error') or 'unknown error'}.",
                }
            _runtime._store().drop(job_id)
            return {
                "ok": True,
                "removed": _runtime._what_of(job, config),
                "note": "Tell the user it's stopped.",
            }
    return {
        "ok": False,
        "error": "invalid",
        "note": "No call watch has that id. Use list to see them.",
    }
