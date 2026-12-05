"""Compatibility import for the chats package."""

import sys

from .conduit.chats import gateway_chats

sys.modules[__name__] = gateway_chats
