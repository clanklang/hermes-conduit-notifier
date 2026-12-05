"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_tools

sys.modules[__name__] = pulse_tools
