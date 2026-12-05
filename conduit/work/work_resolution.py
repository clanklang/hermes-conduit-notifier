"""Worktree lifecycle and Desktop visibility for resolved workstreams."""

import json
import logging

from ... import hermes_store  # ty: ignore[import-not-found]
from . import work_store, work_trees
from .related_work import _WORKTREE, _from_call

logger = logging.getLogger("hermes.plugins.conduit_push")


def _worktree_of(store: work_store.Store, ref: str) -> dict | None:
    try:
        raw = store.get_meta(_WORKTREE + ref)
        tree = json.loads(raw) if raw else None
    except Exception:
        return None
    return tree if isinstance(tree, dict) and tree.get("path") else None


def _worktree_back(store: work_store.Store, ref: str) -> None:
    """Before words go into a workstream: its worktree, if resolving it
    removed it (or Hermes swept it), made again where its session works."""
    tree = _worktree_of(store, ref)
    if tree and not work_trees.restore(tree):
        logger.warning("conduit_push: a workstream's worktree is gone and couldn't be made again")


def _show_in_desktop(store: work_store.Store, *works: work_store.Work) -> int | None:
    """On resolve: the workstream's session stops being hidden. Hermes
    Desktop opens a work link's ``@session:`` chip by id alone, and finds
    which backend holds a session from its list or from the live session, so
    a finished hidden one couldn't be opened (Eric 2026-11-04: "Session owner
    could not be resolved"). Conduit's lists, its Artifacts list and Pulse's
    reads leave it out as a workstream (by ``Store.session_ids``). Never
    raises: how many sessions weren't unhidden, each tried on its own, or
    None when none could be tried (an older Hermes, or no state.db)."""
    # A call's job's chat was never hidden: it stays in the chat lists.
    ids = [
        work.session_id
        for work in works
        if work.kind == "workstream" and work.session_id and not _from_call(work)
    ]
    if not ids:
        return 0
    unhidden = 0
    try:
        db = hermes_store.open_store(store.home)
        try:
            setter = getattr(db, "set_session_hidden", None)
            if not callable(setter):
                return None
            for session_id in ids:
                try:
                    setter(session_id, False)
                    unhidden += 1
                except Exception:
                    logger.debug(
                        "conduit_push: couldn't unhide session %s", session_id, exc_info=True
                    )
        finally:
            db.close()
    except Exception:
        logger.debug("conduit_push: couldn't unhide resolved workstreams' sessions", exc_info=True)
        return None
    return len(ids) - unhidden


# Meta key: work resolved before 0.130.1 has been shown in Desktop once ("1"),
# or how many passes left some out.
_SHOWN_RESOLVED = "desktop:resolved_shown"
# Passes a session Hermes keeps refusing gets before it's left hidden, so
# every start doesn't write the whole resolved history again.
_SHOW_RESOLVED_TRIES = 3


def _show_resolved_once(store: work_store.Store) -> None:
    """Work resolved before resolving unhid it, shown in Desktop once."""
    mark = store.get_meta(_SHOWN_RESOLVED) or ""
    if mark == "1":
        return
    failed = _show_in_desktop(
        store, *[work for work in store.list(include_closed=True, limit=-1) if work.closed_at]
    )
    if failed is None:
        return  # couldn't try (an older Hermes): the next sweep does
    tries = (int(mark[4:]) if mark.startswith("try:") and mark[4:].isdigit() else 0) + 1
    store.set_meta(
        _SHOWN_RESOLVED, "1" if not failed or tries >= _SHOW_RESOLVED_TRIES else f"try:{tries}"
    )


def _tidy_worktree(store: work_store.Store, ref: str) -> dict:
    """On resolve: the workstream's worktree removed if it holds nothing,
    else kept (what's left is in the answer). Never raises."""
    tree = _worktree_of(store, ref)
    return work_trees.tidy(tree) if tree else {}
