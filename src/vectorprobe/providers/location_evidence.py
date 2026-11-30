"""Compatibility import for vectorprobe.evidence.location_evidence."""

import sys

from ..evidence import location_evidence as _implementation

sys.modules[__name__] = _implementation
