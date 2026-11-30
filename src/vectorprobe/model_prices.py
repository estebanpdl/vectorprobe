"""Compatibility import for vectorprobe.accounting.model_prices."""

import sys

from .accounting import model_prices as _implementation

sys.modules[__name__] = _implementation
