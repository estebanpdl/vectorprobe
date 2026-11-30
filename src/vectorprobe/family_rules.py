"""Compatibility import for vectorprobe.model_metadata.family_rules."""

import sys

from .model_metadata import family_rules as _implementation

sys.modules[__name__] = _implementation
