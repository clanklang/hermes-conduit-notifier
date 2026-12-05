"""Pairing persistence and device selection for the current Hermes profile."""

from __future__ import annotations

import contextvars
import json
import os
import re
import secrets
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home  # ty: ignore[import-not-found]

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

# Keep the main file's name and shape for older plugins and dashboards.
MAIN_STATE_NAME = "conduit-push.json"
DEVICES_DIRECTORY = "conduit-push-devices"
_INSTALLATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The device whose pairing state_path() and everything reading it use: None
# for the main pairing. Set around one device's send (enqueue) or read.
_device: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "conduit_push_device", default=None
)


def main_state_path() -> Path:
    return get_hermes_home() / MAIN_STATE_NAME


def installation_key(installation_id: Any) -> str | None:
    """The relay installation id as a device file is named, or None for
    anything that isn't one (never a path)."""
    if not isinstance(installation_id, str):
        return None
    key = installation_id.strip().lower()
    return key if _INSTALLATION_ID.fullmatch(key) else None


def device_state_path(installation_id: str) -> Path:
    key = installation_key(installation_id)
    if key is None:
        raise ValueError("not a relay installation id")
    return get_hermes_home() / DEVICES_DIRECTORY / f"{key}.json"


def state_path() -> Path:
    device = _device.get()
    return main_state_path() if device is None else device_state_path(device)


@contextmanager
def for_device(installation_id: str | None) -> Generator[None, None, None]:
    """Reads and writes in the block go to ``installation_id``'s pairing
    (None: the main one)."""
    key = None if installation_id is None else installation_key(installation_id)
    if installation_id is not None and key is None:
        raise ValueError("not a relay installation id")
    token = _device.set(key)
    try:
        yield
    finally:
        _device.reset(token)


def _read_pairing(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, RecursionError):
        return None
    if not isinstance(value, dict) or not value.get("credential"):
        return None
    return value


def _main_pairing() -> dict[str, Any] | None:
    token = _device.set(None)
    try:
        return load_state()
    finally:
        _device.reset(token)


def other_devices(main: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """The profile's pairings with other devices than the main one, the
    first paired first: (installation id, state). None without a main one,
    and none for the main device's own installation."""
    main = main if main is not None else _main_pairing()
    if not main:
        return []
    found: list[tuple[str, dict[str, Any]]] = []
    try:
        entries = list((get_hermes_home() / DEVICES_DIRECTORY).iterdir())
    except OSError:
        return []
    for entry in entries:
        key = installation_key(entry.name[:-5]) if entry.name.endswith(".json") else None
        if key is None or key == installation_key(main.get("installation_id")):
            continue
        state = _read_pairing(entry)
        # A file is that installation's only: one holding another's is skipped.
        if state and installation_key(state.get("installation_id")) == key:
            found.append((key, state))
    found.sort(key=lambda item: (str(item[1].get("paired_at") or ""), item[0]))
    return found


def paired_devices() -> list[tuple[str | None, dict[str, Any]]]:
    """Every pairing of this profile, the main one first (its id None)."""
    main = _main_pairing()
    if not main:
        return []
    return [(None, main), *other_devices(main)]


def load_state() -> dict[str, Any] | None:
    """The pairing state_path() names: the main one unless a device's is
    set (for_device)."""
    if _device.get() is not None and not _read_pairing(main_state_path()):
        # Another device's pairing lasts only while the main one does.
        return None
    return _read_pairing(state_path())


def state_lock_path(path: Path) -> Path:
    # dashboard/api/pairing.py locks the same file (_pairing_state_lock_path);
    # tests/test_e2e.py checks the two stay identical.
    return path.with_name(f".{path.name}.lock")


@contextmanager
def state_file_lock(path: Path) -> Generator[None, None, None]:
    """Serializes writers of conduit-push.json across processes.

    The hooks run in the agent process and the dashboard provisions the
    encryption key from its own process; both take this lock (the dashboard
    uses the same lock file) around their writes.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state_lock_path(path), "a+b") as handle, _exclusive(handle):
        yield


@contextmanager
def _exclusive(handle: Any) -> Generator[None, None, None]:
    if sys.platform == "win32":
        # Windows: lock the lock file's first byte. LK_LOCK gives up after
        # about ten seconds; retry for about a minute, then give up loudly.
        handle.seek(0)
        for attempt in range(6):  # about a minute
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def save_state(value: dict[str, Any]) -> None:
    path = state_path()
    with state_file_lock(path):
        _write_state(value, path)


def update_state(change: Callable[[dict[str, Any]], bool | None]) -> bool:
    """Change the saved pairing in place: read, ``change`` and write it back
    under the state lock, so a pairing another process replaced or removed
    meanwhile is never written over. False when the profile isn't paired or
    ``change`` returned False (nothing written)."""
    path = state_path()
    with state_file_lock(path):
        state = load_state()
        if not state or change(state) is False:
            return False
        _write_state(state, path)
    return True


def _write_state(value: dict[str, Any], path: Path) -> None:
    # Callers hold state_file_lock (a second flock of it from the same
    # process would wait on itself).
    _keep_provisioned_key(value, path)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    # Owner-only from creation: the file holds the relay credential and the
    # pairing secret, so it's never readable by others, even for a moment
    # or if the process dies before the rename.
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def _keep_provisioned_key(value: dict[str, Any], path: Path) -> None:
    # A caller that loaded the state before the dashboard stored an
    # encryption key must not write it back without the key: that would
    # quietly turn encryption off for the pairing. The key belongs to the
    # pairing, so a new pairing (different installation or gateway) drops it.
    # Likewise a caller holding an older key must not write it back over
    # one the phone has since replaced (keys carry their created_at).
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return
    if (
        not isinstance(current, dict)
        or current.get("e2e") is None
        or current.get("installation_id") != value.get("installation_id")
        or current.get("gateway_id") != value.get("gateway_id")
    ):
        return
    # A tie (two keys stored in the same second) goes to the file: only the
    # dashboard stores keys, so the file's is the newer one.
    if "e2e" not in value or (
        current["e2e"] != value["e2e"]
        and _key_created_at(current["e2e"]) >= _key_created_at(value["e2e"])
    ):
        value["e2e"] = current["e2e"]
        # The rotation that stored it came with these: the key it replaced
        # and the cleared request.
        for field in ("e2e_previous", "rotate_requested_at", "rotate_without_overlap"):
            if field in current:
                value[field] = current[field]
            else:
                value.pop(field, None)


def _key_created_at(record: Any) -> str:
    return str(record.get("created_at") or "") if isinstance(record, dict) else ""


def remove_state(credential: str | None = None, *, unpaired: bool = False) -> None:
    """Remove the saved pairing; with ``credential``, only while the saved
    pairing still carries it, and with ``unpaired`` only while none is saved
    (a leftover file), so a pairing claimed meanwhile stays."""
    path = state_path()
    with state_file_lock(path):
        if (credential is not None or unpaired) and (load_state() or {}).get("credential") not in (
            None,
            credential,
        ):
            return
        path.unlink(missing_ok=True)


# Devices removed from this profile's notifications in Conduit (the
# dashboard's POST /pair/remove keeps the list, dashboard/api/pairing.py).
REMOVED_DEVICES_NAME = "conduit-push-removed.json"


def _forget_removed_device(installation_id: Any) -> None:
    key = installation_key(installation_id)
    if key is None:
        return
    path = get_hermes_home() / REMOVED_DEVICES_NAME
    with state_file_lock(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, OSError, RecursionError):
            return
        listed = value.get("removed") if isinstance(value, dict) else None
        if not isinstance(listed, list) or key not in listed:
            return
        kept = [item for item in listed if item != key]
        if kept:
            _write_state({"removed": kept}, path)
        else:
            path.unlink(missing_ok=True)


def set_redact_content(enabled: bool) -> bool:
    """Persist this profile's content-redaction switch (#192).

    Returns False when the profile is not paired (nothing to configure).
    """

    def switch(state: dict[str, Any]) -> None:
        state["redact_content"] = bool(enabled)
        if enabled and not state.get("redact_key"):
            # Local-only key for re-keying event ids; never sent to the relay.
            state["redact_key"] = secrets.token_hex(32)

    return update_state(switch)


def redact_key(state: dict[str, Any]) -> str:
    # A state that has redact_content without a key (hand-edited, or written
    # by a pre-key build) gets one minted and persisted once, so ids stay
    # stable across deliveries and relay dedup keeps working.
    key = state.get("redact_key")
    if not key:
        key = secrets.token_hex(32)

        def keep(current: dict[str, Any]) -> bool:
            nonlocal key
            # Only into the pairing this send read: one replaced or removed
            # since keeps the key for this send alone.
            if any(
                current.get(name) != state.get(name)
                for name in ("credential", "installation_id", "gateway_id")
            ):
                return False
            if current.get("redact_key"):  # another process minted one first
                key = current["redact_key"]
                return False
            current["redact_key"] = key
            return True

        update_state(keep)
        state["redact_key"] = key
    return str(key)
