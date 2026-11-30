"""Compatibility import for vectorprobe.configuration.study."""

import sys

from .configuration import study as _implementation

sys.modules[__name__] = _implementation
