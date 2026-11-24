"""Interactive local credential management and noninteractive resolution."""

import getpass
import os
import sys
import warnings

from .schema import AuthError, Credential, ENVIRONMENT, validate_value
from .store import CredentialStore


def resolve(provider: str) -> Credential:
    name = ENVIRONMENT[provider]
    if name in os.environ:
        return Credential("environment", validate_value(os.environ[name]))
    value = CredentialStore().read().get(provider)
    return Credential("store", value) if value is not None else Credential("missing")


def _terminal():
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        mode = wintypes.DWORD()
        return bool(kernel.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    return True


def manage(action: str, provider: str) -> None:
    if action == "status":
        print(f"{provider}: {resolve(provider).source}")
        return
    store = CredentialStore()
    if action == "remove":
        print(f"{provider}: {store.update(provider, None)}")
        return
    if not _terminal():
        raise AuthError("A masked terminal prompt is required")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(f"{provider} API key: ")
    except (EOFError, KeyboardInterrupt, OSError, getpass.GetPassWarning):
        raise AuthError("Masked credential input was cancelled or unavailable") from None
    print(f"{provider}: {store.update(provider, validate_value(value))}")
