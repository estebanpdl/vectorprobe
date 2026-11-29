"""Vectorprobe contract tests."""

import os
from pathlib import Path
import sys
import sysconfig

# Install the guard and disposable credential home before importing test modules.
from .network_guard import sitecustomize


ROOT = Path(__file__).resolve().parents[1]
# Console children use the same source checkout and install the hook at startup.
src = str(ROOT / "src")
sys.path.insert(0, src)
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (
    str(Path(sitecustomize.__file__).parent), src, str(ROOT), os.getenv("PYTHONPATH"),
)))
os.environ["PATH"] = sysconfig.get_path("scripts") + os.pathsep + os.environ.get("PATH", "")
