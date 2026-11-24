"""Deny socket operations from the test process and console subprocesses."""

import sys


def _deny_socket(event, arguments):
    if event.startswith("socket."):
        raise AssertionError(f"network disabled during offline tests: {event}")


sys.addaudithook(_deny_socket)
