"""Launch the optional study reader in the current Python environment."""

from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys

from ..configuration.schema import StudyError
from .streamlit_app import APP_DIR


def launch(study: Path) -> int:
    if find_spec("streamlit") is None:
        raise StudyError('Install the app extra with python -m pip install "vectorprobe[app]".')
    study = study.resolve()
    if not study.is_dir():
        raise StudyError(f"Study folder does not exist: {study}")
    command = [sys.executable, "-m", "streamlit", "run", str(APP_DIR / "reader.py"),
               "--server.address=127.0.0.1", "--", str(study)]
    return subprocess.run(command, cwd=APP_DIR, check=False).returncode
