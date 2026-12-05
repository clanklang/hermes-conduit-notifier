"""Compatibility import for the work package."""

import sys

from .conduit.work import work_store

sys.modules[__name__] = work_store
