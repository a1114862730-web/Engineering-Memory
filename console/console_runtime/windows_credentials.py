"""Minimal Windows Credential Manager primitives for the local connector."""
import ctypes
import re
import sys
from ctypes import wintypes


_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_TARGET_PATTERN = re.compile(
    r"^EMH/LOCAL_CONNECTOR/[A-F0-9]{32}$")


class WindowsCredentialError(RuntimeError):
    """Fail-closed credential error whose text never includes secret data."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class _CredentialW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", wintypes.LPVOID),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _WindowsCredentialApi:
    def __init__(self):
        if sys.platform != "win32":
            raise WindowsCredentialError("WINDOWS_CREDENTIAL_MANAGER_REQUIRED")
        library = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self._read = library.CredReadW
        self._read.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CredentialW)),
        ]
        self._read.restype = wintypes.BOOL
        self._write = library.CredWriteW
        self._write.argtypes = [ctypes.POINTER(_CredentialW), wintypes.DWORD]
        self._write.restype = wintypes.BOOL
        self._delete = library.CredDeleteW
        self._delete.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ]
        self._delete.restype = wintypes.BOOL
        self._free = library.CredFree
        self._free.argtypes = [wintypes.LPVOID]

    def read(self, target):
        pointer = ctypes.POINTER(_CredentialW)()
        ctypes.set_last_error(0)
        if not self._read(
                target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == _ERROR_NOT_FOUND:
                return None
            raise WindowsCredentialError("CREDENTIAL_READ_FAILED")
        try:
            value = pointer.contents
            return ctypes.string_at(
                value.CredentialBlob, value.CredentialBlobSize)
        finally:
            self._free(pointer)

    def write(self, target, raw):
        buffer = (ctypes.c_ubyte * len(raw)).from_buffer(raw)
        record = _CredentialW()
        record.Type = _CRED_TYPE_GENERIC
        record.TargetName = target
        record.CredentialBlobSize = len(raw)
        record.CredentialBlob = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_ubyte))
        record.Persist = _CRED_PERSIST_LOCAL_MACHINE
        record.UserName = "EMH Local Connector"
        ctypes.set_last_error(0)
        if not self._write(ctypes.byref(record), 0):
            raise WindowsCredentialError("CREDENTIAL_WRITE_FAILED")

    def delete(self, target):
        ctypes.set_last_error(0)
        if self._delete(target, _CRED_TYPE_GENERIC, 0):
            return True
        error = ctypes.get_last_error()
        if error == _ERROR_NOT_FOUND:
            return False
        raise WindowsCredentialError("CREDENTIAL_DELETE_FAILED")


def _validated_target(target):
    if not isinstance(target, str) or not _TARGET_PATTERN.fullmatch(target):
        raise WindowsCredentialError("CREDENTIAL_TARGET_INVALID")
    return target


def _validated_secret(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise WindowsCredentialError("CREDENTIAL_VALUE_INVALID")
    return value


class WindowsCredentialManager:
    """Current-user Generic Credential access with injectable native calls."""

    def __init__(self, api=None):
        self._api = _WindowsCredentialApi() if api is None else api

    def read(self, target):
        target = _validated_target(target)
        raw_value = self._api.read(target)
        if raw_value is None:
            raise WindowsCredentialError("CREDENTIAL_UNAVAILABLE")
        raw = bytearray(raw_value)
        try:
            if not raw or len(raw) % 2:
                raise WindowsCredentialError("CREDENTIAL_UNAVAILABLE")
            try:
                value = raw.decode("utf-16-le")
            except UnicodeDecodeError as exc:
                raise WindowsCredentialError(
                    "CREDENTIAL_UNAVAILABLE") from exc
            try:
                return _validated_secret(value.rstrip("\x00"))
            except WindowsCredentialError as exc:
                raise WindowsCredentialError(
                    "CREDENTIAL_UNAVAILABLE") from exc
        finally:
            for index in range(len(raw)):
                raw[index] = 0

    def exists(self, target):
        try:
            value = self.read(target)
        except WindowsCredentialError as exc:
            if exc.code == "CREDENTIAL_UNAVAILABLE":
                return False
            raise
        finally:
            value = None
        return True

    def write(self, target, value, *, replace=False):
        target = _validated_target(target)
        value = _validated_secret(value)
        exists = self.exists(target)
        if exists and not replace:
            raise WindowsCredentialError("CREDENTIAL_ALREADY_EXISTS")
        if replace and not exists:
            raise WindowsCredentialError("CREDENTIAL_UNAVAILABLE")
        raw = bytearray(value.encode("utf-16-le"))
        try:
            self._api.write(target, raw)
        finally:
            for index in range(len(raw)):
                raw[index] = 0
        return {"stored": True, "replaced": exists}

    def delete(self, target):
        target = _validated_target(target)
        return {"removed": bool(self._api.delete(target))}
