"""A hidden turn answered with only a silence marker stays silent.

Conduit's own turns into a chat are hidden (``prompt.submit`` with
``display_kind: "hidden"``): a bot's work update from its workstreams, Pulse's
turns, and the predictive nudge the phone and the desktop send. The work
update and the nudge tell the model to answer exactly ``[SILENT]`` when the
user has nothing to hear, and no user bubble shows a hidden turn's ask, so a
silent answer leaves nothing in the chat.

Hermes' gateway lets a bare silence marker through only on its own internal
turns (``gateway/response_filters.py``, ``silence_allowed``: a machinery
display kind, or ``reply_expected=False``). ``hidden`` is the only kind a
client may set, and it isn't one of those, so once a chat runs on the
gateway's session authority the turn ends on Hermes' warning instead: "The
model returned only a silence marker for a message that needed a reply."
(hermes-conduit#3697: 5 in 6 minutes across two Bot Chats, on a gateway
whose work updates had gone through quietly for a week.)

Until Hermes counts it, a hidden turn's silence is allowed as its internal
turns' is: nothing visible asked for a reply. Any other turn is left to
Hermes, a human's included.
"""

from __future__ import annotations

import functools
import importlib
import logging
import threading
from collections.abc import Callable
from typing import Any

try:
    from ... import on_duty  # ty: ignore[import-not-found]
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location(
        "conduit_push_on_duty", _pathlib.Path(__file__).resolve().parents[2] / "on_duty.py"
    )
    assert _spec is not None and _spec.loader is not None
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

FILTERS = "gateway.response_filters"
FUNCTION = "silence_allowed"
HIDDEN = "hidden"
_GUARD_FLAG = "__conduit_hidden_silence__"
ON_DUTY = "conduit_push_hidden_silence_guards"

_lock = threading.Lock()
_installed: tuple[Any, Callable[..., Any], Callable[..., Any]] | None = None


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def allowed(
        display_kind: Any, reply_expected: bool | None = None, *args: Any, **kwargs: Any
    ) -> Any:
        # A sender that says it wants a reply keeps Hermes' rule.
        if display_kind == HIDDEN and reply_expected is not True:
            return True
        return own(display_kind, reply_expected, *args, **kwargs)

    functools.update_wrapper(allowed, own)
    setattr(allowed, _GUARD_FLAG, True)
    return allowed


def install() -> bool:
    """Puts the guard on Hermes' rule, once per process. False when this
    Hermes has no such rule, whose hidden turns then go as Hermes has them."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            filters = importlib.import_module(FILTERS)
        except Exception:
            logger.debug("conduit_push: no Hermes response filters to guard", exc_info=True)
            return False
        own = getattr(filters, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info(
                "conduit_push: this Hermes has no %s, so a hidden turn's silence is left as Hermes "
                "judges it",
                FUNCTION,
            )
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, filters, FUNCTION, guard)
        _installed = (filters, own, guard)
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own rule goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            filters, own, guard = installed
            on_duty.hand_back(ON_DUTY, filters, FUNCTION, own, guard)
