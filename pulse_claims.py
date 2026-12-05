"""Compatibility import for the pulse package."""

import sys

from .conduit.pulse import pulse_claims

sys.modules[__name__] = pulse_claims
