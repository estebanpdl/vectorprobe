"""Launch the optional study reader in the current Python environment."""

from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys

from ..schema import StudyError


def launch(study: Path) -> int:
    if find_spec("streamlit") is None:
        raise StudyError('Install the app extra with python -m pip install "vectorprobe[app]".')
    study = study.resolve()
    if not study.is_dir():
        raise StudyError(f"Study folder does not exist: {study}")
    app_dir = Path(__file__).resolve().parent
    command = [sys.executable, "-m", "streamlit", "run", str(app_dir / "reader.py"),
               "--server.address=127.0.0.1", "--", str(study)]
    return subprocess.run(command, cwd=app_dir, check=False).returncode
