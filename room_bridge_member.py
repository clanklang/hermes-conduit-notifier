"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_bridge_member

sys.modules[__name__] = room_bridge_member
