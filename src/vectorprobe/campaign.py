"""Compatibility import for vectorprobe.execution.campaign."""

import sys

from .execution import campaign as _implementation

sys.modules[__name__] = _implementation
