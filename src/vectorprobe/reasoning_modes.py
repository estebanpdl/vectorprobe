"""Compatibility import for vectorprobe.model_metadata.reasoning_modes."""

import sys

from .model_metadata import reasoning_modes as _implementation

sys.modules[__name__] = _implementation
