"""Compatibility import for the work package."""

import sys

from .conduit.work import work_models

sys.modules[__name__] = work_models
