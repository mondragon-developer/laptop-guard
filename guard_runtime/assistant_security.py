"""Windows account-bound encryption and explicit local access permissions.

These helpers protect against other accounts, not hostile programs already running
as the same Windows user. No credential is ever passed on a command line.
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path


def _windows():
    if os.name != "nt":
        raise RuntimeError("Assistant credentials require Windows account protection")
    return (ctypes.WinDLL("advapi32", use_last_error=True),
            ctypes.WinDLL("kernel32", use_last_error=True))


def current_user_sid() -> str:
    advapi, kernel = _windows()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                           ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                             ctypes.POINTER(wintypes.LPWSTR)]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER begins with the SID pointer in SID_AND_ATTRIBUTES.
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        sid_string = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid_pointer, ctypes.byref(sid_string)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return sid_string.value
        finally:
            kernel.LocalFree(ctypes.cast(sid_string, ctypes.c_void_p))
    finally:
        kernel.CloseHandle(token)


def restrict_path(path: Path) -> None:
    """Remove inherited access; permit this account, SYSTEM and administrators."""
    path = Path(path)
    if os.name != "nt":
        # Used by explicitly injected test protectors; DPAPI itself still refuses
        # non-Windows systems, so this is never a plaintext production fallback.
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    advapi, kernel = _windows()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD)]
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    inheritance = "OICI" if path.is_dir() else ""
    sid = current_user_sid()
    descriptor = "D:P" + "".join(
        f"(A;{inheritance};FA;;;{principal})" for principal in ("SY", "BA", sid))
    pointer = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            descriptor, 1, ctypes.byref(pointer), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi.SetFileSecurityW(str(path), 0x80000004, pointer):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(pointer)


class DPAPIProtector:
    """CURRENT_USER DPAPI; UI forbidden and machine-wide decryption disabled."""

    @staticmethod
    def _transform(data: bytes, encrypt: bool) -> bytes:
        _windows()
        class Blob(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        buffer = ctypes.create_string_buffer(data)
        source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
        result = Blob()
        method = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
        method.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(Blob)]
        method.restype = wintypes.BOOL
        # 0x1 is CRYPTPROTECT_UI_FORBIDDEN. Never use LOCAL_MACHINE (0x4).
        if not method(ctypes.byref(source), None, None, None, None, 0x1,
                      ctypes.byref(result)):
            raise RuntimeError("Windows could not protect or read assistant credentials")
        try:
            return ctypes.string_at(result.data, result.size)
        finally:
            kernel.LocalFree(result.data)

    def encrypt(self, data: bytes) -> bytes:
        return self._transform(data, True)

    def decrypt(self, data: bytes) -> bytes:
        return self._transform(data, False)
