"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import keep_alive

sys.modules[__name__] = keep_alive
