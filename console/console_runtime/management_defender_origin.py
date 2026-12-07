"""One management-only Windows Defender AMSI origin. No OS configuration writes.

Registration selects one object; neither a directory scan nor a caller list can
enrol components. Native signature/file pins remain in management_system_images.
"""
import ctypes as c
from contextlib import contextmanager
from ctypes import wintypes as t
import hashlib
import json
import ntpath
from pathlib import Path, PureWindowsPath
import re
import struct
import uuid

from . import windows_installation as windows

CLSID = "{2781761E-28E0-4109-99FE-B9D127C57AFE}"
PROVIDER = "SOFTWARE\\Microsoft\\AMSI\\Providers\\" + CLSID
SERVER = "SOFTWARE\\Classes\\CLSID\\" + CLSID + "\\InprocServer32"
TRUSTED = frozenset(("S-1-5-18", "S-1-5-32-544",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"))
MAX_IMAGE = 32 * 1024 * 1024
FOLDERID_PROGRAM_DATA = "62AB5D82-FDC1-4DC3-A9DD-070D1D495D97"
FOLDERID_PROGRAM_FILES = "905E63B6-C1BF-494E-B29C-65B732D3D21A"


def fail(suffix):
    raise windows.WindowsInstallationError("MANAGEMENT_DEFENDER_" + suffix)


def check_acl(owner, aces):
    """Registry rights, not filesystem masks; never add current-user/service SIDs."""
    if owner not in TRUSTED or aces is None:
        fail("REGISTRY_OWNER_OR_DACL")
    for kind, flags, mask, sid in aces:
        if kind not in (0, 1):
            fail("REGISTRY_ACE_UNKNOWN")
        if kind != 0 or flags & 8:  # deny / inherit-only
            continue
        if sid == "S-1-3-0":  # creator-owner resolves to the checked object owner
            sid = owner
        if sid not in TRUSTED and mask & 0x500D0026:
            # GENERIC_ALL/WRITE, DELETE, WRITE_DAC/OWNER, SET_VALUE,
            # CREATE_SUB_KEY, CREATE_LINK. Reads/notify never grant mutation.
            fail("REGISTRY_WRITABLE")


def registered_path(value, common, *, expandable=False, inbox=False):
    if not isinstance(value, str) or len(value) > 32767:
        fail("REGISTRATION_PATH")
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    # COM's fixed machine registration commonly uses this placeholder. Resolve
    # only this exact leading token from Known Folder, never ExpandEnvironmentStrings.
    token = '%programfiles%\\' if inbox else '%programdata%\\'
    if expandable and value[:len(token)].lower() == token:
        value = str(PureWindowsPath(common)) + '\\' + value[len(token):]
    path, root = PureWindowsPath(value), PureWindowsPath(common)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(ch in value for ch in ('"', '%', '\x00', '/'))
            or ".." in path.parts or ":" in value[2:]):
        fail("REGISTRATION_PATH")
    if inbox:
        expected = root / "Windows Defender" / "MpOav.dll"
        if ntpath.normcase(value) != ntpath.normcase(str(expected)):
            fail("REGISTRATION_LOCATION")
        return Path(str(path))
    expected = root / "Microsoft" / "Windows Defender" / "Platform"
    if (path.parent.parent != expected or path.name.casefold() != "mpoav.dll"
            or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+-\d+", path.parent.name)):
        fail("REGISTRATION_LOCATION")
    return Path(str(path))


def _registered_location(value, *, expandable):
    if not isinstance(value, str) or len(value) > 32767:
        fail("REGISTRATION_PATH")
    raw = value[1:-1] if value.startswith('"') and value.endswith('"') else value
    inbox = raw.lower().endswith(r'\windows defender\mpoav.dll')
    folder = _known_folder(FOLDERID_PROGRAM_FILES if inbox else FOLDERID_PROGRAM_DATA)
    path = registered_path(value, folder, expandable=expandable, inbox=inbox)
    return {"path": windows.path_key(path), "known_folder": folder,
            "location_kind": "INBOX" if inbox else "PLATFORM"}


def _known_folder(folder_id):
    from .management_system_images import system_directory
    shell = c.WinDLL(str(system_directory() / "shell32.dll"), use_last_error=True)
    ole = c.WinDLL(str(system_directory() / "ole32.dll"), use_last_error=True)
    guid = (c.c_ubyte * 16).from_buffer_copy(uuid.UUID(folder_id).bytes_le)
    shell.SHGetKnownFolderPath.argtypes = [c.c_void_p, t.DWORD, t.HANDLE, c.POINTER(c.c_void_p)]
    shell.SHGetKnownFolderPath.restype = t.LONG
    ole.CoTaskMemFree.argtypes = [c.c_void_p]
    pointer = c.c_void_p()
    try:
        if shell.SHGetKnownFolderPath(c.byref(guid), 0, None, c.byref(pointer)) != 0 or not pointer.value:
            fail("KNOWN_FOLDER_UNKNOWN")
        return c.wstring_at(pointer)
    finally:
        if pointer.value:
            ole.CoTaskMemFree(pointer)


@contextmanager
def _open_key(path):
    import winreg
    adv = c.WinDLL("advapi32", use_last_error=True)
    adv.RegOpenKeyExW.argtypes = [t.HANDLE, t.LPCWSTR, t.DWORD, t.DWORD, c.POINTER(t.HANDLE)]
    adv.RegOpenKeyExW.restype = t.LONG
    handle = t.HANDLE()
    status = adv.RegOpenKeyExW(t.HANDLE(int(winreg.HKEY_LOCAL_MACHINE)), path,
        8, winreg.KEY_READ | winreg.KEY_WOW64_64KEY, c.byref(handle))  # OPEN_LINK
    if status:
        fail("REGISTRATION_UNAVAILABLE")
    key = handle.value
    try:
        try:
            _, kind = winreg.QueryValueEx(key, "SymbolicLinkValue")
        except FileNotFoundError:
            kind = None
        if kind == winreg.REG_LINK:
            fail("REGISTRY_LINK")
        yield key
    finally:
        winreg.CloseKey(key)


def _security(key):
    import win32security as s
    sd = s.GetSecurityInfo(int(key), s.SE_REGISTRY_KEY,
        s.OWNER_SECURITY_INFORMATION | s.DACL_SECURITY_INFORMATION)
    owner = s.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
    acl = sd.GetSecurityDescriptorDacl()
    aces = None if acl is None else []
    if acl is not None:
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if len(ace) != 3:
                fail("REGISTRY_ACE_UNKNOWN")
            aces.append((*ace[0], ace[1], s.ConvertSidToStringSid(ace[2])))
    check_acl(owner, aces)
    return {"owner": owner, "aces": aces}


def source_snapshot(stack):
    import winreg
    # A per-user class registration must not redirect this in-process provider.
    for suffix in ("", "\\InprocServer32"):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\CLSID\\" + CLSID + suffix,
                                 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
        except FileNotFoundError:
            continue
        else:
            key.Close()
            fail("USER_OVERRIDE")
    paths = set()
    for leaf in (PROVIDER, SERVER):
        parts = leaf.split("\\")
        paths.update("\\".join(parts[:end]) for end in range(1, len(parts) + 1))
    rows, keys = {}, {}
    for path in sorted(paths):
        key = stack.enter_context(_open_key(path))
        keys[path] = key
        rows[path] = _security(key)
        if path in (PROVIDER, SERVER):
            rows[path]["last_write"] = winreg.QueryInfoKey(key)[2]
    value, kind = winreg.QueryValueEx(keys[SERVER], None)
    threading, threading_kind = winreg.QueryValueEx(keys[SERVER], "ThreadingModel")
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or threading_kind != winreg.REG_SZ or threading != "Both":
        fail("REGISTRATION_VALUE")
    location = _registered_location(value, expandable=kind == winreg.REG_EXPAND_SZ)
    return {"registry": rows, "value": value, "value_type": kind, "threading": threading,
            **location}


class Origin:
    def __init__(self, stack, path):
        self.snapshot = source_snapshot(stack)
        if self.snapshot["path"] != windows.path_key(path):
            fail("REGISTERED_OBJECT_MISMATCH")
        self.digest = hashlib.sha256(json.dumps(self.snapshot, sort_keys=True).encode()).hexdigest()

    def check(self):
        from contextlib import ExitStack
        with ExitStack() as temporary:
            if source_snapshot(temporary) != self.snapshot:
                fail("SOURCE_CHANGED")


def pe_layout(raw):
    try:
        if not 0 < len(raw) <= MAX_IMAGE or raw[:2] != b"MZ":
            fail("PE_FORMAT")
        offset = struct.unpack_from("<I", raw, 60)[0]
        if raw[offset:offset + 4] != b"PE\0\0":
            fail("PE_FORMAT")
        machine, count = struct.unpack_from("<HH", raw, offset + 4)
        optional_size = struct.unpack_from("<H", raw, offset + 20)[0]
        opt = offset + 24
        if machine != 0x8664 or not 0 < count <= 96 or optional_size < 160 or struct.unpack_from("<H", raw, opt)[0] != 0x20b:
            fail("PE_FORMAT")
        base = struct.unpack_from("<Q", raw, opt + 24)[0]
        size, headers = struct.unpack_from("<II", raw, opt + 56)
        if not 0 < headers <= len(raw) or not headers <= size <= MAX_IMAGE:
            fail("PE_BOUNDS")
        if struct.unpack_from("<I", raw, opt + 108)[0] < 6:
            fail("PE_FORMAT")
        reloc = struct.unpack_from("<II", raw, opt + 112 + 5 * 8)
        sections = []
        for index in range(count):
            pos = opt + optional_size + 40 * index
            virtual, rva, length, start = struct.unpack_from("<IIII", raw, pos + 8)
            flags = struct.unpack_from("<I", raw, pos + 36)[0]
            if not 0 < virtual or rva < headers or rva + virtual > size or start + length > len(raw):
                fail("PE_BOUNDS")
            if any(rva < old[0] + old[1] and old[0] < rva + virtual for old in sections):
                fail("PE_OVERLAP")
            sections.append((rva, virtual, start, length, flags))
        if opt + optional_size + 40 * count > headers:
            fail("PE_BOUNDS")
        return base, size, headers, reloc, sections
    except (struct.error, IndexError, OverflowError) as exc:
        raise windows.WindowsInstallationError("MANAGEMENT_DEFENDER_PE_FORMAT") from exc


def executable_binding(raw, base, read):
    preferred, size, headers, (reloc_rva, reloc_size), sections = pe_layout(raw)
    mapped_headers = read(0, headers)
    expected_headers = bytearray(raw[:headers])
    base_offset = struct.unpack_from('<I', raw, 60)[0] + 24 + 24
    # Windows may publish the actual mapping base in the optional header.
    # Permit only that exact loader value, not arbitrary header normalization.
    if struct.unpack_from('<Q', mapped_headers, base_offset)[0] == base:
        struct.pack_into('<Q', expected_headers, base_offset, base)
    if mapped_headers != expected_headers:
        fail("MAPPED_HEADERS_MISMATCH")
    delta = base - preferred
    changes = {}
    if reloc_size:
        if reloc_size > MAX_IMAGE:
            fail("RELOCATION_BOUNDS")
        candidates = [s for s in sections if s[0] <= reloc_rva and reloc_rva + reloc_size <= s[0] + s[3]]
        if len(candidates) != 1:
            fail("RELOCATION_BOUNDS")
        section = candidates[0]
        start = section[2] + reloc_rva - section[0]
        table = raw[start:start + reloc_size]
        position = 0
        while position < len(table):
            if position + 8 > len(table):
                fail("RELOCATION_BOUNDS")
            page, length = struct.unpack_from("<II", table, position)
            if length < 8 or length % 2 or position + length > len(table):
                fail("RELOCATION_BOUNDS")
            for offset in range(position + 8, position + length, 2):
                value = struct.unpack_from("<H", table, offset)[0]
                kind, rva = value >> 12, page + (value & 4095)
                if kind:
                    if rva in changes or rva >= size or len(changes) >= 262144:
                        fail("RELOCATION_BOUNDS")
                    changes[rva] = kind
            position += length
    digest, count = hashlib.sha256(), 0
    for rva, virtual, start, length, flags in sections:
        if not flags & 0x20000000:
            continue
        if flags & 0x80000000:
            fail("WRITABLE_EXECUTABLE_SECTION")
        expected = bytearray(raw[start:start + min(length, virtual)])
        expected.extend(bytes(virtual - len(expected)))
        for address, kind in changes.items():
            if rva <= address < rva + virtual:
                if kind != 10 or address + 8 > rva + virtual:
                    fail("EXECUTABLE_RELOCATION_UNSUPPORTED")
                offset = address - rva
                old = struct.unpack_from("<Q", expected, offset)[0]
                struct.pack_into("<Q", expected, offset, (old + delta) & ((1 << 64) - 1))
        if read(rva, virtual) != expected:
            fail("MAPPED_CODE_MISMATCH")
        digest.update(expected)
        count += 1
    if not count:
        fail("EXECUTABLE_SECTION_MISSING")
    return {"executable_sections": count, "mapped_code_sha256": digest.hexdigest(), "image_size": size}


class Mapping:
    """Pin an already-loaded module; do not load or unload a rejected component."""
    def __init__(self, stack, path):
        kernel = self.kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.GetModuleHandleExW.argtypes = [t.DWORD, t.LPCWSTR, c.POINTER(t.HMODULE)]
        kernel.FreeLibrary.argtypes = [t.HMODULE]
        kernel.K32GetMappedFileNameW.argtypes = [t.HANDLE, c.c_void_p, t.LPWSTR, t.DWORD]
        kernel.QueryDosDeviceW.argtypes = [t.LPCWSTR, t.LPWSTR, t.DWORD]
        kernel.ReadProcessMemory.argtypes = [t.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t)]
        module = t.HMODULE()
        if not kernel.GetModuleHandleExW(0, str(path), c.byref(module)):
            fail("LOADED_MODULE_UNKNOWN")
        stack.callback(kernel.FreeLibrary, module)
        self.base = module.value
        mapped, device = c.create_unicode_buffer(32768), c.create_unicode_buffer(32768)
        count = kernel.K32GetMappedFileNameW(t.HANDLE(-1), module, mapped, len(mapped))
        if not 0 < count < len(mapped) or not kernel.QueryDosDeviceW(path.drive, device, len(device)):
            fail("MAPPED_PATH_UNKNOWN")
        expected = device.value + str(path)[2:]
        if mapped.value.casefold() != expected.casefold():
            fail("MAPPED_PATH_MISMATCH")

    def read(self, rva, size):
        if not 0 <= rva < MAX_IMAGE or not 0 < size <= MAX_IMAGE - rva:
            fail("MAPPED_READ_BOUNDS")
        buffer, count = (c.c_ubyte * size)(), c.c_size_t()
        if not self.kernel.ReadProcessMemory(t.HANDLE(-1), self.base + rva, buffer, size, c.byref(count)) or count.value != size:
            fail("MAPPED_READ_UNKNOWN")
        return bytes(buffer)

    def check(self, raw):
        return executable_binding(raw, self.base, self.read)
