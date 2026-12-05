"""Compatibility import for the chats package."""

import sys

from .conduit.chats import quiet_turns

sys.modules[__name__] = quiet_turns
