"""Compatibility import for the chats package."""

import sys

from .conduit.chats import reply_sources

sys.modules[__name__] = reply_sources
