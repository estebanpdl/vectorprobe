"""Compatibility import for vectorprobe.accounting.gateway_search_prices."""

import sys

from .accounting import gateway_search_prices as _implementation

sys.modules[__name__] = _implementation
