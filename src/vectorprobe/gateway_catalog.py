"""Compatibility import for vectorprobe.providers.openrouter.catalog."""

import sys

from .providers.openrouter import catalog as _implementation

sys.modules[__name__] = _implementation
