"""Compatibility import for vectorprobe.execution.rate_limits."""

import sys

from .execution import rate_limits as _implementation

sys.modules[__name__] = _implementation
