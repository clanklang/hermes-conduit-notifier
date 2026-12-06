"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_hours

sys.modules[__name__] = pulse_hours
