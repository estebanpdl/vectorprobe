"""Private credential filesystem operations; errors contain no user data."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import sys
import time

from .schema import AuthError


def home_path():
    override = os.environ.get("VECTORPROBE_HOME")
    if override is not None:
        if not override or override != override.strip() or not Path(override).is_absolute():
            raise AuthError("Credential home override must be absolute and nonempty")
        path = Path(override)
    else:
        path = Path.home() / ".vectorprobe"
    return local_path(path)


def local_path(path):
    path = Path(path)
    # Refuse traversal/ADS aliases instead of normalizing them past link checks.
    if not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts:
        raise AuthError("Credential home path is invalid")
    if os.name == "nt" and (path.drive.startswith("\\\\") or any(
            ":" in part or part.endswith((".", " "))
            for part in path.parts[1:])):
        raise AuthError("Expected a direct local path")
    if os.name == "nt":
        reserved = getattr(os.path, "isreserved", None)
        for part in path.parts[1:]:
            if reserved(part) if reserved else Path(part).is_reserved():
                raise AuthError("Reserved Windows path")
    return path


def inspect_path(path):
    """Check ancestors from the root before lstat can traverse any of them."""
    path = Path(os.path.abspath(path))
    try:
        for current in (*reversed(path.parents), path):
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise AuthError("Credential path is a link or reparse point")
            if current != path and not stat.S_ISDIR(info.st_mode):
                raise AuthError("Credential parent is not a directory")
        return info
    except OSError:
        raise AuthError("Credential path cannot be inspected") from None


def check_private(path, *, directory=False, fd=None):
    info = inspect_path(path)
    if info is None:
        raise AuthError("Credential path is missing")
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or (not directory and info.st_nlink != 1):
        raise AuthError("Credential path type or link count is unsafe")
    try:
        if fd is not None:
            opened = os.fstat(fd)
            if not os.path.samestat(opened, info) or (not directory and opened.st_nlink != 1):
                raise AuthError("Credential path changed while opening")
            info = opened
        if os.name == "nt":
            from . import windows
            if fd is None:
                windows.check(path)
            else:
                import msvcrt
                windows.check_handle(msvcrt.get_osfhandle(fd))
        elif os.name == "posix":
            mode = 0o700 if directory else 0o600
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
                raise AuthError("Credential protection is insecure; explicit repair required")
        else:
            raise AuthError("Credential protection is unsupported")
    except OSError:
        raise AuthError("Credential protection cannot be verified; explicit repair required") from None


def create_private_directory(path):
    if os.name == "nt":
        from .windows import create_directory
        create_directory(path)
    elif os.name == "posix":
        os.mkdir(path, 0o700)
    else:
        raise AuthError("Private directory protection is unsupported")


def ensure_home(path):
    if inspect_path(path) is not None:
        check_private(path, directory=True)
        return
    # Missing ancestors are created privately too; existing ancestors are never chmod'd.
    missing = []
    current = path
    while inspect_path(current) is None:
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        try:
            create_private_directory(directory)
        except FileExistsError:
            pass
        except OSError:
            raise AuthError("Credential home cannot be created") from None
        check_private(directory, directory=True)


def open_private(path, *, create=False, writable=False):
    flags = os.O_RDWR if writable else os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    else:
        check_private(path)
    if create and os.name == "nt":
        inspect_path(path)
        from .windows import create_file
        fd = create_file(path, flags)
    elif os.name == "nt" and not writable:
        from .windows import open_reader
        fd = open_reader(path, flags)
    else:
        fd = os.open(path, flags, 0o600)
    try:
        check_private(path, fd=fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def private_lock(path, *, timeout=3.0, busy):
    """Serialize writers using a private lock file distinct from the data being replaced."""
    try:
        fd = open_private(path, create=True, writable=True)
    except FileExistsError:
        fd = open_private(path, writable=True)
    acquired = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise AuthError(busy) from None
                time.sleep(min(0.025, max(0, deadline - time.monotonic())))
        check_private(path.parent, directory=True)
        check_private(path, fd=fd)
        yield
    finally:
        pending_error = sys.exc_info()[0] is not None
        try:
            if acquired:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            if not pending_error:
                raise
        finally:
            os.close(fd)


def sync_directory(path):
    # Windows fsync commits the staged file; it has no portable directory fsync.
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
