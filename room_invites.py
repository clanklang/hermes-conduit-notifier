"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_invites

sys.modules[__name__] = room_invites
