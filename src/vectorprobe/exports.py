"""Compatibility import for vectorprobe.reporting.exports."""

import sys

from .reporting import exports as _implementation

sys.modules[__name__] = _implementation
