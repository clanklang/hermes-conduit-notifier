"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import e2e

sys.modules[__name__] = e2e
