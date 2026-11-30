"""Compatibility import for vectorprobe.reporting.export_sources."""

import sys

from .reporting import export_sources as _implementation

sys.modules[__name__] = _implementation
