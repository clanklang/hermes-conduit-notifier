"""Compatibility import for the chats package."""

import sys

from .conduit.chats import compaction_skip

sys.modules[__name__] = compaction_skip
