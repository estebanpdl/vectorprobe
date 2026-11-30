"""Compatibility import for vectorprobe.accounting.reconcile."""

import sys

from .accounting import reconcile as _implementation

sys.modules[__name__] = _implementation
