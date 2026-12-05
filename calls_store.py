"""Compatibility import for the calls package."""

import sys

from .conduit.calls import calls_store

sys.modules[__name__] = calls_store
