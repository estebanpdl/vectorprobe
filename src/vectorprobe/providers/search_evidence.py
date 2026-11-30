"""Compatibility import for vectorprobe.evidence.search_evidence."""

import sys

from ..evidence import search_evidence as _implementation

sys.modules[__name__] = _implementation
