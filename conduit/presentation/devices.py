"""Phone exchange, capability detection, and device records."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from .cards import _for_device
from .prompts import _elsewhere, _public, _take_result
from .protocol import (
    _INSTALLATION,
    CHAT_CARDS_FEATURE,
    DEVICE_TTL_S,
    FEATURE_DEVICE_RECENT_S,
    LINK_ASK_FEATURE,
    MAX_DEVICE_NAME_CHARS,
    MAX_DEVICES,
    MAX_FEATURES,
    MAX_RESULTS,
    MAX_ROOM_ASKS_SHOWN,
    MAX_WAITING,
    NAVIGATE_FEATURE,
    PC_ASK_FEATURE,
    ROOM_ASK_FEATURE,
    ROOM_WORK_FEATURE,
    SEEN_REFRESH_S,
    SHOW_FEATURE,
    PresentError,
    StateLock,
    _line,
)

_BUILD = re.compile(r"\s*(\d+(?:\.\d+){0,3})")


def _build(version: Any) -> tuple[int, ...] | None:
    """A Conduit's app version as numbers to compare ("2.4.0" -> (2, 4, 0)),
    trailing zeros dropped so 2.4 and 2.4.0 match; None when it has none."""
    match = _BUILD.match(version) if isinstance(version, str) else None
    if not match:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def exchange(
    locked: StateLock, clock: Callable[[], float], schema_for_store: Callable[[], Any], body: Any
) -> dict[str, Any]:
    """A phone's exchange: what the user answered, then the prompts still
    waiting. Answers for prompts already answered, expired or unknown are
    ignored: the first answer wins."""
    if not isinstance(body, dict):
        raise PresentError("invalid", "Expected a JSON object")
    installation = body.get("installation_id")
    if not isinstance(installation, str) or not _INSTALLATION.match(installation):
        raise PresentError("invalid", "installation_id must be a plain id")
    results = body.get("results", [])
    if results is None:
        results = []
    if not isinstance(results, list) or len(results) > MAX_RESULTS:
        raise PresentError("invalid", "results must be a short list")
    with locked() as state:
        now = clock()
        device = {
            "name": _line(body.get("device"), MAX_DEVICE_NAME_CHARS) or "Conduit",
            "app_version": _line(body.get("app_version"), 40),
            "features": _features(body.get("features")),
            "seen_at": now,
        }
        # A phone polls often: an unchanged device is only re-stamped once
        # a minute, so a quiet exchange doesn't rewrite the file.
        known = state["devices"].get(installation)
        if (
            isinstance(known, dict)
            and known.get("name") == device["name"]
            and known.get("app_version") == device["app_version"]
            and known.get("features", []) == device["features"]
            and isinstance(known.get("seen_at"), (int, float))
            and 0 <= now - known["seen_at"] < SEEN_REFRESH_S
        ):
            device["seen_at"] = known["seen_at"]
        state["devices"][installation] = device
        _trim_devices(state)
        for result in results:
            _take_result(state, installation, device["features"], result, now)
        # The newest, within a cap only a hand-edited store can exceed.
        shown = [
            prompt
            for prompt in state["prompts"]
            if prompt["status"] == "waiting"
            and (not prompt.get("maps") or NAVIGATE_FEATURE in device["features"])
            and (not prompt.get("room") or ROOM_ASK_FEATURE in device["features"])
            and (not prompt.get("room", {}).get("work") or ROOM_WORK_FEATURE in device["features"])
            and (not prompt.get("link") or LINK_ASK_FEATURE in device["features"])
            and (not prompt.get("pc") or PC_ASK_FEATURE in device["features"])
        ]
        # Each the newest within its own cap: a room's or a Link's asks never push the owner's own prompts off
        # the phone.
        kept = {
            prompt["id"]
            for prompt in [prompt for prompt in shown if not _elsewhere(prompt)][-MAX_WAITING:]
            + [prompt for prompt in shown if _elsewhere(prompt)][-MAX_ROOM_ASKS_SHOWN:]
        }
        waiting = [_public(prompt) for prompt in shown if prompt["id"] in kept]
        # Expired cards leave the file; the rest go only to a phone that
        # shows them.
        state["cards"] = [card for card in state["cards"] if now < card["expires_at"]]
        cards = (
            [_for_device(card, device["features"], schema_for_store) for card in state["cards"]]
            if SHOW_FEATURE in device["features"]
            else []
        )
    # Only a host with cards to show says so.
    return {"prompts": waiting, **({"cards": cards} if cards else {})}


def has_feature_everywhere(devices: dict[str, Any], now: float, feature: str) -> bool:
    """Whether every Conduit that draws cards (on a call or in chats),
    exchanged with this profile in the last FEATURE_DEVICE_RECENT_S and
    runs the newest Conduit among them says it can do ``feature``; False
    when there's none. An older build shows less until it updates, and
    never holds a card back from the one in use (Eric, 2026-11-09: a
    2.3.0 iPad kept review cards off the 2.4.0 phone)."""
    drawing = [
        device
        for device in devices.values()
        if {SHOW_FEATURE, CHAT_CARDS_FEATURE} & set(device["features"])
        and now - device["seen_at"] < FEATURE_DEVICE_RECENT_S
    ]
    builds = [_build(device.get("app_version")) for device in drawing]
    newest = max((build for build in builds if build is not None), default=None)
    if newest is not None:
        drawing = [
            device for device, build in zip(drawing, builds, strict=False) if build == newest
        ]
    return bool(drawing) and all(feature in device["features"] for device in drawing)


def normalize_devices(devices: Any, now: float) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for installation, device in devices.items() if isinstance(devices, dict) else ():
        if (
            not isinstance(installation, str)
            or not _INSTALLATION.match(installation)
            or not isinstance(device, dict)
        ):
            continue
        seen = device.get("seen_at")
        if (
            not isinstance(seen, (int, float))
            or isinstance(seen, bool)
            or now - seen > DEVICE_TTL_S
        ):
            continue
        kept[installation] = {
            "name": _line(device.get("name"), MAX_DEVICE_NAME_CHARS) or "Conduit",
            "app_version": _line(device.get("app_version"), 40),
            "features": _features(device.get("features")),
            "seen_at": float(seen),
        }
    return kept


def _features(value: Any) -> list[str]:
    """What a phone says it can do: short plain names, sorted."""
    if not isinstance(value, list):
        return []
    names = {_line(item, 40) for item in value[:MAX_FEATURES] if isinstance(item, str)}
    return sorted(name for name in names if name)


def _trim_devices(state: dict[str, Any]) -> None:
    devices = state["devices"]
    if len(devices) <= MAX_DEVICES:
        return
    for installation in sorted(devices, key=lambda item: devices[item]["seen_at"])[
        : len(devices) - MAX_DEVICES
    ]:
        del devices[installation]
