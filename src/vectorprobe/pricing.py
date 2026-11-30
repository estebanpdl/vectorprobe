"""Compatibility import for vectorprobe.accounting.pricing."""

import sys

from .accounting import pricing as _implementation

sys.modules[__name__] = _implementation
