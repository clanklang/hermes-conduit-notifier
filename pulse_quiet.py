"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_quiet

sys.modules[__name__] = pulse_quiet
