"""Compatibility import for the chats package."""

import sys

from .conduit.chats import helper_holds

sys.modules[__name__] = helper_holds
