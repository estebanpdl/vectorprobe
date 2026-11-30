"""Compatibility import for vectorprobe.configuration.search_locations."""

import sys

from .configuration import search_locations as _implementation

sys.modules[__name__] = _implementation
