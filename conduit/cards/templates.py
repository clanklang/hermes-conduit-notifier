"""Per-profile templates and their conduit_show tool definitions."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ...checklist_store import _exclusive, _sync_directory  # ty: ignore[import-not-found]
from . import schema as card_schema
from .template_fields import (
    MAX_FILL_CHARS,
    MAX_REPEAT_ITEMS,
    MAX_SECTIONS,
    _a_kind,
    _sample_fill,
    expand_template,
)

__all__ = [
    "FILE_NAME",
    "MAX_ABOUT_CHARS",
    "MAX_FILL_CHARS",
    "MAX_REPEAT_ITEMS",
    "MAX_SAVES_PER_CALL",
    "MAX_SECTIONS",
    "MAX_TEMPLATES",
    "MAX_TEMPLATE_BYTES",
    "NAME",
    "SAVE_SCHEMA",
    "TEMPLATE_INPUT",
    "TemplateError",
    "TemplateStore",
    "expand_template",
]

FILE_NAME = "conduit-card-templates.json"
MAX_TEMPLATES = 50
MAX_SAVES_PER_CALL = 4
MAX_TEMPLATE_BYTES = 16 * 1024
MAX_ABOUT_CHARS = 160

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

SAVE_SCHEMA: dict[str, Any] = {
    "type": "array",
    "maxItems": MAX_SAVES_PER_CALL,
    "description": (
        "Save composed cards you'll show again as templates, then show one by name with a card of type "
        "template. Save one when the user wants the same kind of card again (a daily agenda, an email "
        "draft, a delivery). Saved templates stay on this host for every chat; the drawing rule lists "
        "them."
    ),
    "items": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "maxLength": 40,
                "description": "Lowercase letters, digits and dashes, like email-draft.",
            },
            "about": {
                "type": "string",
                "maxLength": MAX_ABOUT_CHARS,
                "description": "What it's for, in a line.",
            },
            "card": {
                "type": "object",
                "description": (
                    "A composed card as in cards, with {{slot}} wherever a value goes, like "
                    '{"type":"composed","sections":[{"items":[{"kind":"text",'
                    '"text":"{{subject}}"}]}]}. A section with "repeat": "events" is '
                    "drawn once per item of the list slot events, written {{events.time}}; each item is one "
                    "of the card's 8 sections, so fill only as many as fit. "
                    "Leave card out to delete the template."
                ),
            },
        },
        "required": ["name"],
    },
}

TEMPLATE_INPUT: dict[str, Any] = {
    "type": "object",
    "description": "template only: a saved template and the values for its slots.",
    "properties": {
        "name": {"type": "string", "maxLength": 40, "description": "The template's name."},
        "fill": {
            "type": "object",
            "description": (
                "Each slot's value: text, a number, or for a repeat section's slot a list of "
                'objects, like {"subject": "Friday", "events": [{"time": "9:00"}]}.'
            ),
        },
    },
    "required": ["name"],
}

_lock = threading.Lock()


class TemplateError(ValueError):
    pass


def _name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = card_schema.clean_text(value).lower()
    return name if NAME.match(name) else None


class TemplateStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time):
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def _load(self) -> list[dict[str, Any]]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []
        templates = state.get("templates") if isinstance(state, dict) else None
        if not isinstance(templates, list):
            return []
        return [
            entry
            for entry in templates
            if isinstance(entry, dict)
            and _name(entry.get("name"))
            and isinstance(entry.get("about"), str)
            and isinstance(entry.get("card"), dict)
        ]

    def all(self) -> list[dict[str, Any]]:
        return self._load()

    def names(self) -> list[str]:
        return [entry["name"] for entry in self._load()]

    def get(self, name: Any) -> dict[str, Any] | None:
        wanted = _name(name)
        return (
            next((entry for entry in self._load() if entry["name"] == wanted), None)
            if wanted
            else None
        )

    def save(self, given: Any, notes: list[str]) -> list[str]:
        """Saves (or deletes) the templates given; answers what was saved
        or deleted, as lines for the model, and adds problems to notes."""
        if not isinstance(given, list):
            notes.append("save_templates: not a list, nothing saved")
            return []
        changes: list[tuple[str, dict[str, Any] | None]] = []
        done: list[str] = []
        for index, entry in enumerate(given[:MAX_SAVES_PER_CALL]):
            path = f"save_templates[{index}]"
            if not isinstance(entry, dict):
                notes.append(f"{path}: not an object, not saved")
                continue
            name = _name(entry.get("name"))
            if not name:
                notes.append(
                    f"{path}.name: use lowercase letters, digits and dashes (up to 40), not saved"
                )
                continue
            card = entry.get("card")
            if card is None:
                changes.append((name, None))
                continue
            problem = _template_problem(card)
            if problem:
                notes.append(f"{path} {name}: {problem}, not saved")
                continue
            # Checked filled with sample text, so its mistakes show now.
            checks: list[str] = []
            sample = expand_template(card, _sample_fill(card), checks, f"{path}.card")
            if sample is None or not card_schema.normalize_cards([sample], checks):
                notes.extend(checks[:10])
                notes.append(
                    f"{path} {name}: no composed card is left with sample text in its slots, not saved"
                )
                continue
            notes.extend(f"{line} (with sample text in its slots)" for line in checks[:10])
            about = (
                card_schema.clean_text(entry["about"])[:MAX_ABOUT_CHARS]
                if isinstance(entry.get("about"), str)
                else ""
            )
            changes.append((name, {"name": name, "about": about, "card": card}))
        if len(given) > MAX_SAVES_PER_CALL:
            notes.append(
                f"save_templates: at most {MAX_SAVES_PER_CALL} at once, the rest weren't saved"
            )
        if not changes:
            return done
        with _locked(self.path):
            templates = self._load()
            for name, template in changes:
                had = any(entry["name"] == name for entry in templates)
                templates = [entry for entry in templates if entry["name"] != name]
                if template is None:
                    done.append(
                        f"{name}: deleted" if had else f"{name}: there was no such template"
                    )
                    continue
                templates.append({**template, "saved_at": self.clock()})
                done.append(f"{name}: saved")
            if len(templates) > MAX_TEMPLATES:
                dropped = [entry["name"] for entry in templates[:-MAX_TEMPLATES]]
                notes.append(
                    f"save_templates: at most {MAX_TEMPLATES} are kept, so the oldest went: "
                    f"{', '.join(dropped)}"
                )
                templates = templates[-MAX_TEMPLATES:]
            _write(self.path, {"templates": templates})
        return done

    def fill(self, raw: dict[str, Any], notes: list[str], path: str) -> dict[str, Any] | None:
        """A card of type template as the composed card it fills, with the
        call's own title, live name, source and actions over the template's."""
        given = raw.get("template")
        if not isinstance(given, dict):
            notes.append(f"{path}.template: needs the template's name and fill, dropped")
            return None
        template = self.get(given.get("name"))
        if template is None:
            saved = self.names()
            notes.append(
                f"{path}.template.name: no saved template is called that "
                f"({'saved: ' + ', '.join(saved) if saved else 'none is saved yet'}), dropped"
            )
            return None
        fill = given.get("fill")
        if fill is None:
            fill = {}
        if not isinstance(fill, dict):
            # Named once, rather than as every slot not given, so the model
            # doesn't send the same wrong fill again.
            notes.append(
                f"{path}.template.fill: {_a_kind(fill)}, which must be an object of slot values, "
                f"filled as empty"
            )
            card = expand_template(template["card"], {}, [], f"{path}.template")
        else:
            card = expand_template(template["card"], fill, notes, f"{path}.template")
        if card is None:
            return None
        for key in ("title", "live", "source", "actions"):
            if raw.get(key) is not None:
                card[key] = raw[key]
        return card


def _template_problem(card: Any) -> str | None:
    if (
        not isinstance(card, dict)
        or not isinstance(card.get("type"), str)
        or card_schema.clean_text(card["type"]).lower() != "composed"
    ):
        return "a template is a composed card"
    try:
        size = len(json.dumps(card, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return "not JSON"
    if size > MAX_TEMPLATE_BYTES:
        return f"over {MAX_TEMPLATE_BYTES // 1024} KB"
    return None


@contextmanager
def _locked(path: Path) -> Generator[None]:
    """Held while the file is read and written: two agents may save at once."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with _lock, open(lock_path, "a+b") as handle, _exclusive(handle):
        yield


def _write(path: Path, state: dict[str, Any]) -> None:
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".conduit-card-templates-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        _sync_directory(path.parent)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise
