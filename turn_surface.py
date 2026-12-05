"""Compatibility import for the chats package."""

import sys

from .conduit.chats import turn_surface

sys.modules[__name__] = turn_surface
