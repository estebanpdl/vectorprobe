"""Compatibility import for vectorprobe.planning.request_policy."""

import sys

from .planning import request_policy as _implementation

sys.modules[__name__] = _implementation
