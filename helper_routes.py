"""Compatibility import for the chats package."""

import sys

from .conduit.chats import helper_routes

sys.modules[__name__] = helper_routes
