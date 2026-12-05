"""Compatibility import for the chats package."""

import sys

from .conduit.chats import hidden_silence

sys.modules[__name__] = hidden_silence
