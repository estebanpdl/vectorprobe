"""Compatibility import for vectorprobe.execution.attempts."""

import sys

from .execution import attempts as _implementation

sys.modules[__name__] = _implementation
