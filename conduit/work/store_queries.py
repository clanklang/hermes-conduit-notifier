"""Query work rows and counts for one registry."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .store_records import _AT_WORK, _FROM_CALL, _RUNNING, ACTIVE, Work, _work, normalize_ref

if TYPE_CHECKING:
    from .work_store import Store


def get(self: Store, ref: Any) -> Work | None:
    """The row a ref names in this bot's registry, else None. Anything
    that isn't a ref (a session id, another bot's name) names nothing."""
    ref = normalize_ref(ref)
    if not ref or not self.path.is_file():
        return None
    with self._db(write=False) as con:
        row = con.execute("SELECT * FROM work WHERE ref = ?", (ref,)).fetchone()
    return _work(row) if row else None


def by_session(self: Store, session_id: Any) -> Work | None:
    """The workstream a session is, else None."""
    if not isinstance(session_id, str) or not session_id or not self.path.is_file():
        return None
    with self._db(write=False) as con:
        row = con.execute(
            "SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
            "ORDER BY created_at LIMIT 1",
            (session_id,),
        ).fetchone()
    return _work(row) if row else None


def session_lookup(self: Store, session_id: Any) -> tuple[Work | None, int]:
    """``by_session`` and ``running_count(calls=True)`` in one read: the
    hooks ask both for every tool call (notifier issue 960)."""
    if not isinstance(session_id, str) or not session_id or not self.path.is_file():
        return None, 0
    with self._db(write=False) as con:
        row = con.execute(
            "SELECT * FROM work WHERE session_id = ? AND kind = 'workstream' "
            "ORDER BY created_at LIMIT 1",
            (session_id,),
        ).fetchone()
        count = con.execute(f"SELECT COUNT(*) AS n FROM work WHERE {_AT_WORK}").fetchone()
    return (_work(row) if row else None), int(count["n"])


def titles(self: Store, refs: Any) -> dict[str, str]:
    """``{ref: title}`` for these refs, open or closed, reading only those
    two columns of only those rows (the Work panel's poll names the work
    its coordination items cite, notifier issue 822)."""
    wanted = sorted({str(ref) for ref in refs if ref})
    if not wanted or not self.path.is_file():
        return {}
    out: dict[str, str] = {}
    with self._db(write=False) as con:
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            for row in con.execute(
                f"SELECT ref, title FROM work WHERE ref IN ({', '.join('?' * len(chunk))})",
                chunk,
            ):
                out[row["ref"]] = row["title"] or ""
    return out


def list_work(
    self: Store,
    *,
    active_only: bool = False,
    include_closed: bool = False,
    limit: int = 50,
    active_or_changed: bool = False,
    changed_since: float | None = None,
    by_change: bool = False,
    calls: bool | None = None,
) -> list[Work]:
    """Newest first (``by_change``: last changed first). A ``limit`` of
    -1 takes every row. ``active_or_changed``: open rows that are active
    or changed since the coordinator last saw them, chosen before the
    limit. ``changed_since``: only rows changed at or after that time,
    also chosen before the limit."""
    if not self.path.is_file():
        return []
    query = "SELECT * FROM work"
    where = []
    if active_only:
        where.append(f"status IN ({', '.join('?' * len(ACTIVE))}) AND closed_at = 0")
    elif active_or_changed:
        where.append(
            f"closed_at = 0 AND (status IN ({', '.join('?' * len(ACTIVE))}) OR updated_at > seen_at)"
        )
    elif not include_closed:
        where.append("closed_at = 0")
    if changed_since is not None:
        where.append("updated_at >= ?")
    if calls is not None:
        # Only a call's jobs (True), or only the rest (False).
        where.append(_FROM_CALL if calls else f"NOT ({_FROM_CALL})")
    if where:
        query += " WHERE " + " AND ".join(where)
    order = "updated_at DESC, created_at DESC" if by_change else "created_at DESC"
    if active_or_changed:
        # Active work first, so newer changes never push it out.
        order = f"(status IN ({', '.join('?' * len(ACTIVE))})) DESC, " + order
    query += f" ORDER BY {order} LIMIT ?"
    since = () if changed_since is None else (changed_since,)
    params: tuple = (
        (*ACTIVE, *since, *ACTIVE, limit)
        if active_or_changed
        else (*ACTIVE, *since, limit)
        if active_only
        else (*since, limit)
    )
    with self._db(write=False) as con:
        rows = con.execute(query, params).fetchall()
    return [_work(row) for row in rows]


def resolved(self: Store, *, before: float | None = None, limit: int = 50) -> list[Work]:
    """Closed rows, last closed first; ``before``: only those closed
    before that time (the next page)."""
    if not self.path.is_file():
        return []
    query = "SELECT * FROM work WHERE closed_at > 0"
    params: tuple = ()
    if before is not None:
        query += " AND closed_at < ?"
        params = (before,)
    query += " ORDER BY closed_at DESC, created_at DESC LIMIT ?"
    with self._db(write=False) as con:
        rows = con.execute(query, (*params, limit)).fetchall()
    return [_work(row) for row in rows]


def session_ids(self: Store) -> list[str]:
    """Every workstream's chat, open or resolved, but a call's job's."""
    if not self.path.is_file():
        return []
    with self._db(write=False) as con:
        # A call's job stays in the chat lists, under Voice Jobs.
        rows = con.execute(
            "SELECT session_id FROM work WHERE kind = 'workstream' AND session_id != '' "
            f"AND NOT ({_FROM_CALL})"
        ).fetchall()
    return [row[0] for row in rows]


def count(self: Store, *, closed: bool) -> int:
    """How many rows are closed (``closed``) or open."""
    if not self.path.is_file():
        return 0
    with self._db(write=False) as con:
        return con.execute(
            "SELECT COUNT(*) FROM work WHERE closed_at " + ("> 0" if closed else "= 0")
        ).fetchone()[0]


def by_ask(self: Store, ask_id: Any, kind: str) -> Work | None:
    """The row of this kind an ask between bots shares its id with."""
    if not isinstance(ask_id, str) or not ask_id or not self.path.is_file():
        return None
    with self._db(write=False) as con:
        row = con.execute(
            "SELECT * FROM work WHERE ask_id = ? AND kind = ?", (ask_id, kind)
        ).fetchone()
    return _work(row) if row else None


def asks_since(self: Store, kind: str, since: float) -> list[Work]:
    """Asks of this kind made at or after ``since``, newest first."""
    if not self.path.is_file():
        return []
    with self._db(write=False) as con:
        rows = con.execute(
            "SELECT * FROM work WHERE kind = ? AND created_at >= ? ORDER BY created_at DESC",
            (kind, since),
        ).fetchall()
    return [_work(row) for row in rows]


def running_count(self: Store, *, calls: bool = False) -> int:
    """Workstreams holding a slot; ``calls``: a call's jobs at work too."""
    if not self.path.is_file():
        return 0
    with self._db(write=False) as con:
        row = con.execute(
            f"SELECT COUNT(*) AS n FROM work WHERE {_AT_WORK if calls else _RUNNING}"
        ).fetchone()
    return int(row["n"])
