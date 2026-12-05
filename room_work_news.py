"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_work_news

sys.modules[__name__] = room_work_news
