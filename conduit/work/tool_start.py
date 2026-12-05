"""Start workstreams and build their briefs."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from types import ModuleType

from ..rooms import room_work
from . import work_broker, work_coord, work_models, work_store, work_trees
from .related_work import _WORKTREE, _from_call, _related
from .tool_schemas import LINK_RULE
from .work_approvals import _yolo, workstream_rule
from .work_links import _link
from .work_notes import _read_notes
from .work_resolution import _tidy_worktree
from .work_text import _cut


def _start(
    runtime: ModuleType,
    home: Path,
    store: work_store.Store,
    broker: work_broker.Broker,
    args: dict,
    coordinator: str,
    room: room_work.Room | None = None,
) -> dict:
    # A model that guessed the schema (behind Tool Search) names the task
    # goal or task; a missing title comes from the instructions.
    instructions = next(
        (
            str(args[key]).strip()
            for key in ("instructions", "goal", "task", "prompt")
            if isinstance(args.get(key), str) and args[key].strip()
        ),
        "",
    )
    title = " ".join(str(args.get("title") or "").split()) or _cut(
        " ".join(instructions.split()[:6]), 60
    )
    if not title or not instructions:
        return {
            "ok": False,
            "error": "missing",
            "note": "Give the workstream a title and instructions.",
        }
    from ... import session_titles  # ty: ignore[import-not-found]

    if title.casefold() == session_titles.BOT_CHAT_TITLE.casefold():
        # The title names its session, and that one names the coordinator.
        return {
            "ok": False,
            "error": "title",
            "note": "That's the coordinator's own title. Give the workstream "
            "one that says what it's doing.",
        }
    if not args.get("new"):
        alike = _related(store, title, instructions, str(args.get("cwd") or "").strip())
        if alike:
            named = "; ".join(f"{work.ref} ({why})" for work, why in alike[:3])
            return {
                "ok": False,
                "error": "similar_work",
                "similar": [{**runtime._row(work), "why": why} for work, why in alike[:3]],
                "note": f"Open work looks like the same task or covers part of it: {named}. Send it there with "
                "work_send (work that finished picks it up where it left off), or call work_start "
                "again with new=true if this really is separate work.",
            }
    limit = store.max_running()
    cwd = str(args.get("cwd") or "").strip()
    if work_trees.missing(cwd):
        # Hermes would ignore it without a word and work in its default
        # folder, with the workstream believing it was in this one.
        return {
            "ok": False,
            "error": "no_such_folder",
            "note": f"There's no folder {cwd} on this host, so the workstream would have worked somewhere "
            "else without knowing. Give a folder that exists, or leave cwd out and say in the "
            "instructions where to work.",
        }
    # An ask's work takes the user's words the ask carried (issue 857).
    # A bad ask ref is refused in a room too, but a room's work quotes no one as the user.
    ask_words, refused = (
        ("", None)
        if room is not None and not args.get("ask")
        else _ask_words(runtime, home, store, args, runtime._bot_name(home), coordinator)
    )
    if refused is not None:
        return refused
    if room is not None:
        ask_words = ""
    # A model the user's words named for this one workstream (issue 2788), checked as Hermes' /model checks it
    # before anything is kept; the Workstream Model stays the default.
    picked = {}
    try:
        asked = work_models.requested(args)
        if asked:
            picked = work_models.check(home, work_broker.profile_of(home), asked)
    except work_models.Refused as error:
        return {"ok": False, "error": "model", "note": str(error)}
    # The count and the new row in one transaction: two starts in one turn
    # can't both take the last slot.
    # Started from a room: kept with the bot's Bot Chat (its note, its
    # fallback), reported back into the room it came from.
    requested_by = (
        {"by": "user", "via": coordinator}
        if room is None
        else {
            "by": "user",
            "via": "linked_room" if room.linked else "room",
            "room": room.room_id,
            "session": room.session_id,
        }
    )
    reply_to = (
        {"to": "coordinator", "session": coordinator} if room is None else runtime._room_reply(room)
    )
    executor = {"bot": work_broker.profile_of(home), **({"model": picked} if picked else {})}
    work = store.add(
        "workstream",
        title=title,
        goal=instructions,
        coordinator=coordinator,
        requested_by=requested_by,
        executor=executor,
        reply_to=reply_to,
        cwd=cwd,
        running_limit=limit,
    )
    if work is None:
        running = [
            runtime._row(work)
            for work in store.list(active_only=True)
            if work.kind == "workstream"
            and not _from_call(work)
            and work.status in ("starting", "running", "needs_you")
        ]
        return {
            "ok": False,
            "error": "busy",
            "running": running,
            "note": f"This bot already has {limit} workstreams running, its limit (the user sets it in "
            "Conduit: Edit Bot > Work). Wait for one, stop one, or send this to one of them.",
        }
    tree = None
    repo = work_trees.repo_root(cwd) if cwd else ""
    if args.get("worktree"):
        try:
            tree = work_trees.create(
                cwd,
                work_trees.name_for(work_broker.profile_of(home), work.ref, uuid.uuid4().hex[:6]),
            )
        except work_trees.WorktreeError as error:
            store.update(work.ref, status="failed", error=f"no worktree: {error}"[:300])
            return {
                "ok": False,
                "ref": work.ref,
                "error": "worktree",
                "note": f"Nothing was started: {error} Start it without worktree to work in the folder itself.",
            }
        store.set_meta(_WORKTREE + work.ref, json.dumps(tree))
        cwd, repo = tree["path"], tree.get("repo_root") or repo
    if repo:
        work = store.update(work.ref, cwd=cwd, repo=repo) or work
    same_repo = [
        other
        for other in store.list(active_only=True, limit=500)
        if repo
        and other.kind == "workstream"
        and other.ref != work.ref
        and other.repo == repo
        and other.status in runtime._RUNNING_STATES
        and not other.closed_at
    ]
    same_repo.sort(key=lambda other: other.created_at)
    item = None
    # "Same as bot chat" (no Workstream Model): the Bot Chat's own pick when it has one; without it,
    # session.create alone starts the workstream on the profile's model.default instead.
    # A Workstream Model of only a reasoning level runs the Bot Chat's model at that level.
    default = store.workstream_model()
    chat_model = (
        {}
        if picked or default.get("model")
        else work_models.bot_chat(home, work_broker.profile_of(home), coordinator)
    )

    def created(session_id: str) -> None:
        # Kept before the prompt goes in, so the turn's end finds its row.
        store.update(work.ref, session_id=session_id)

    try:
        prompt = runtime._brief(
            home,
            runtime._bot_name(home),
            work,
            instructions,
            coordinator,
            same_repo,
            tree,
            room=room,
            ask_words=ask_words,
        )
        item = store.outbox_add(work.ref, "start", work.idempotency_key, prompt)
        store.update(work.ref, host=runtime._host_stamp())
        started = broker.start(
            title=work.title,
            prompt=prompt,
            idempotency_key=work.idempotency_key,
            cwd=cwd,
            created=created,
            yolo=_yolo(home, store, work.ref),
            model=picked or {**chat_model, **default},
        )
    except Exception as error:
        if item is not None:
            store.outbox_done(item, "refused")
        reason = (
            str(error)[:300] if isinstance(error, work_broker.BrokerError) else type(error).__name__
        )
        store.update(work.ref, status="failed", error=reason)
        if tree and _tidy_worktree(store, work.ref).get("pruned"):
            # Removed while it's empty, and never made again: no send reaches a failed start.
            store.set_meta(_WORKTREE + work.ref, "")
        if not isinstance(error, work_broker.BrokerError):
            runtime.logger.warning("conduit_push: starting a workstream failed", exc_info=True)
        note = f"Hermes couldn't start it: {reason}"
        if picked:
            note += (
                f" It was to run on {work_models.label(picked)}, the model you named for it; start it "
                "without model to run it on the Workstream Model."
            )
        elif default.get("model"):
            # The user's pick may be the cause: say where it's changed.
            note += (
                f" New workstreams are set to run on {default['model']}, which the user picked in Edit "
                "Bot > Work; if Hermes can't run that model, they can change it there."
            )
        elif chat_model:
            note += (
                f" It was to run on {chat_model['model']}, the model the Bot Chat is on (Workstream Model: "
                "Same as bot chat); the user can pick another in Edit Bot > Work."
            )
        elif default.get("reasoning_effort"):
            note += (
                f" New workstreams are set to {default['reasoning_effort']} reasoning, which the user picked in "
                "Edit Bot > Work; if this model can't take that level, they can change it there."
            )
        return {"ok": False, "ref": work.ref, "error": "hermes", "note": note}
    # The session runs from here on, so a write that fails now never marks it
    # failed: its row already has the id (`created` stored it inside the
    # start, which ends the session when that fails), and its turn's end
    # settles it.
    try:
        store.update(work.ref, session_id=started.session_id)
        # Only while it's starting: a short turn may have ended (and been
        # settled) before the start returned.
        store.update(work.ref, status="running", only_if=("starting",))
        store.outbox_done(item, "accepted")
    except Exception:
        runtime.logger.warning("conduit_push: recording a started workstream failed", exc_info=True)
    # As it is now: a stop (or a short turn's end) may have come during the start.
    try:
        now = store.get(work.ref)
    except Exception:
        now = None
    status = now.status if now is not None and now.status != "starting" else "running"
    link = _link(work.ref, started.session_id, work_broker.profile_of(home))
    if status == "stopped":
        # The user stopped it while Hermes was still starting it: its brief's
        # turn may begin only now, so it's stopped again, and stays stopped.
        try:
            if not broker.stop(started.session_id):
                store.set_meta(
                    runtime._STOPPED_START + work.ref, str(time.time())
                )  # its turn, when it begins
        except Exception:
            runtime.logger.warning("conduit_push: stopping a stopped start failed", exc_info=True)
        store.update(work.ref, status="stopped")
        return {
            "ok": True,
            "ref": work.ref,
            "title": work.title,
            "status": "stopped",
            "link": link,
            "note": f"{work.ref} was stopped while it was being started, so it hasn't begun its work. "
            "work_send continues it. " + LINK_RULE,
        }
    comes_back = (
        "reaches you privately in this room, for you to share what your owner's rules allow"
        if room is not None and room.linked
        else "is posted in this room for you to pass on"
        if room is not None
        else "comes back to you as a work update"
    )
    started_note = {
        "ok": True,
        "ref": work.ref,
        "title": work.title,
        "status": status,
        "link": link,
        "note": f"Started {work.ref}: {work.title}. It works in the background; its result "
        f"{comes_back}. Don't wait for it. " + LINK_RULE,
    }
    if tree:
        started_note["worktree"] = {"path": tree["path"], "branch": tree.get("branch")}
        started_note["note"] += (
            f" It works in its own worktree, on the branch {tree.get('branch')}."
        )
    if picked:
        started_note["model"] = work_models.label(picked)
        started_note["note"] += (
            f" It runs on {work_models.label(picked)}, as you named; its card shows that, "
            "and the bot's Workstream Model stays as the user set it."
        )
    if same_repo:
        named = ", ".join(other.ref for other in same_repo[:3])
        started_note["same_repo"] = [other.ref for other in same_repo[:3]]
        started_note["note"] += (
            f" {named} {'is' if len(same_repo) == 1 else 'are'} working in the same "
            "repository; it was told to leave their changes alone."
            + (
                ""
                if tree
                else " For coding work that edits files, start with worktree=true next "
                "time so each has a branch of its own."
            )
        )
    # The user sees the start as a card with its live status (Eric 2026-11-03):
    # a short line still says someone took it, without repeating the card.
    started_note["note"] += (
        " The user sees it as a card with its title and live status, so reply in one short "
        "sentence that adds to it (what you'll tell them, or a question you need answered); "
        "don't repeat its title or say that you started it."
    )
    return started_note


def _brief(
    runtime: ModuleType,
    home: Path,
    bot: str,
    work: work_store.Work,
    instructions: str,
    coordinator: str,
    same_repo: list | None = None,
    tree: dict | None = None,
    room: room_work.Room | None = None,
    ask_words: str = "",
) -> str:
    """A new workstream's first prompt: the task, the coordinator's notes,
    other work in the same repository and its own worktree, the user's own
    last words quoted as theirs, and what counts as their go-ahead under
    the bot's approval mode."""
    notes = _read_notes(home)
    others = ""
    if same_repo:
        named = ", ".join(f"{other.ref} ({other.title})" for other in same_repo[:3])
        others = runtime.SAME_REPO_BRIEF.format(
            others=named, verb="works" if len(same_repo) == 1 else "work", repo=work.repo
        )
        if tree:
            others += " You have a worktree of your own, so only the shared repository's state is theirs too."
    prompt = runtime.WORKER_PROMPT.format(
        bot=bot,
        ref=work.ref,
        title=work.title,
        instructions=instructions,
        notes=runtime.NOTES_BRIEF.format(bot=bot, notes=notes) if notes else "",
        same_repo=others,
        worktree=work_trees.brief(tree) if tree else "",
        # A room's prompt holds every member's words: none of them is quoted as the user's.
        words=(runtime.LINKED_BRIEF if room.linked else runtime.ROOM_BRIEF).format(bot=bot)
        if room is not None
        else _quoted_words(runtime, home, bot, coordinator) or ask_words,
        screen=runtime.SCREEN_BRIEF.format(bot=bot) if runtime.screen_possible() else "",
        # A room's work reports to the room, which no Bot Chat keeps in step.
        coord=work_coord.WORKER_BRIEF.format(bot=bot)
        if room is None and work_coord.mode(work_store.Store(home)) != "off"
        else "",
    )
    return prompt + runtime.APPROVAL_RULES[workstream_rule(home)].format(bot=bot)


def _quoted_words(runtime: ModuleType, home: Path, bot: str, coordinator: str) -> str:
    """The user's message the Bot Chat is answering, quoted as theirs for a
    workstream (WORDS_BRIEF), or '' when the user didn't start this turn."""
    words = _users_words(home, coordinator)
    if not words:
        return ""
    cut = (
        f", shortened to {runtime.USER_WORDS_CHARS} characters"
        if len(words) > runtime.USER_WORDS_CHARS
        else ""
    )
    return runtime.WORDS_BRIEF.format(
        bot=bot,
        cut=cut,
        words=words[: runtime.USER_WORDS_CHARS - 1].rstrip() + "…" if cut else words,
    )


def _ask_words(
    runtime: ModuleType, home: Path, store: work_store.Store, args: dict, bot: str, coordinator: str
) -> tuple[str, dict | None]:
    """The user's words an ask from another bot carried, quoted as theirs
    for the workstream doing its work (notifier issue 857): the ask named in
    ``ask``, else the one ask the Bot Chat's turn under way was woken with.
    Read from the ask's row, which the plugin wrote, never from the turn's
    words. ('', refusal) when ``ask`` names no open ask from another bot."""
    ref = args.get("ask")
    if ref:
        ask = store.get(ref)
        # An answered or failed ask keeps closed_at unset: its status says
        # it's no longer open (notifier issue 860).
        if (
            ask is None
            or ask.kind != "ask_in"
            or ask.closed_at
            or ask.status not in work_store.ACTIVE
        ):
            return "", {
                "ok": False,
                "error": "ask",
                "note": "ask names an open ask another bot sent you (A2), the one this work is for. Leave "
                "it out for work of your own. Nothing was done.",
            }
        asks = [ask]
    else:
        asks = _turn_asks(home, store, coordinator)
        if len(asks) != 1:
            return "", None  # none, or several: which one isn't known
    ask = asks[0]
    words = str((ask.requested_by or {}).get("user_words") or "")
    if not words:
        return "", None
    cut = (
        f", shortened to {runtime.USER_WORDS_CHARS} characters"
        if (ask.requested_by or {}).get("user_words_cut")
        else ""
    )
    return runtime.ASK_WORK_WORDS.format(
        asker=runtime._ask_bot(ask), bot=bot, ref=ask.ref, cut=cut, words=words
    ), None


def _turn_asks(home: Path, store: work_store.Store, coordinator: str) -> list:
    """The open asks from other bots that the Bot Chat's turn under way was
    woken with: an ask's line in a work update the plugin itself sent with
    asks in it (work_coord's record). Every one, words or not, so a turn
    that carried two asks quotes neither unless ``ask`` names one."""
    try:
        asks = [
            ask
            for ask in store.list(active_only=True, limit=500)
            if ask.kind == "ask_in" and not ask.closed_at
        ]
    except Exception:
        return []
    if not asks:
        return []
    prompts = [
        content
        for content, _ in (work_coord._turn_prompts(home, coordinator) or [])
        if work_coord._carries_ask(store, content)
    ]
    return [ask for ask in asks if any(f"- {ask.ref}: " in content for content in prompts)]


def _users_message_at(home: Path, coordinator: str) -> float:
    """When the user's message that started the Bot Chat's current turn was
    written (Hermes' ``timestamp``), or 0 when it can't be told."""
    import sqlite3

    path = Path(home) / "state.db"
    if not coordinator or not path.exists():
        return 0.0
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return 0.0
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        if "timestamp" not in columns:
            return 0.0
        active = " AND active = 1" if "active" in columns else ""
        row = db.execute(
            f"SELECT timestamp FROM messages WHERE session_id = ? AND role = 'user'{active} "
            "ORDER BY id DESC LIMIT 1",
            (coordinator,),
        ).fetchone()
    except sqlite3.Error:
        return 0.0
    finally:
        db.close()
    return float(row[0]) if row and isinstance(row[0], (int, float)) else 0.0


def _users_words(home: Path, coordinator: str) -> str:
    """The user's message that started the Bot Chat's current turn, or ''.

    Hermes stores the turn's prompt before any tool runs, so the newest user
    row is this turn's. When that's a hidden one (a work update), the user
    didn't start this turn and nothing is quoted: an older message would
    pass for a go-ahead the user never gave for this work."""
    import sqlite3

    path = Path(home) / "state.db"
    if not coordinator or not path.exists():
        return ""
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return ""
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        active = " AND active = 1" if "active" in columns else ""
        kind = "display_kind" if "display_kind" in columns else "NULL"
        row = db.execute(
            f"SELECT content, {kind} FROM messages WHERE session_id = ? AND role = 'user'{active} "
            "ORDER BY id DESC LIMIT 1",
            (coordinator,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        db.close()
    if not row or row[1] is not None or not isinstance(row[0], str):
        return ""  # a hidden turn, or another kind of row: not the user's words
    if row[0].startswith("Work update from ") or work_coord.hermes_own(row[0]):
        return ""  # a work update stored without its hidden mark, or a row Hermes wrote
    return row[0].strip()
