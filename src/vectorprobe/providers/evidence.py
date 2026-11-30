"""Compatibility import for vectorprobe.evidence.evidence."""

import sys

from ..evidence import evidence as _implementation

sys.modules[__name__] = _implementation
