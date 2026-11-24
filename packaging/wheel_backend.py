"""Build this pure-Python distribution using only the standard library."""

import base64
import csv
import hashlib
import io
import tarfile
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
DIST = f"{PROJECT['name']}-{PROJECT['version']}"
INFO = f"{DIST}.dist-info"


def _metadata() -> bytes:
    return (
        f"Metadata-Version: 2.1\nName: {PROJECT['name']}\nVersion: {PROJECT['version']}\n"
        f"Summary: {PROJECT['description']}\nRequires-Python: {PROJECT['requires-python']}\n\n"
    ).encode("utf-8")


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = f"{DIST}-py3-none-any.whl"
    source = ROOT / "src"
    files = {p.relative_to(source).as_posix(): p.read_bytes() for p in sorted(source.rglob("*.py"))}
    files[f"{INFO}/METADATA"] = _metadata()
    files[f"{INFO}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: vectorprobe\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    scripts = "".join(f"{key} = {value}\n" for key, value in PROJECT["scripts"].items())
    files[f"{INFO}/entry_points.txt"] = ("[console_scripts]\n" + scripts).encode("utf-8")
    manifest = io.StringIO(newline="")
    rows = csv.writer(manifest, lineterminator="\n")
    for path, data in files.items():
        checksum = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        rows.writerow([path, "sha256=" + checksum, len(data)])
    record = f"{INFO}/RECORD"
    rows.writerow([record, "", ""])
    files[record] = manifest.getvalue().encode("utf-8")
    with ZipFile(Path(wheel_directory) / name, "w", compression=ZIP_DEFLATED) as wheel:
        for path, data in files.items():
            wheel.writestr(path, data)
    return name


def build_sdist(sdist_directory, config_settings=None):
    name = f"{DIST}.tar.gz"
    files = [ROOT / "pyproject.toml", ROOT / "README.md", Path(__file__)]
    for folder, pattern in (("src", "*.py"), ("tests", "*.py"), ("examples", "*.toml")):
        files.extend(sorted((ROOT / folder).rglob(pattern)))
    with tarfile.open(Path(sdist_directory) / name, "w:gz") as archive:
        for path in files:
            archive.add(path, arcname=f"{DIST}/{path.relative_to(ROOT).as_posix()}")
        metadata = _metadata()
        info = tarfile.TarInfo(f"{DIST}/PKG-INFO")
        info.size = len(metadata)
        archive.addfile(info, io.BytesIO(metadata))
    return name
