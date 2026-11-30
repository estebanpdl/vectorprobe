"""Compatibility import for vectorprobe.accounting.spend."""

import sys

from .accounting import spend as _implementation

sys.modules[__name__] = _implementation
