"""Compatibility import for vectorprobe.configuration.queries."""

import sys

from .configuration import queries as _implementation

sys.modules[__name__] = _implementation
