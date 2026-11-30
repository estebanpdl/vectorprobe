"""Compatibility import for vectorprobe.configuration.schema."""

import sys

from .configuration import schema as _implementation

sys.modules[__name__] = _implementation
