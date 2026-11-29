"""Deny socket operations from the test process and console subprocesses."""

from contextlib import contextmanager
from contextvars import ContextVar
import atexit
import os
from pathlib import Path
import socket
import sys
import tempfile

if __name__ == "sitecustomize":
    # A guard loaded at interpreter startup must share the test's loopback scope.
    sys.modules.setdefault("tests.network_guard.sitecustomize", sys.modules[__name__])
_loopback = ContextVar("loopback_tcp_test", default=False)


@contextmanager
def loopback_tcp():
    token = _loopback.set(True)
    try:
        yield
    finally:
        _loopback.reset(token)


def _deny_socket(event, arguments):
    # platform.uname() reads the local hostname while SDK dependencies import.
    if not event.startswith("socket.") or event == "socket.gethostname":
        return
    if _loopback.get():
        # Asyncio's private wakeup pair uses local stream sockets on POSIX.
        if (event == "socket.__new__" and arguments[2] == socket.SOCK_STREAM
                and arguments[1] in (socket.AF_INET, getattr(socket, "AF_UNIX", None))):
            return
        if event == "socket.getaddrinfo" and arguments[0] == "127.0.0.1":
            return
        if event in ("socket.bind", "socket.connect") and arguments[1][0] == "127.0.0.1":
            return
    raise AssertionError(f"network disabled during offline tests: {event}")


sys.addaudithook(_deny_socket)

# A console child shares the lifetime of the test process that created the
# scratch directory. Never adopt an ambient credential home, even in a child.
os.environ["VECTORPROBE_HOME"] = "offline-tests-require-an-absolute-temporary-home"
scratch_parent = Path(os.environ.get("VECTORPROBE_TEST_TMPDIR", Path(__file__).resolve().parents[3])).resolve()
scratch = Path(os.environ.get("_VECTORPROBE_TEST_SESSION", ""))
if scratch.parent != scratch_parent or not scratch.name.startswith(".vectorprobe-tests-") or not scratch.is_dir():
    _temporary = tempfile.TemporaryDirectory(prefix=".vectorprobe-tests-", dir=scratch_parent)
    atexit.register(_temporary.cleanup)
    scratch = Path(_temporary.name)
    os.environ["_VECTORPROBE_TEST_SESSION"] = str(scratch)
tempfile.tempdir = str(scratch)
for name in ("TMPDIR", "TEMP", "TMP"):
    os.environ[name] = str(scratch)
os.environ["VECTORPROBE_HOME"] = str(scratch / "credentials")
