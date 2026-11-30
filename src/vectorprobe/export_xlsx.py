"""Compatibility import for vectorprobe.reporting.export_xlsx."""

import sys

from .reporting import export_xlsx as _implementation

sys.modules[__name__] = _implementation
