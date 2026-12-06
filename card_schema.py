"""Compatibility import for the card schema, including dashboard path loads."""

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from uuid import uuid4

if __package__:
    from .conduit.cards import schema as _schema
else:
    # Each dashboard path load must read a fresh schema from its install.
    _name = f"_conduit_card_schema_{uuid4().hex}"
    _package = ModuleType(_name)
    _package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[_name] = _package
    try:
        _schema = import_module(f"{_name}.conduit.cards.schema")
    finally:
        # All card imports are eager; a reload doesn't need these registry entries.
        for _module_name in tuple(sys.modules):
            if _module_name == _name or _module_name.startswith(f"{_name}."):
                sys.modules.pop(_module_name, None)

if getattr(sys.modules.get(__name__), "__dict__", None) is globals():
    sys.modules[__name__] = _schema


def __getattr__(name):
    return getattr(_schema, name)


def __dir__():
    return dir(_schema)
