"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import events

sys.modules[__name__] = events
