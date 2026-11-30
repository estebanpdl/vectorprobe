"""Compatibility import for vectorprobe.evidence.route_evidence."""

import sys

from ..evidence import route_evidence as _implementation

sys.modules[__name__] = _implementation
