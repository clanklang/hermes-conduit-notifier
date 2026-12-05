"""Forward reviews to their workstreams."""

from __future__ import annotations

from types import ModuleType
from typing import Any

from . import work_store


def owns_review(runtime: ModuleType, ref: Any) -> bool:
    """Whether ref names one of this bot's workstreams (not an ask)."""
    home = runtime._home()
    if home is None or not isinstance(ref, str) or not work_store.exists(home):
        return False
    try:
        work = work_store.Store(home).get(ref)
    except Exception:
        runtime.logger.debug("conduit_push: couldn't read the work registry", exc_info=True)
        return False
    return work is not None and work.kind == "workstream"


def in_workstream(runtime: ModuleType, session_id: Any) -> bool:
    """Whether the session is one of this bot's workstreams."""
    return runtime._workstream(session_id)[1] is not None


def forward_review(runtime: ModuleType, session_id: Any, ref: str, text: str) -> dict:
    """The user's marks on a review, sent from the Bot Chat to the workstream
    that made it, as work_send sends them; its answer."""
    return runtime._handle("work_send", {"ref": ref, "text": text, "how": "after"}, session_id)


def _from_a_peer(session_id: str) -> bool:
    """Whether the chat is a peer's conversation forwarded over A2A: its
    author is another person, so its questions aren't the owner's to answer
    (as clarify_loop's card, which isn't offered there either)."""
    try:
        from ... import clarify_loop  # ty: ignore[import-not-found]

        return clarify_loop._session_source(session_id) == clarify_loop.A2A_SOURCE
    except Exception:
        return False
