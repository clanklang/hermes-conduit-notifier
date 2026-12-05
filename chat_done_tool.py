"""Compatibility import for the chats package."""

import sys

from .conduit.chats import chat_done_tool

sys.modules[__name__] = chat_done_tool
