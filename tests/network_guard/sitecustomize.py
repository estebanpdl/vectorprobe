"""Deny socket operations from the test process and console subprocesses."""

import os
import sys

# Fail closed when a test forgot its temporary credential home.
os.environ.setdefault("VECTORPROBE_HOME", "offline-tests-require-an-absolute-temporary-home")


def _deny_socket(event, arguments):
    # platform.uname() reads the local hostname while SDK dependencies import.
    if event.startswith("socket.") and event != "socket.gethostname":
        raise AssertionError(f"network disabled during offline tests: {event}")


sys.addaudithook(_deny_socket)
