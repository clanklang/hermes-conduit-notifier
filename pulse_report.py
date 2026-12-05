"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_report

sys.modules[__name__] = pulse_report
