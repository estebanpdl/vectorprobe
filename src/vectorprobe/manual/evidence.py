"""Snapshot declared local evidence and verify retained bytes by SHA-256."""

from hashlib import file_digest, sha256
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
from tempfile import NamedTemporaryFile

from ..configuration.schema import StudyError
from .records import SHA256


STAGING_PREFIX = ".manual-intake-"


def _direct_path(path: Path):
    # Check each component before descending through it, including a Windows
    # junction at the evidence root. resolve() alone would follow that junction.
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise StudyError("links and reparse points are prohibited in evidence paths")
    return info


def require_outside_git(path: Path) -> None:
    if any((parent / ".git").exists() for parent in (path, *path.parents)):
        raise StudyError(f"keep manual collection files outside the Git repository: {path}")


def restricted_directory(path: Path, *, create: bool = False) -> Path:
    path = path.absolute()
    try:
        info = _direct_path(path)
    except FileNotFoundError:
        if not create:
            raise
        require_outside_git(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        info = _direct_path(path)
    if not stat.S_ISDIR(info.st_mode):
        raise StudyError("expected an existing restricted evidence directory")
    require_outside_git(path)
    return path


def _reserved(part):
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def evidence_path(root: Path, reference: str) -> tuple[Path, str]:
    parts = reference.replace("\\", "/").split("/")
    if (len(parts) < 2 or parts[0] != "ev" or
            any(p in {"", ".", ".."} or p.lower().startswith(STAGING_PREFIX)
                or p.endswith((".", " ")) or _reserved(p)
                or any(c in '<>:"|?*' or ord(c) < 32 for c in p) for p in parts)):
        raise StudyError("use a declared file under ev/ without traversal, drives, staging or reserved names")
    return root.joinpath(*parts[1:]), "/".join(parts)


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_file(path, target=None):
    info = _direct_path(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StudyError("expected a regular, singly linked evidence file")
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if _signature(opened) != _signature(info):
            raise StudyError("evidence changed while opening it")
        if target is None:
            digest = file_digest(source, "sha256")
        else:
            digest = sha256()
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                target.write(chunk)
        after = os.fstat(source.fileno())
    current = _direct_path(path)
    # On Windows path-stat and handle-stat can give different meanings to ctime.
    if (_signature(info) != _signature(after) or _signature(info) != _signature(current)
            or opened.st_ctime_ns != after.st_ctime_ns or info.st_ctime_ns != current.st_ctime_ns):
        raise StudyError("evidence changed during import")
    return digest.hexdigest()


def copy_evidence(root: Path, entry: dict, stage: Path) -> dict:
    path, relative = evidence_path(root, entry["path"])
    folder = stage / "evidence"
    folder.mkdir(mode=0o700, exist_ok=True)
    output = NamedTemporaryFile(dir=folder, prefix=".copy-", delete=False)
    temporary = Path(output.name)
    try:
        with output:
            digest = _read_file(path, output)
            if entry.get("sha256", digest) != digest:
                raise StudyError(f"{relative}: SHA-256 differs from the declared digest")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(folder / digest)
    finally:
        temporary.unlink(missing_ok=True)
    return {"path": relative, "sha256": digest, "stored_path": f"evidence/{digest}"}


def verify_original(root: Path, pointer: dict) -> None:
    path, _ = evidence_path(root, pointer["path"])
    if _read_file(path) != pointer["sha256"]:
        raise StudyError(f"{pointer['path']}: evidence changed during import")


def evidence_availability(directory: Path, pointer: dict) -> str:
    """Retain a missing file's pointer and distinguish it from an altered copy."""
    digest = pointer["sha256"]
    if not SHA256.fullmatch(digest) or pointer["stored_path"] != f"evidence/{digest}":
        raise StudyError("invalid retained evidence pointer")
    try:
        actual = _read_file(directory / "evidence" / digest)
    except FileNotFoundError:
        return "unavailable"
    if actual != digest:
        raise StudyError(f"{pointer['path']}: retained evidence SHA-256 mismatch")
    return "available"
