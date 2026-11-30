"""Check compatibility imports without adding the checkout to the installed interpreter."""

from importlib import import_module
from pathlib import Path
import sys


MODULE_ALIASES = (
    ("vectorprobe.exports", "vectorprobe.reporting.exports"),
    ("vectorprobe.export_schema", "vectorprobe.reporting.export_schema"),
    ("vectorprobe.export_sources", "vectorprobe.reporting.export_sources"),
    ("vectorprobe.export_xlsx", "vectorprobe.reporting.export_xlsx"),
)


if __name__ == "__main__":
    package_root = Path(sys.argv[1]).resolve()
    for old_path, new_path in MODULE_ALIASES:
        old = import_module(old_path)
        new = import_module(new_path)
        assert old is new, (old_path, new_path)
        assert Path(new.__file__).resolve().is_relative_to(package_root), new.__file__
