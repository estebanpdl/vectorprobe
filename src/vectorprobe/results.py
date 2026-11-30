"""Compatibility import for vectorprobe.execution.results."""

import sys

from .execution import results as _implementation

sys.modules[__name__] = _implementation
