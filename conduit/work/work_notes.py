"""Coordinator notes passed to newly started workstreams."""

import tempfile
import threading
from pathlib import Path

from . import work_store

NOTES_FILE = "work-notes.md"
NOTES_CHARS = 3000


def _notes_path(home: Path) -> Path:
    return work_store.path_for(home).parent / NOTES_FILE


def _read_notes(home: Path) -> str:
    try:
        return _notes_path(home).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


_notes_lock = threading.Lock()


def _note(home: Path, args: dict) -> dict:
    """The coordinator's notes on its bot's work (C.11): facts and
    preferences every new workstream is told."""
    how = str(args.get("how") or "add").strip().lower()
    if how not in ("add", "replace", "clear"):
        return {
            "ok": False,
            "error": "how",
            "note": "how is add, replace or clear. Nothing was changed.",
        }
    text = str(args.get("text") or "").strip()
    if how == "add":
        text = " ".join(text.split())  # one note, one line
    if not text and how != "clear":
        return {
            "ok": False,
            "error": "missing",
            "note": "Say what to note."
            if how == "add"
            else "Give all the notes, or use how=clear.",
        }
    path = _notes_path(home)
    with _notes_lock:
        try:
            old = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        except (OSError, ValueError):
            # Left as it is: rewriting it would lose what's there.
            return {
                "ok": False,
                "error": "unreadable",
                "note": f"The notes file ({path}) can't be read as UTF-8 text, so it was left alone.",
            }
        new = (
            ""
            if how == "clear"
            else text
            if how == "replace"
            else (f"{old}\n- {text}" if old else f"- {text}")
        )
        if len(new) > NOTES_CHARS:
            return {
                "ok": False,
                "error": "too_long",
                "chars": len(old),
                "note": f"Your notes would pass {NOTES_CHARS} characters. Rewrite them shorter with "
                "how=replace, keeping what still matters.",
            }
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".work-notes-",
            suffix=".tmp",
            delete=False,
        ) as temp:
            name = temp.name
            try:
                temp.write(new + "\n" if new else "")
            except BaseException:
                temp.close()
                Path(name).unlink(missing_ok=True)
                raise
        try:
            Path(name).replace(path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
    return {
        "ok": True,
        "chars": len(new),
        "notes": new,
        "note": "Noted. New workstreams get these notes." if new else "Notes cleared.",
    }
