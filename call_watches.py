"""Compatibility import for the calls package."""

import sys

from .conduit.calls import call_watches

sys.modules[__name__] = call_watches
