"""Compatibility import for vectorprobe.accounting.usage."""

import sys

from .accounting import usage as _implementation

sys.modules[__name__] = _implementation
