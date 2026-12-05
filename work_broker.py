"""Compatibility import for the work package."""

import sys

from .conduit.work import work_broker

sys.modules[__name__] = work_broker
