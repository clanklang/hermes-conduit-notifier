"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_push

sys.modules[__name__] = pulse_push
