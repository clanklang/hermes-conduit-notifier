"""Compatibility import for the chats package."""

import sys

from .conduit.chats import chat_takeover

sys.modules[__name__] = chat_takeover
