"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import client

sys.modules[__name__] = client
