"""Compatibility import for the chats package."""

import sys

from .conduit.chats import chat_on_screen

sys.modules[__name__] = chat_on_screen
