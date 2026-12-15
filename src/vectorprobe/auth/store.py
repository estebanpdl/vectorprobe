"""Serialized, protected credential mutations with explicit recovery states."""

import json
import os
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
            protection.ensure_home(home)
            with protection.private_lock(home / ".credentials.lock", timeout=self.lock_timeout,
                                         busy="Credential store is busy; retry later"):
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
