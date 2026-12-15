"""Owner-only files beneath the application home. Reads never create a store."""

import os
from uuid import uuid4

from ..auth import protection


def knowledge_directory(*, create=False):
    home = protection.home_path()
    directory = home / "knowledge"
    for path in (home, directory):
        if create:
            protection.ensure_home(path)
        elif protection.inspect_path(path) is not None:
            protection.check_private(path, directory=True)
        else:
            return None
    return directory


def read_private(path):
    with os.fdopen(protection.open_private(path), "rb") as stream:
        return stream.read()


def write_new(path, raw):
    fd = protection.open_private(path, create=True, writable=True)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    protection.check_private(path)
    protection.sync_directory(path.parent)


def replace_private(path, raw):
    """Replace a small mutable file only after its contents are durable."""
    staged = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        write_new(staged, raw)
        protection.check_private(path.parent, directory=True)
        if protection.inspect_path(path) is not None:
            protection.check_private(path)
        os.replace(staged, path)
        protection.check_private(path)
        protection.sync_directory(path.parent)
    finally:
        if protection.inspect_path(staged) is not None:
            staged.unlink()
