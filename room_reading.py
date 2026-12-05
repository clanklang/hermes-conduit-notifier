"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_reading

sys.modules[__name__] = room_reading
