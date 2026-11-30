import os
from pathlib import Path
from shutil import copy2, copytree, ignore_patterns
import subprocess
import sys

from tests.network_guard import sitecustomize
from . import ROOT


def copy_project_source(source: Path) -> None:
    copytree(ROOT / "src", source / "src", ignore=ignore_patterns("__pycache__", "*.egg-info"))
    copy2(ROOT / "pyproject.toml", source)


def build_wheel(source: Path, destination: Path) -> Path:
    env = dict(os.environ, PYTHONPATH=str(Path(sitecustomize.__file__).parent),
               PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull)
    command = [sys.executable, "-m", "pip", "wheel", "--no-index", "--no-cache-dir", "--no-deps",
               "--no-build-isolation", "--wheel-dir", str(destination), str(source)]
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    wheel, = destination.glob("*.whl")
    return wheel
