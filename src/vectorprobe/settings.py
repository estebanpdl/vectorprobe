"""Compatibility import for vectorprobe.configuration.settings."""

import sys

from .configuration import settings as _implementation

sys.modules[__name__] = _implementation
