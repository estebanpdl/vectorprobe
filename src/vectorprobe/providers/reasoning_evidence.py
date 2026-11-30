"""Compatibility import for vectorprobe.evidence.reasoning_evidence."""

import sys

from ..evidence import reasoning_evidence as _implementation

sys.modules[__name__] = _implementation
