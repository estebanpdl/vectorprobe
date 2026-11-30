"""Serialized, protected credential mutations with explicit recovery states."""

from contextlib import contextmanager
import errno
import json
import os
import sys
import time
import uuid

from . import protection
from ..configuration.settings import ENDPOINTS
from .schema import AuthError, MAX_BYTES, unique_object, validate_store, validate_value


class CredentialStore:
    def __init__(self, *, lock_timeout=3.0):
        self.lock_timeout = lock_timeout

    def read(self):
        return self._read_home(protection.home_path())

    def _read_home(self, home):
        try:
            if protection.inspect_path(home) is None:
                return {"version": 1}
            protection.check_private(home, directory=True)
            target = home / "credentials.json"
            if protection.inspect_path(target) is None:
                return {"version": 1}
            fd = protection.open_private(target)
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise AuthError("Credential store exceeds size limit")
            return validate_store(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object))
        except AuthError:
            raise
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise AuthError("Credential store cannot be read or is corrupt") from None

    @contextmanager
    def _locked(self, home):
        protection.ensure_home(home)
        path = home / ".credentials.lock"
        try:
            fd = protection.open_private(path, create=True, writable=True)
        except FileExistsError:
            fd = protection.open_private(path, writable=True)
        acquired = False
        try:
            deadline = time.monotonic() + self.lock_timeout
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
                        raise AuthError("Credential store is busy; retry later") from None
                    time.sleep(min(0.025, max(0, deadline - time.monotonic())))
            protection.check_private(home, directory=True)
            protection.check_private(path, fd=fd)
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

    def _replace(self, home, data):
        target = home / "credentials.json"
        stage = home / (".credentials-" + uuid.uuid4().hex + ".tmp")
        applied = False
        created = False
        try:
            fd = protection.open_private(stage, create=True, writable=True)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(validate_store(data), ensure_ascii=False).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            protection.check_private(home, directory=True)
            protection.check_private(stage)
            if protection.inspect_path(target) is not None:
                protection.check_private(target)
            os.replace(stage, target)
            applied = True
            protection.check_private(target)
            protection.sync_directory(home)
        except BaseException:
            if applied:
                raise AuthError("Credential change applied; durability or protection verification failed") from None
            try:
                if created and protection.inspect_path(stage) is not None:
                    stage.unlink()
            except (AuthError, OSError):
                raise AuthError("Credential change not applied; staging cleanup failed") from None
            raise AuthError("Credential change not applied; previous store preserved") from None

    def update(self, provider, value):
        if provider not in ENDPOINTS:
            raise AuthError("Unknown credential provider")
        if value is not None:
            validate_value(value)
        applied = False
        try:
            home = protection.home_path()
            if value is None and protection.inspect_path(home) is None:
                return "absent"
            with self._locked(home):
                data = self._read_home(home)
                if value is None:
                    if provider not in data:
                        return "absent"
                    del data[provider]
                else:
                    data[provider] = value
                self._replace(home, data)
                applied = True
            return "removed" if value is None else "saved"
        except AuthError:
            raise
        except (KeyboardInterrupt, EOFError):
            if applied:
                raise AuthError("Credential change applied; interrupted during cleanup") from None
            raise AuthError("Credential operation cancelled; no change applied") from None
        except Exception:
            if applied:
                raise AuthError("Credential change applied; durability or cleanup failed") from None
            raise AuthError("Credential operation failed; no change applied") from None
