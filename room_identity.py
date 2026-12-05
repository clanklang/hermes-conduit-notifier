"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_identity

sys.modules[__name__] = room_identity
