"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import relay_urls

sys.modules[__name__] = relay_urls
