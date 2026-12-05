"""Compatibility import for the work package."""

import sys

from .conduit.work import workspace_files

sys.modules[__name__] = workspace_files
