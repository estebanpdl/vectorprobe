"""Check console streams before prompting for interactive input."""

import os


def is_terminal(stream):
    if stream is None or not stream.isatty():
        return False
    return os.name != "nt" or _windows_console(stream)


def _windows_console(stream):
    # NUL also reports isatty() on Windows, but cannot show or answer a prompt.
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    mode = wintypes.DWORD()
    return bool(kernel.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
