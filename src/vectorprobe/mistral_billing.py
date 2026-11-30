"""Compatibility import for vectorprobe.accounting.mistral_billing."""

import sys

from .accounting import mistral_billing as _implementation

sys.modules[__name__] = _implementation
