"""Compatibility import for the chats package."""

import sys

from .conduit.chats import forks

sys.modules[__name__] = forks
