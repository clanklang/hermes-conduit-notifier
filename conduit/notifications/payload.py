"""Content policy for events sent to the push relay."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable
from typing import Any, cast

from . import e2e
from .events import redact_event
from .state import _device, _read_pairing, main_state_path, redact_key

logger = logging.getLogger("hermes.plugins.conduit_push")


def build_outgoing(
    event: dict[str, Any], state: dict[str, Any], *, sealing_time: Callable[[dict[str, Any]], float]
) -> dict[str, Any]:
    """The event exactly as it is sent to the relay for this pairing."""
    if event.get("type") == "plugin.hello":
        return e2e.content_free(event)
    if state.get("e2e") is None:
        return _unprovisioned(event, state)
    return _sealed(_redacted(event, _with_profile_privacy(state)), state, sealing_time)


def _with_profile_privacy(state: dict[str, Any]) -> dict[str, Any]:
    """Redacting content is the profile's choice, kept with the main pairing:
    another device's pairing sends under the main one's switch and key."""
    if _device.get() is None:
        return state
    main = _read_pairing(main_state_path()) or {}
    merged = {key: value for key, value in state.items() if key != "redact_content"}
    if main.get("redact_content"):
        merged["redact_content"] = True
    if main.get("redact_key"):
        merged["redact_key"] = main["redact_key"]
    return merged


def _unprovisioned(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    try:
        key = redact_key(state)
    except OSError:
        return e2e.content_free(_rekeyed(event, secrets.token_hex(32)))
    outgoing = e2e.content_free(_rekeyed(event, key))
    if isinstance(event.get("slot"), str) and event["slot"]:
        outgoing["slot"] = _keyed_slot(event["slot"], key)
    return outgoing


def _sealed(
    event: dict[str, Any], state: dict[str, Any], sealing_time: Callable[[dict[str, Any]], float]
) -> dict[str, Any]:
    keys = None
    try:
        keys = e2e.keys_from_state(state)
        return e2e.seal_event(
            event,
            cast(e2e.Keys, keys),
            installation_id=str(state.get("installation_id") or ""),
            gateway_id=str(state.get("gateway_id") or ""),
            now=sealing_time(state),
        )
    except Exception as error:
        logger.warning(
            "Conduit notification could not be encrypted; sending it without content: %s", error
        )
    if keys is None:
        # No usable key to re-key the event id with: use the local-only
        # redaction key so the relay still never sees the plain digest.
        return e2e.content_free(_rekeyed(event, redact_key(state)))
    return e2e.content_free(event, keys)


def _redacted(event: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    # Read the switch at send time so it applies to queued notifications too.
    if not state.get("redact_content"):
        return event
    redacted = redact_event(event)
    # Key the digest so the relay cannot guess content by hashing likely inputs.
    return _rekeyed(redacted, redact_key(state))


def _keyed_slot(slot: str, key: str) -> str:
    return hmac.new(key.encode(), b"slot\n" + slot.encode(), hashlib.sha256).hexdigest()[:16]


def _rekeyed(event: dict[str, Any], key: str) -> dict[str, Any]:
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return event
    prefix = event_id.split(":", 1)[0] if ":" in event_id else "event"
    keyed = hmac.new(key.encode(), event_id.encode(), hashlib.sha256).hexdigest()[:32]
    return {**event, "event_id": f"{prefix}:{keyed}"}
