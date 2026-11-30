"""Compatibility import for vectorprobe.reporting.export_schema."""

import sys

from .reporting import export_schema as _implementation

sys.modules[__name__] = _implementation
