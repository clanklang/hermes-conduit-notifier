"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_free_busy

sys.modules[__name__] = room_free_busy
