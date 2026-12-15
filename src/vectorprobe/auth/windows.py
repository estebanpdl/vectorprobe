"""Windows owner/DACL protection using system APIs, loaded only on demand."""

import ctypes
from ctypes import wintypes as w
from contextlib import contextmanager
import os
import re


OWNER_DACL = 0x5


def _api():
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ptr = ctypes.c_void_p
    pp = ctypes.POINTER(ptr)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.LocalFree.argtypes = [ptr]
    kernel.LocalFree.restype = ptr
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ptr, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, ptr]
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    adv.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ptr, w.DWORD, ctypes.POINTER(w.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ptr, ctypes.POINTER(w.LPWSTR)]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, pp, ptr]
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [ptr, w.DWORD, w.DWORD,
                                                                         ctypes.POINTER(w.LPWSTR), ptr]
    adv.GetSecurityInfo.argtypes = [w.HANDLE, ctypes.c_int, w.DWORD, pp, pp, pp, pp, pp]
    adv.GetSecurityInfo.restype = w.DWORD
    return adv, kernel


def _fail():
    # Never embed a pathname, descriptor or underlying OS message.
    raise OSError("Windows credential protection failed")


def _sid_text(adv, kernel, sid):
    text = w.LPWSTR()
    if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        _fail()
    try:
        return text.value
    finally:
        kernel.LocalFree(text)


def current_user():
    adv, kernel = _api()
    token = w.HANDLE()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)):
        _fail()
    try:
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            _fail()
        return _sid_text(adv, kernel, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        kernel.CloseHandle(token)


@contextmanager
def descriptor(sddl):
    adv, kernel = _api()
    result = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(result), None):
        _fail()
    try:
        yield result
    finally:
        kernel.LocalFree(result)


def owner_sddl(directory=False):
    sid = current_user()
    inherit = "OICI" if directory else ""
    return f"O:{sid}D:P(A;{inherit};FA;;;{sid})"


def _open_existing(path, access, flags=0):
    _, kernel = _api()
    # Share read, write and delete so an atomic replacement can publish a new
    # file while the reader continues to use the old one. Never follow a link.
    handle = kernel.CreateFileW(os.fspath(path), access, 0x7, None, 3, flags | 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        _fail()
    return kernel, handle


@contextmanager
def path_handle(path):
    kernel, handle = _open_existing(path, 0x20000, 0x02000000)
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def open_reader(path, flags):
    import msvcrt

    kernel, handle = _open_existing(path, 0x80000000)
    try:
        return msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def replace_open_file(staged, target):
    """Replace a shared-open destination without invalidating existing readers."""
    name = os.fspath(target)
    length = len(name.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [("flags", w.DWORD), ("root", w.HANDLE), ("length", w.DWORD),
                    ("name", w.WCHAR * (length // 2 + 1))]

    # FileRenameInfoEx with REPLACE_IF_EXISTS and POSIX_SEMANTICS permits
    # existing handles to keep reading the old file after the name changes.
    info = RenameInfo(0x1 | 0x2, None, length, name)
    kernel, handle = _open_existing(staged, 0x10000 | 0x20000)  # DELETE | READ_CONTROL
    try:
        check_handle(handle)
        rename = kernel.SetFileInformationByHandle
        rename.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        if not rename(handle, 22, ctypes.byref(info), ctypes.sizeof(info)):
            _fail()
    finally:
        kernel.CloseHandle(handle)


def check_handle(handle):
    adv, kernel = _api()
    result, owner = ctypes.c_void_p(), ctypes.c_void_p()
    if adv.GetSecurityInfo(handle, 1, OWNER_DACL, ctypes.byref(owner), None, None, None,
                           ctypes.byref(result)):
        _fail()
    try:
        if not owner.value or _sid_text(adv, kernel, owner) != current_user():
            _fail()
        text = w.LPWSTR()
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(result, 1, 0x4,
                                                                        ctypes.byref(text), None):
            _fail()
        try:
            sddl = text.value
        finally:
            kernel.LocalFree(text)
        # Normalize the current user's SID as Windows may print a well-known alias.
        with descriptor(owner_sddl()) as reference:
            expected = w.LPWSTR()
            if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(reference, 1, 0x4,
                                                                            ctypes.byref(expected), None):
                _fail()
            try:
                user = re.findall(r"\(([^()]*)\)", expected.value)[0].split(";")[5]
            finally:
                kernel.LocalFree(expected)
        if not sddl.startswith("D:P"):
            _fail()
        aces = [entry.split(";") for entry in re.findall(r"\(([^()]*)\)", sddl)]
        if not aces or not all(len(ace) == 6 and ace[0] == "A" and ace[5] == user
                               and ace[2] == "FA" and "IO" not in ace[1] for ace in aces):
            _fail()
    finally:
        kernel.LocalFree(result)


def check(path):
    with path_handle(path) as handle:
        check_handle(handle)


def create_directory(path):
    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]

    _, kernel = _api()
    with descriptor(owner_sddl(directory=True)) as security:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), security, False)
        if not kernel.CreateDirectoryW(os.fspath(path), ctypes.byref(attributes)):
            if ctypes.get_last_error() == 183:
                raise FileExistsError("Credential directory already exists")
            _fail()


def create_file(path, flags):
    """Create with the final DACL, avoiding an inherited-permission race."""
    import msvcrt

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]

    _, kernel = _api()
    with descriptor(owner_sddl()) as security:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), security, False)
        handle = kernel.CreateFileW(os.fspath(path), 0xC0000000, 0x7, ctypes.byref(attributes),
                                    1, 0x00200080, None)
        if handle == ctypes.c_void_p(-1).value:
            if ctypes.get_last_error() in (80, 183):
                raise FileExistsError("Credential file already exists")
            _fail()
    try:
        return msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
