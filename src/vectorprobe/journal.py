"""Compatibility import for vectorprobe.execution.journal."""

import sys

from .execution import journal as _implementation

sys.modules[__name__] = _implementation
