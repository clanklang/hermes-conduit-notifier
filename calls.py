"""Compatibility import for the calls package."""

import sys

from .conduit.calls import calls

sys.modules[__name__] = calls
