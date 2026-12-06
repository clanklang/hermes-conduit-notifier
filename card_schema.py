"""Compatibility import for the card schema, including dashboard path loads."""

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType

if __package__:
    from .conduit.cards import schema as _schema
else:
    # The dashboard can load this file by path without registering the plugin.
    # Anchor its private package to the install being loaded, not sys.path.
    _root = Path(__file__).resolve().parent
    _name = f"{__name__}_{hash(_root):x}_parts"
    _package = ModuleType(_name)
    _package.__path__ = [str(_root)]
    sys.modules.setdefault(_name, _package)
    _schema = import_module(f"{_name}.conduit.cards.schema")

if getattr(sys.modules.get(__name__), "__dict__", None) is globals():
    sys.modules[__name__] = _schema


def __getattr__(name):
    return getattr(_schema, name)


def __dir__():
    return dir(_schema)
