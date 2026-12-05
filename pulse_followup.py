"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_followup

sys.modules[__name__] = pulse_followup
