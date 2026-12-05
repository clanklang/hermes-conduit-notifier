"""Compatibility import for the notifications package."""

import sys

from .conduit.notifications import push_proxy

sys.modules[__name__] = push_proxy
