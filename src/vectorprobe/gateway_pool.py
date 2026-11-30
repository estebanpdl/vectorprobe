"""Compatibility import for vectorprobe.providers.openrouter.pool."""

import sys

from .providers.openrouter import pool as _implementation

sys.modules[__name__] = _implementation
