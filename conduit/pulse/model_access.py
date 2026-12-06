"""Resolve the Hermes model route and shape structured responses."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from . import pulse as _runtime
from . import pulse_hermes as hermes
from . import pulse_host as host
from . import pulse_memory as memory


def turn_model(pulse_store: Any) -> dict[str, str] | None:
    """The model Settings > Pulse picked, or None for the chat's own. A stored
    value that isn't one word per field is dropped: it goes into a flag string."""
    model = pulse_store.get(_runtime.MODEL)
    if not isinstance(model, dict):
        return None
    name, provider = model.get("model"), model.get("provider") or ""
    if (
        not isinstance(name, str)
        or not isinstance(provider, str)
        or not host.plain_flag_value(name)
        or (provider and not host.plain_flag_value(provider))
    ):
        return None
    return {"provider": provider, "model": name}


def chat_route(home: Path, chat_id: str) -> dict[str, str] | None:
    """The model and provider the Pulse chat's turns run on, as Hermes reads
    them back off the chat when it reopens it (a provider no longer set up is
    healed or dropped there, the same here): {"provider", "model"}, with
    "base_url" and "api_mode" when Hermes has them. None when the chat runs on
    Hermes's main model, or outside the process that hosts the chat, which
    can't tell."""
    server = sys.modules.get("tui_gateway.server")
    read_back = getattr(server, "_stored_session_runtime_overrides", None)
    if not chat_id or not callable(read_back):
        return None
    try:
        row = hermes.chat_model_row(home, chat_id)
        with _own_profile_scope():
            overrides = read_back(row) if row else {}
    except Exception:
        _runtime.logger.warning(
            "conduit_push: Pulse couldn't read its chat's model; its memory, report lists and "
            "follow-up checks stay on Hermes's main model",
            exc_info=True,
        )
        return None
    picked = overrides.get("model_override") if isinstance(overrides, dict) else None
    if not isinstance(picked, dict):
        return None
    model, provider = (
        str(picked.get("model") or "").strip(),
        str(picked.get("provider") or "").strip(),
    )
    if not model or not provider:
        return None  # a dropped provider: the chat is on Hermes's main one, as "auto" is
    route = {
        "provider": provider,
        "model": model,
        "base_url": str(picked.get("base_url") or "").strip(),
        "api_mode": str(picked.get("api_mode") or "").strip(),
    }
    return {key: value for key, value in route.items() if value}


def lent_route(home: Path, chat_id: str) -> dict[str, str] | None:
    """The route Pulse's calls outside its chat borrow: the Pulse chat's
    (``chat_route``), unless Hermes's "Pulse memory" slot names a model of its
    own, which then runs them without one."""
    return None if _runtime.memory_slot() else _runtime.chat_route(home, chat_id)


def chat_model(home: Path, chat_id: str) -> dict[str, str] | None:
    """The model the Pulse chat is set to, as stored: {"provider", "model"}.
    None when it runs on Hermes's main model, or state.db can't say."""
    try:
        row = hermes.chat_model_row(home, chat_id)
    except hermes.HermesUnreadable:
        return None
    if not row:
        return None
    try:
        config = json.loads(row.get("model_config") or "{}")
    except (TypeError, ValueError):
        config = {}
    config = config if isinstance(config, dict) else {}
    runtime = config.get("gateway_runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    billed = str(row.get("billing_provider") or "").strip()
    model = str(row.get("model") or config.get("model") or "").strip()
    # Where Hermes reads the provider from, in its order; "auto" and "custom" there name none.
    provider = str(
        runtime.get("provider")
        or config.get("provider")
        or (billed if billed.lower() not in ("auto", "custom") else "")
    ).strip()
    return {"provider": provider, "model": model} if model else None


def memory_slot() -> dict[str, str] | None:
    """The model the user gave Hermes's "Pulse memory" slot: {"provider",
    "model"}. None while it's on "auto", which is the Pulse chat's model, or
    the config can't be read."""
    try:
        from hermes_cli.config import load_config  # ty: ignore[import-not-found]

        config = load_config()
    except Exception:
        return None
    auxiliary = config.get("auxiliary") if isinstance(config, dict) else None
    slot = auxiliary.get(memory.TASK) if isinstance(auxiliary, dict) else None
    if not isinstance(slot, dict):
        return None
    provider, model = slot.get("provider") or "", slot.get("model") or ""
    if not isinstance(provider, str) or not isinstance(model, str):
        return None  # hand-edited into something Hermes can't route either
    provider, model = provider.strip(), model.strip()
    if not provider or provider.lower() == "auto":
        return None
    return {"provider": provider, "model": model}


def _memory_llm(
    instructions: str,
    text: str,
    purpose: str = "pulse memory",
    max_tokens: int = memory.MAX_TOKENS,
    route: dict[str, str] | None = None,
    schema: dict | None = None,
    cut_off: type[Exception] | None = None,
) -> tuple[Any, int]:
    """One Pulse model call, on Hermes's "Pulse memory" slot. ``route`` is
    the Pulse chat's model (``lent_route``), which that slot left on "auto"
    then means, as Settings > Pulse's "Default" (and the model it names) says.
    ``schema``: the reply's JSON schema, sent as its shape (structured_args).
    A reply that isn't JSON is logged with its size (``_log_unread``), and
    ``cut_off``, when given, is raised for one that ran out of room."""
    llm = getattr(_runtime._ctx, "llm", None)
    if llm is None:
        raise RuntimeError("this Hermes gives plugins no model access")
    try:
        with _own_profile_scope(), _on_route(route):
            result = llm.complete_structured(
                instructions=instructions,
                input=[{"type": "text", "text": text}],
                **structured_args(schema),
                task=memory.TASK if _runtime._memory_task else None,
                purpose=purpose,
                timeout=memory.CALL_TIMEOUT_S,
                max_tokens=max_tokens,
            )
    except Exception as error:
        # Callers record only the class; the provider's own words tell why (issue 1001).
        _runtime.logger.warning(
            "conduit_push: Pulse: the %s call failed: %s", purpose, error_text(error)
        )
        raise
    usage = getattr(result, "usage", None)
    parsed = getattr(result, "parsed", None)
    if parsed is None and _log_unread(result, purpose, max_tokens) and cut_off is not None:
        raise cut_off(f"the reply ran out of room ({max_tokens} tokens)")
    return parsed, int(getattr(usage, "total_tokens", 0) or 0)


# A reply this close to its limit ran out of room: providers count to it exactly.
CUT_OFF_SHARE = 0.98


def _log_unread(result: Any, purpose: str, max_tokens: int) -> bool:
    """Logs a Pulse call whose reply wasn't the JSON asked for, with what
    tells why from the log alone: the model, the reply's tokens against its
    limit and its length (Hermes gives plugins no finish reason). True when
    it ran out of room (notifier issue 947)."""
    reported = getattr(getattr(result, "usage", None), "output_tokens", None)
    output = int(reported or 0)
    cut = max_tokens > 0 and output >= max_tokens * CUT_OFF_SHARE
    text = getattr(result, "text", None)
    _runtime.logger.warning(
        "conduit_push: Pulse: the %s reply wasn't the JSON asked for%s (model %s, %s of %d reply tokens, "
        "%s characters)",
        purpose,
        ", cut off at its limit" if cut else "",
        getattr(result, "model", None) or "unknown",
        "unknown" if reported is None else output,
        max_tokens,
        len(text) if isinstance(text, str) else "unknown",
    )
    return cut


def structured_args(schema: dict | None) -> dict[str, Any]:
    """``complete_structured``'s reply format: the reply's JSON schema, or a
    bare object when a call names none. Never ``json_mode``: Hermes sends that
    as ``json_object``, which the Claude subscription provider refuses before
    calling Claude (only a schema goes), so every read failed on a Claude route
    (notifier issue 848). Hermes sends a schema with ``strict`` off and checks
    the reply against it; Pulse's and the watch's are loose for that, and
    closed (``closed_schema``) for Claude."""
    return {"json_schema": closed_schema(schema if schema is not None else {"type": "object"})}


def closed_schema(schema: Any) -> Any:
    """``schema`` with ``additionalProperties: false`` on every object that
    names its properties, nested ones too. Claude's structured output refuses
    an object schema without it (output_config.format: "'additionalProperties'
    must be explicitly set to false"), and Hermes passes the schema to Claude
    unchanged, so every Pulse call failed on a Claude route (notifier issue
    1001). A bare ``{"type": "object"}`` stays open, as Claude takes it, and
    an object that already says stays as it says. The reply only needs the
    keys it names: the code reads nothing else."""
    if isinstance(schema, list):
        return [closed_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    properties = schema.get("properties")
    out = {key: closed_schema(value) for key, value in schema.items() if key != "properties"}
    if isinstance(properties, dict):  # a map of names, not a schema: only its values close
        out["properties"] = {name: closed_schema(value) for name, value in properties.items()}
        out.setdefault("additionalProperties", False)
    elif "properties" in schema:
        out["properties"] = properties
    return out


# How much of a failed call's error the log keeps: a provider's 400 names the
# cause in its text, which the exception's class alone doesn't (issue 1001).
ERROR_TEXT_LIMIT = 500


def error_text(error: BaseException) -> str:
    """A failed model call's class and what it said, clipped, for the log."""
    said = " ".join(str(error).split())
    if len(said) > ERROR_TEXT_LIMIT:
        said = said[: ERROR_TEXT_LIMIT - 1] + "…"
    return f"{type(error).__name__}: {said}" if said else type(error).__name__


def _on_route(route: dict[str, str] | None) -> Any:
    """Makes ``route`` the main model for one call, so a slot on "auto"
    resolves to it, the way a chat's own side calls resolve to its model
    (Hermes's llm.oneshot lends a chat's model the same way). No route, or a
    Hermes without the binding, leaves Hermes's main model."""
    if not route:
        return nullcontext()
    try:
        from agent.auxiliary_client import scoped_runtime_main  # ty: ignore[import-not-found]
    except ImportError:
        return nullcontext()
    return scoped_runtime_main(route)


def _own_profile_scope() -> Any:
    """This profile's secret scope for a model call off any request.

    Once the dashboard has served another profile (Conduit's ``?profile=``)
    it hosts several, and a key read with no scope raises
    UnscopedSecretError instead of reading this profile's .env.
    """
    try:
        from hermes_cli.web_server_profiles import _config_profile_scope  # ty: ignore[import-not-found]
    except ImportError as exc:
        # Only a Hermes without profile hosting has nothing to scope.
        if exc.name not in ("hermes_cli", "hermes_cli.web_server_profiles"):
            raise
        return nullcontext()
    return _config_profile_scope(None)


# One Hermes home per process, like _ctx, so the cache needs no key.
_zone_cache: tuple[float, Any] = (0.0, None)


ZONE_TTL_S = 3600.0
