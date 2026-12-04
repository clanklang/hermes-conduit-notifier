"""Explicit checkout-relative path helpers for the Conduit notifier plugin."""

from __future__ import annotations

import hashlib
from pathlib import Path

SKIP_CODE_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        "dev",
        "mailbox",
        "node_modules",
        "probes",
        "relay",
        "scripts",
        "tests",
        "upstream",
    }
)


def plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def manifest_path(root: Path | None = None) -> Path:
    return (root or plugin_root()) / "plugin.yaml"


def manifest_version(root: Path | None = None) -> str:
    with manifest_path(root).open(encoding="utf-8") as handle:
        for line in handle:
            key, _, value = line.partition(":")
            if key.strip() == "version":
                version = value.strip().strip("\"'")
                if version:
                    return version
    raise RuntimeError("plugin.yaml declares no version")


def skill_path(skill_name: str, root: Path | None = None) -> Path:
    return (root or plugin_root()) / "skills" / skill_name / "SKILL.md"


def card_schema_path(root: Path | None = None) -> Path:
    return (root or plugin_root()) / "cards" / "card-schema.json"


def word_list_path(filename: str = "bip39_english.txt", root: Path | None = None) -> Path:
    return (root or plugin_root()) / filename


def dashboard_dir(root: Path | None = None) -> Path:
    return (root or plugin_root()) / "dashboard"


def desktop_dir(root: Path | None = None) -> Path:
    return (root or plugin_root()) / "desktop"


def _is_shipped_python(relative: Path) -> bool:
    return all(
        part not in SKIP_CODE_DIRS and not part.startswith(".") for part in relative.parts[:-1]
    )


def shipped_python_files(root: Path | None = None) -> list[Path]:
    base = root or plugin_root()
    files = [
        path
        for path in base.rglob("*.py")
        if path.is_file() and _is_shipped_python(path.relative_to(base))
    ]
    return sorted(files, key=lambda path: path.relative_to(base).as_posix())


def build_stamp(root: Path | None = None) -> str:
    base = root or plugin_root()
    digest = hashlib.sha256()
    for path in shipped_python_files(base):
        try:
            info = path.stat()
        except OSError:
            continue
        rel = path.relative_to(base).as_posix()
        digest.update(f"{rel}:{info.st_mtime_ns}:{info.st_size};".encode())
    return digest.hexdigest()[:12]
