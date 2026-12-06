"""Compatibility import for saved card templates."""

import sys

from .conduit.cards import templates

sys.modules[__name__] = templates
