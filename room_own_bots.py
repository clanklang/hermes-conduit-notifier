"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_own_bots

sys.modules[__name__] = room_own_bots
