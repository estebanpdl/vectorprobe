"""Compatibility import for vectorprobe.providers.openrouter.search."""

import sys

from .providers.openrouter import search as _implementation

sys.modules[__name__] = _implementation
