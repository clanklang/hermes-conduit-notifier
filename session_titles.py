"""Compatibility import for the chats package."""

import sys

from .conduit.chats import session_titles

sys.modules[__name__] = session_titles
