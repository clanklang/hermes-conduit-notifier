"""Compatibility import for the rooms package."""

import sys

from .conduit.rooms import room_files_link

sys.modules[__name__] = room_files_link
