"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_planner

sys.modules[__name__] = room_planner
