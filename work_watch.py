"""Compatibility import for the work package."""

import sys

from .conduit.work import work_watch

sys.modules[__name__] = work_watch
