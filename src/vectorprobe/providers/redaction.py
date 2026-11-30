"""Compatibility import for vectorprobe.evidence.redaction."""

import sys

from ..evidence import redaction as _implementation

sys.modules[__name__] = _implementation
