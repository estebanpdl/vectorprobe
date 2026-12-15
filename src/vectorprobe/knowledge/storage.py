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


def _discard(path, opened):
    current = protection.inspect_path(path)
    if current is not None and os.path.samestat(opened, current):
        path.unlink()


def write_new(path, raw):
    fd = protection.open_private(path, create=True, writable=True)
    opened = None
    try:
        with os.fdopen(fd, "wb") as stream:
            opened = os.fstat(fd)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        protection.check_private(path)
        protection.sync_directory(path.parent)
        return opened
    except BaseException:
        if opened is not None:
            _discard(path, opened)
        raise


def _replace(staged, path):
    try:
        os.replace(staged, path)
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32):
            raise
        from ..auth.windows import replace_open_file

        protection.check_private(staged)
        protection.check_private(path)
        replace_open_file(staged, path)


def replace_private(path, raw, *, snapshot=None):
    """Publish a durable file, optionally paired with a new immutable snapshot."""
    staged = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        write_new(staged, raw)
        protection.check_private(path.parent, directory=True)
        if protection.inspect_path(path) is not None:
            protection.check_private(path)
        if snapshot is not None:
            created = write_new(*snapshot)
        try:
            _replace(staged, path)
        except (OSError, ValueError):
            # Only undo creation before the commit point. A later check or
            # directory sync can fail after readers already selected the file.
            if snapshot is not None:
                _discard(snapshot[0], created)
            raise
        protection.check_private(path)
        protection.sync_directory(path.parent)
    finally:
        if protection.inspect_path(staged) is not None:
            staged.unlink()
