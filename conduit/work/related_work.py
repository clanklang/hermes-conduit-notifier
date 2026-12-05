"""Compare new tasks with the workstreams that may already cover them."""

from __future__ import annotations

import re
import time
from typing import Any

from . import work_store, work_trees
from .work_text import _cut

LOOKALIKE = 0.5
LOOKALIKE_RECENT_S = 600.0
# Related work (Eric 2026-11-10: "identify work that can potentially belong
# in a related workstream"): a new task is also held against what each open
# workstream covers, its instructions, its folder and the files it named or
# reported changing, and against work that settled this long ago, which a
# send picks up again. A title alone matches only the work of the last
# LOOKALIKE_RECENT_S, as before.
RELATED_RECENT_S = 6 * 3600.0
RELATED_WORDS = 4  # shared words of the two tasks, when nothing else ties them
RELATED_WORDS_HERE = 3  # in the same folder or repository
RELATED_SHARE = 0.5  # of the shorter task's words
COVERS_GOAL_CHARS = 110
COVERS_FILES = 4

_WORKTREE = "worktree:"


def _from_call(work: work_store.Work) -> str:
    """ "phone" or "watch" for a job a voice call started (M5), else ""."""
    by = (work.requested_by or {}).get("by") if isinstance(work.requested_by, dict) else None
    return by if work.kind == "workstream" and by in work_store.CALL_VIA else ""


_COMMON = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "about",
        "this",
        "that",
        "what",
        "why",
        "how",
        "check",
        "find",
        "look",
        "work",
        "task",
        "make",
        "please",
        "can",
        "you",
        "our",
        "your",
    ]
)
# Words too generic to make two titles the same task (still searchable).
_GENERIC = frozenset(
    [
        "count",
        "list",
        "show",
        "get",
        "latest",
        "current",
        "version",
        "versions",
        "file",
        "files",
        "etc",
        "usr",
        "var",
        "tmp",
        "home",
        "root",
        "run",
        "running",
        "status",
        "info",
        "number",
        "total",
        "size",
        "new",
        "old",
    ]
)


_FILE = re.compile(r"(?<![\w.-])(?:[\w.~-]+/)*[\w-]+\.[A-Za-z][A-Za-z0-9]{0,5}(?![\w-])")
# Endings that are a sentence's or a site's, not a file's.
_NOT_FILES = frozenset(["com", "org", "net", "io", "dev", "app", "ai", "e.g", "i.e", "etc"])
# Files most tasks in a project mention: sharing one doesn't make two tasks one.
_EVERYWHERE = frozenset(
    ["readme.md", "changelog.md", "todo.md", "agents.md", "claude.md", "package.json"]
)


def _files(text: Any) -> set[str]:
    """The file names a text mentions (export.py, docs/api-status.md as
    api-status.md), lowercased."""
    names = set()
    for found in _FILE.findall(str(text or "").replace("\\", "/")):
        name = found.rsplit("/", 1)[-1].lower()
        # "a.m" and "u.s" are prose; a path says a one-letter name is a file.
        prose = "/" not in found and all(len(part) == 1 for part in name.split("."))
        if (
            name not in _NOT_FILES
            and name.rsplit(".", 1)[-1] not in _NOT_FILES
            and not name.replace(".", "").isdigit()
            and not prose
        ):
            names.add(name)
    return names


def _task_words(*texts: Any) -> set[str]:
    """A task's words with its file names left out: "py" and "md" would
    otherwise tie tasks on different files."""

    def folders(
        found: Any,
    ) -> str:  # auth/callback.py keeps "auth", a long path only its last folder
        return found.group(0).rpartition("/")[0].rpartition("/")[2] + " "

    return (
        set().union(
            *(_words(_FILE.sub(folders, str(text or "").replace("\\", "/"))) for text in texts)
        )
        - _GENERIC
    )


def _flat(path: Any) -> str:
    """A folder's path as it compares: a Windows host's the same way."""
    return str(path or "").replace("\\", "/").rstrip("/")


def _apart(store: work_store.Store, cwd: str, here: str, work: work_store.Work) -> bool:
    """Whether a new task in cwd (repository here) is known to be somewhere
    else than a workstream: another repository, or folders of one
    repository that don't hold each other. A workstream in a worktree says
    its repository, not its folder."""
    here, folder = _flat(here), _flat(_folder(work))
    if not here or not folder:
        return False
    if here != folder:
        return True
    mine, theirs = _flat(cwd), _flat(work.cwd)
    if not (mine + "/").startswith(here + "/") or not (theirs + "/").startswith(here + "/"):
        return False
    try:
        if store.get_meta(_WORKTREE + work.ref):
            return False
    except Exception:
        return False
    return not ((mine + "/").startswith(theirs + "/") or (theirs + "/").startswith(mine + "/"))


def _work_files(store: work_store.Store, work: work_store.Work) -> list[str]:
    """The files a workstream reported changing, newest first, then the
    ones its instructions name."""
    names: list[str] = []
    try:
        changed = store.events(work.ref, kinds=("changed",), limit=8)
    except Exception:
        changed = []
    for text in [event.get("text") for event in reversed(changed)] + [work.goal]:
        for name in sorted(_files(text)):
            if name not in names:
                names.append(name)
    return names


def _folder(work: work_store.Work) -> str:
    return (work.repo or work.cwd or "").rstrip("/")


def _covers(store: work_store.Store, work: work_store.Work) -> str:
    """What a workstream covers, for its line in the Bot Chat's note: its
    task in a few words, where it works and the files it has touched, so a
    follow-up or a related task is sent to it rather than started again."""
    parts = []
    goal = " ".join(work.goal.split())
    if goal and goal.casefold() != work.title.casefold():
        parts.append(f"its task: {_cut(goal, COVERS_GOAL_CHARS)}")
    folder = _folder(work)
    if folder:
        parts.append("in " + "/".join(folder.split("/")[-2:]))
    files = _work_files(store, work)[:COVERS_FILES]
    if files:
        parts.append("files: " + ", ".join(files))
    return "; ".join(parts)


def _related(
    store: work_store.Store, title: str, instructions: str, cwd: str
) -> list[tuple[work_store.Work, str]]:
    """The bot's open workstreams a new task looks like or belongs with,
    each with why, the surest first: the same title words (work that is
    running, or of the last LOOKALIKE_RECENT_S), a file both name (unless they are known to be in
    different folders), or tasks that share most of their words (fewer when
    both are in one folder)."""
    now = time.time()
    mine = _words(title) - _GENERIC
    task = _task_words(title, instructions)
    files = _files(title) | _files(instructions)
    here = (work_trees.repo_root(cwd) or cwd).rstrip("/") if cwd else ""
    open_work = {work.ref: work for work in store.list(active_only=True, limit=500)}
    open_work.update(
        {work.ref: work for work in store.list(changed_since=now - RELATED_RECENT_S, limit=500)}
    )
    found: list[tuple[int, float, work_store.Work, str]] = []
    for work in open_work.values():
        if work.kind != "workstream" or _from_call(work) or work.closed_at:
            continue
        fresh = work.active or work.updated_at >= now - LOOKALIKE_RECENT_S
        if fresh and _similar(mine, _words(work.title) - _GENERIC):
            found.append((0, -work.updated_at, work, "its title is nearly the same"))
            continue
        # config.py in another repository, or another part of this one, is another file.
        apart = _apart(store, cwd, here, work)
        both = [] if apart else sorted((files - _EVERYWHERE) & set(_work_files(store, work)))
        if both:
            found.append((1, -work.updated_at, work, "it works on " + ", ".join(both[:3])))
            continue
        theirs = _task_words(work.title, work.goal)
        shared = task & theirs
        numbers = {word for word in task if any(ch.isdigit() for ch in word)}
        if (
            numbers
            and not numbers & theirs
            and {word for word in theirs if any(ch.isdigit() for ch in word)}
        ):
            continue  # different ports, issues or versions: different tasks
        same_place = bool(here and _flat(here) == _flat(_folder(work)) and not apart)
        need = RELATED_WORDS_HERE if same_place else RELATED_WORDS
        if (
            len(shared) >= need
            and len(shared) / max(1, min(len(task), len(theirs))) >= RELATED_SHARE
        ):
            words = ", ".join(sorted(shared, key=lambda word: (-len(word), word))[:4])
            found.append(
                (
                    2,
                    -work.updated_at,
                    work,
                    f"its task shares {words}" + (", in the same folder" if same_place else ""),
                )
            )
    found.sort(key=lambda item: item[:2])
    return [(work, why) for _, _, work, why in found]


_SHORT_WORDS = frozenset(
    [
        "on",
        "in",
        "to",
        "of",
        "is",
        "it",
        "up",
        "at",
        "be",
        "do",
        "as",
        "or",
        "if",
        "by",
        "an",
        "my",
        "we",
        "so",
        "no",
        "me",
        "us",
        "am",
        "go",
    ]
)


def _words(value: Any) -> set[str]:
    # A version stays one word ("3.12"), so 3.11 and 3.12 differ.
    return {
        word
        for word in re.findall(r"[a-z0-9]+(?:\.[0-9]+)*", str(value or "").lower())
        if (len(word) > 2 or word[0].isdigit() or (len(word) == 2 and word not in _SHORT_WORDS))
        and word not in _COMMON
    }


def _similar(a: set[str], b: set[str]) -> bool:
    """Titles that share most of their words, and at least two of them (or
    the same one-word title): one word in common ("version", "port") isn't
    the same task, and neither are titles naming different numbers."""
    if not a or not b:
        return False
    numbers_a = {word for word in a if any(ch.isdigit() for ch in word)}
    numbers_b = {word for word in b if any(ch.isdigit() for ch in word)}
    if numbers_a and numbers_b and not numbers_a & numbers_b:
        return False  # different ports, issues or versions: different tasks
    shared = len(a & b)
    if len(a) == len(b) == 1:
        return shared == 1  # the same one-word title
    return shared >= 2 and shared / min(len(a), len(b)) >= LOOKALIKE
