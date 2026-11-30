"""Compatibility import for vectorprobe.planning.planner."""

import sys

from .planning import planner as _implementation

sys.modules[__name__] = _implementation
