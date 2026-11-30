"""Compatibility import for vectorprobe.execution.adapter."""

import sys

from .execution import adapter as _implementation

sys.modules[__name__] = _implementation
