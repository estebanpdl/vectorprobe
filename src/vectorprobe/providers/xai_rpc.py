"""Compatibility import for vectorprobe.providers.xai.rpc."""

import sys

from .xai import rpc as _implementation

sys.modules[__name__] = _implementation
