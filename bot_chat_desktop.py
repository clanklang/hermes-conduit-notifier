"""Compatibility import for the chats package."""

import sys

from .conduit.chats import bot_chat_desktop

sys.modules[__name__] = bot_chat_desktop
