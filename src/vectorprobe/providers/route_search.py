"""Compatibility import for vectorprobe.evidence.route_search."""

import sys

from ..evidence import route_search as _implementation

sys.modules[__name__] = _implementation
