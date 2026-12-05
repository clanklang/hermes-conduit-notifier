"""Compatibility import for the work package."""

import sys

from .conduit.work import workspace_git

sys.modules[__name__] = workspace_git
