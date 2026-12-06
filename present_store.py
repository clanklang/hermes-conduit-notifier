"""Hermes asks the user to OK something on their phone: the confirm prompts
``conduit_present`` shows and how the user answered them.

Before an action the user should approve (sending a message, buying,
deleting), Hermes keeps a prompt here: a title, a Markdown preview of what
will happen and the label of the button that does it. The relay wakes the
phone (``phone.changes``), Conduit fetches the waiting prompts with an
exchange, shows its confirm panel and reports the answer on its next
exchange: confirmed, declined or edit, by tap or by voice during a call.

The phone is where the user answers, not the gate: nothing here acts on an
answer. The agent reads it with the tool and does (or doesn't do) the action
itself. An answer the agent hasn't seen yet stays unreported until the tool
returns it once.

The same exchange carries the cards ``conduit_show`` puts on the screen of
a voice call (a table, steps, a chart): short-lived, shown once by a phone
that says it can (feature ``show-cards``), never answered. A card can carry
rich cards (maps and places, ``card_schema``) beside its Markdown; a phone
that doesn't draw them shows the Markdown. ``fallback`` marks Markdown that
is only the cards' own text, which a phone that draws them leaves out.

State lives in the profile's ``conduit-present.json`` beside the pairing
state. The tool (agent process) and the dashboard route (dashboard process)
both use this module, including when the dashboard loads it by path.
"""

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from uuid import uuid4

if __package__:
    from .conduit.presentation import store as _store  # ty: ignore[import-not-found]
else:
    # Dashboard reloads must use a fresh copy from the directory they serve.
    _name = f"_conduit_present_store_{uuid4().hex}"
    _package = ModuleType(_name)
    _package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[_name] = _package
    try:
        _store = import_module(f"{_name}.conduit.presentation.store")
    finally:
        for _module_name in tuple(sys.modules):
            if _module_name == _name or _module_name.startswith(f"{_name}."):
                sys.modules.pop(_module_name, None)

if __package__ and getattr(sys.modules.get(__name__), "__dict__", None) is globals():
    sys.modules[__name__] = _store


def __getattr__(name):
    return getattr(_store, name)


def __dir__():
    return dir(_store)
