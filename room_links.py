"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_links

sys.modules[__name__] = room_links
