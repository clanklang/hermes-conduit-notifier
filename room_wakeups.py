"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_wakeups

sys.modules[__name__] = room_wakeups
