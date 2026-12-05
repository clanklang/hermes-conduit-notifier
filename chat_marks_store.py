"""Compatibility import for the chats package."""

import sys

from .conduit.chats import chat_marks_store

sys.modules[__name__] = chat_marks_store
