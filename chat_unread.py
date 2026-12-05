"""Compatibility import for the chats package."""

import sys

from .conduit.chats import chat_unread

sys.modules[__name__] = chat_unread
