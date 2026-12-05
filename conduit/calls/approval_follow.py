"""Follow a gateway approval to its call answer."""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from typing import Any

from ...calls_store import _settled_signature  # ty: ignore[import-not-found]
from . import calls

logger = logging.getLogger("hermes.plugins.conduit_push")

# How often an approval waiting on the user looks for an answer from a call,
# and for how long at most (Hermes' own approval timeout ends it sooner).
APPROVAL_ANSWER_POLL_S = 1.0


APPROVAL_ANSWER_MAX_S = 2 * 3600.0


# Polls a call's answer may find no matching pending approval before it's dropped.
APPROVAL_MATCH_TRIES = 5


# A poll that found nothing is trusted while the calls file is unchanged
# (notifier #962), but read again at least this often: a wait ages out with
# no write.
APPROVAL_QUIET_RECHECK_S = 60.0


# The chats whose approval a follower watches for a call's answer.
_followed: set[tuple[Any, str]] = set()


_followed_lock = threading.Lock()


def follow_approval(session_key: str, command: str) -> None:
    """An approval waits on the user in ``session_key`` and a call may
    answer it (``note_waiting`` kept it): until it's answered or gone,
    passes a call's answer to Hermes as its own /approve or /deny would.
    Only the request the call read out: the one whose command it is."""
    if not session_key:
        return
    try:
        home = calls.get_hermes_home()
    except Exception:
        logger.warning("Conduit could not follow an approval for a call", exc_info=True)
        return

    if calls._stopped.is_set():
        return
    with _followed_lock:
        # A replayed hook finds its follower running: one per chat; it reads
        # the newest wait's command from the store.
        if (home, session_key) in _followed:
            return
        _followed.add((home, session_key))

    def follow() -> None:
        try:
            while True:
                follow_answer()
                with _followed_lock:
                    # A new approval in the chat while this one was answered:
                    # its hook found this follower running, so keep watching.
                    try:
                        again = not calls._stopped.is_set() and calls._store(home).has_waiting(
                            session_key, "approval"
                        )
                    except Exception:
                        again = False
                    if not again:
                        _followed.discard((home, session_key))
                        return
        except BaseException:
            with _followed_lock:
                _followed.discard((home, session_key))
            raise

    def follow_answer() -> None:
        store = calls._store(home)
        deadline = time.monotonic() + APPROVAL_ANSWER_MAX_S
        # Its own wait, not _sleep: the plugin's unload ends it at once.
        misses = 0
        claimed = ""
        # The file as it was when a poll last found the approval waiting and
        # unanswered, and when that read is due again regardless. An answer, a
        # withdrawal or a settlement is a write, which changes the file, so
        # until it changes neither read can say anything new (as answers_ready
        # does for parked questions, #563).
        quiet: tuple[Any, float] | None = None
        while time.monotonic() < deadline and not calls._stopped.wait(APPROVAL_ANSWER_POLL_S):
            signature = _settled_signature(store.path)
            if (
                quiet is not None
                and signature is not None
                and quiet[0] == signature
                and time.monotonic() < quiet[1]
            ):
                continue
            quiet = None
            try:
                if not store.has_waiting(session_key, "approval"):
                    if claimed:
                        # Answered on its card meanwhile: the call says the
                        # user's answer didn't go.
                        store.settle_approval(claimed, False)
                    return
                # Read and claimed, not taken: it stays until a pending
                # request takes it.
                answer = store.take_approval(session_key, keep=True)
            except Exception:
                logger.warning("Conduit could not read a call's approval answer", exc_info=True)
                return
            if answer is None:
                if signature is not None:
                    quiet = (signature, time.monotonic() + APPROVAL_QUIET_RECHECK_S)
                continue
            claimed = answer["answer_id"]
            try:
                resolved = _resolve_approval(session_key, command, answer)
            except Exception:
                logger.warning(
                    "Conduit could not pass a call's approval answer to Hermes", exc_info=True
                )
                resolved = 0
            if not resolved:
                misses += 1
                if misses < APPROVAL_MATCH_TRIES:
                    # Hermes may list the request a moment late: try again.
                    continue
                # Answered on its card meanwhile, or not the request the call
                # read out: the call says it didn't go, and the user answers
                # it there.
                logger.warning(
                    "Conduit found no pending approval for a call's answer (%s)", answer["choice"]
                )
            else:
                logger.info(
                    "Conduit passed a call's approval answer (%s): %s resolved",
                    answer["choice"],
                    resolved,
                )
            try:
                # The call hears which: it says it went only when it did.
                store.settle_approval(answer["answer_id"], bool(resolved))
            except Exception:
                logger.warning("Conduit could not settle a call's approval answer", exc_info=True)
            return
        if claimed:
            # Unloaded (or out of time) mid-answer: the call hears it didn't
            # go, rather than waiting on an answer nothing will settle.
            try:
                store.settle_approval(claimed, False)
            except Exception:
                logger.warning("Conduit could not settle a call's approval answer", exc_info=True)

    # A thread of its own, not _spawn: it waits as long as the approval does.
    try:
        threading.Thread(
            target=contextvars.copy_context().run,
            args=(follow,),
            name="conduit-call-approval",
            daemon=True,
        ).start()
    except RuntimeError:
        # A hook never raises: the user answers on the card instead.
        logger.warning("Conduit could not follow an approval for a call", exc_info=True)
        with _followed_lock:
            _followed.discard((home, session_key))


def _resolve_approval(session_key: str, command: str, answer: dict[str, Any]) -> int:
    """Answers the pending approval whose command is ``command``, by its
    request id: never another one queued in the same session."""
    import hashlib

    from tools.approval import list_gateway_approvals, resolve_gateway_approval  # ty: ignore[import-not-found]

    wanted = answer.get("command_sha") or hashlib.sha256(command.encode("utf-8")).hexdigest()
    pending = list_gateway_approvals(session_key)
    matches = [
        entry
        for entry in pending
        if hashlib.sha256(str(entry.get("command") or "").encode("utf-8")).hexdigest() == wanted
    ]
    if len(matches) != 1:
        # None, or two the same: which one the user heard can't be told.
        return 0
    request_id = str(matches[0].get("request_id") or "")
    if not request_id and len(pending) != 1:
        # A Hermes without request ids answers its oldest: only safe alone.
        return 0
    kwargs: dict[str, Any] = {"request_id": request_id} if request_id else {}
    reason = answer.get("reason") or None
    if not _takes_reason(resolve_gateway_approval):
        # A Hermes before /deny reasons.
        return resolve_gateway_approval(session_key, answer["choice"], **kwargs)
    return resolve_gateway_approval(session_key, answer["choice"], reason=reason, **kwargs)


def _takes_reason(function: Any) -> bool:
    import inspect

    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "reason" or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )
