"""Windows x64 management-only image admission. No caller-selected profiles.

OS images are outside the application manifest. Names select a bounded purpose;
native final path, pinned identity, PE architecture and Windows trust must also
agree. This post-load census authorizes an operation, not past code execution.
"""
from contextlib import ExitStack
import ctypes as c
from ctypes import wintypes as t
import hashlib
from pathlib import Path
import struct
import sys
import uuid

from . import windows_installation as windows
from . import artifact_verification as artifacts

VERSION = "EMH_HANDOFF_WINDOWS_X64_IMAGES_V3"
# Product-maintained purposes, not generated from the current process census.
GROUPS = {
    # Native Windows application-compatibility helper observed before EMH
    # imports in the supported x64 launcher. This does NOT admit shim engines,
    # custom SDB payloads, other AppCompat modules or caller-selected profiles.
    "windows_host_compatibility": "apphelp",
    "python_win32_core": "ntdll kernel32 kernelbase ucrtbase vcruntime140 vcruntime140_1 msvcrt msvcp_win advapi32 sechost bcrypt bcryptprimitives version user32 win32u gdi32 gdi32full imm32 shell32 shlwapi kernel.appcore userenv profapi powrprof setupapi cfgmgr32 ntmarta wintypes",
    "scheduler_com": "ole32 oleaut32 combase clbcatq taskschd oleacc urlmon iertutil windows.storage uxtheme sxs rpcrt4",
    "host_network_security_observation": "ws2_32 iphlpapi mswsock secur32 sspicli ntdsapi netapi32 logoncli netutils srvcli sfc sfc_os",
    "wmi_process_observation": "xmllite shcore wbemcomn amsi",
    "windows_signature_verification": "wintrust crypt32 cryptbase cryptsp msasn1 rsaenh ncrypt ntasn1 cryptnet imagehlp winhttp dnsapi nsi winmm gpapi winnsi",
}
DEPENDENCIES = {name + ".dll": purpose for purpose, names in GROUPS.items()
                for name in names.split()}
WBEM = frozenset(name + ".dll" for name in "wbemdisp wbemprox wmiutils wbemsvc fastprox".split())
DEPENDENCIES.update({name: "wmi_process_observation" for name in WBEM})


def fail(code):
    raise windows.WindowsInstallationError(code)


def exception_chain(exc):
    """Bounded codes/types only: exception messages can contain private inputs."""
    rows, seen = [], set()
    while exc is not None and id(exc) not in seen and len(rows) < 8:
        seen.add(id(exc))
        rows.append({"type": type(exc).__name__, "code": getattr(exc, "code", None)})
        exc = exc.__cause__ or exc.__context__
    return rows


class AdmissionError(windows.WindowsInstallationError):
    def __init__(self, code, report):
        super().__init__(code)
        self.management_admission = report


def system_directory():
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = [t.LPWSTR, t.UINT]
    buffer = c.create_unicode_buffer(32768)
    count = kernel.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < count < len(buffer):
        fail("MANAGEMENT_SYSTEM_DIRECTORY_UNKNOWN")
    kernel.IsWow64Process2.argtypes = [t.HANDLE, c.POINTER(t.WORD), c.POINTER(t.WORD)]
    process, native = t.WORD(), t.WORD()
    if (not kernel.IsWow64Process2(t.HANDLE(-1), c.byref(process), c.byref(native))
            or process.value != 0 or native.value != 0x8664 or c.sizeof(c.c_void_p) != 8):
        fail("MANAGEMENT_SYSTEM_ARCHITECTURE_UNSUPPORTED")
    return Path(buffer.value)


def loaded_images():
    import win32api
    import win32process
    try:
        handle = win32api.GetCurrentProcess()
        return tuple(Path(win32process.GetModuleFileNameEx(handle, image))
                     for image in win32process.EnumProcessModules(handle))
    except Exception as exc:
        raise windows.WindowsInstallationError("MANAGEMENT_IMAGE_CENSUS_UNKNOWN") from exc


def pe_machine(raw):
    try:
        offset = struct.unpack_from("<I", raw, 0x3c)[0]
        if raw[:2] != b"MZ" or raw[offset:offset + 4] != b"PE\0\0":
            fail("MANAGEMENT_IMAGE_FORMAT_INVALID")
        return struct.unpack_from("<H", raw, offset + 4)[0]
    except (struct.error, IndexError) as exc:
        raise windows.WindowsInstallationError("MANAGEMENT_IMAGE_FORMAT_INVALID") from exc


class GUID(c.Structure):
    _fields_ = [("bytes", c.c_ubyte * 16)]
    def __init__(self, value):
        super().__init__((c.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


class FileInfo(c.Structure):
    _fields_ = [("size", t.DWORD), ("path", t.LPCWSTR), ("handle", t.HANDLE), ("subject", c.c_void_p)]


class CatalogInfo(c.Structure):
    _fields_ = [("size", t.DWORD), ("version", t.DWORD), ("catalog", t.LPCWSTR),
                ("tag", t.LPCWSTR), ("path", t.LPCWSTR), ("handle", t.HANDLE),
                ("hash", c.c_void_p), ("hash_size", t.DWORD),
                ("context", c.c_void_p), ("admin", t.HANDLE)]


class TrustData(c.Structure):
    _fields_ = [("size", t.DWORD), ("callback", c.c_void_p), ("sip", c.c_void_p),
                ("ui", t.DWORD), ("revocation", t.DWORD), ("choice", t.DWORD),
                ("info", c.c_void_p), ("action", t.DWORD), ("state", t.HANDLE),
                ("url", t.LPCWSTR), ("flags", t.DWORD), ("context", t.DWORD),
                ("settings", c.c_void_p)]


class ProviderCert(c.Structure):
    _fields_ = [("size", t.DWORD), ("cert", c.c_void_p)]


class ProviderSigner(c.Structure):
    _fields_ = [("size", t.DWORD), ("time", t.FILETIME), ("count", t.DWORD),
                ("certs", c.POINTER(ProviderCert))]


class CertContext(c.Structure):
    _fields_ = [("encoding", t.DWORD), ("encoded", c.c_void_p), ("length", t.DWORD)]


class WindowsTrust:
    """Native Authenticode verification, with catalog fallback on the same handle."""
    def __init__(self):
        root = system_directory()
        # Absolute system loads retain ctypes' restricted dependent-DLL search.
        self.dll = c.WinDLL(str(root / "wintrust.dll"), use_last_error=True)
        self.crypt = c.WinDLL(str(root / "crypt32.dll"), use_last_error=True)
        self.dll.WinVerifyTrust.argtypes = [t.HANDLE, c.POINTER(GUID), c.POINTER(TrustData)]
        self.dll.WinVerifyTrust.restype = t.LONG
        self.dll.WTHelperProvDataFromStateData.argtypes = [t.HANDLE]
        self.dll.WTHelperProvDataFromStateData.restype = c.c_void_p
        self.dll.WTHelperGetProvSignerFromChain.argtypes = [c.c_void_p, t.DWORD, t.BOOL, t.DWORD]
        self.dll.WTHelperGetProvSignerFromChain.restype = c.POINTER(ProviderSigner)
        self.crypt.CertGetNameStringW.argtypes = [c.c_void_p, t.DWORD, t.DWORD, c.c_void_p, t.LPWSTR, t.DWORD]
        self.dll.CryptCATAdminAcquireContext2.argtypes = [c.POINTER(t.HANDLE), c.c_void_p, t.LPCWSTR, c.c_void_p, t.DWORD]
        self.dll.CryptCATAdminCalcHashFromFileHandle2.argtypes = [t.HANDLE, t.HANDLE, c.POINTER(t.DWORD), c.c_void_p, t.DWORD]
        self.dll.CryptCATAdminEnumCatalogFromHash.argtypes = [t.HANDLE, c.c_void_p, t.DWORD, t.DWORD, c.POINTER(t.HANDLE)]
        self.dll.CryptCATAdminEnumCatalogFromHash.restype = t.HANDLE
        self.dll.CryptCATCatalogInfoFromContext.argtypes = [t.HANDLE, c.c_void_p, t.DWORD]
        self.dll.CryptCATAdminReleaseCatalogContext.argtypes = [t.HANDLE, t.HANDLE, t.DWORD]
        self.dll.CryptCATAdminReleaseContext.argtypes = [t.HANDLE, t.DWORD]

    def _verify(self, info, choice):
        action = GUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee")
        data = TrustData(size=c.sizeof(TrustData), ui=2, choice=choice,
                         info=c.addressof(info), action=1)
        try:
            status = self.dll.WinVerifyTrust(t.HANDLE(-1), c.byref(action), c.byref(data))
            if status != 0:  # LONG, not HRESULT: only exact zero grants trust.
                return status, None
            provider = self.dll.WTHelperProvDataFromStateData(data.state)
            signer = self.dll.WTHelperGetProvSignerFromChain(provider, 0, False, 0) if provider else None
            if not signer or signer.contents.count < 1:
                fail("MANAGEMENT_SIGNER_UNKNOWN")
            cert = signer.contents.certs[0].cert
            def attribute(oid):
                name = c.create_unicode_buffer(1024)
                if not self.crypt.CertGetNameStringW(cert, 3, 0, c.c_char_p(oid), name, len(name)):
                    fail("MANAGEMENT_SIGNER_UNKNOWN")
                return name.value
            # Attributes come from the verified leaf certificate, never a caller label.
            if attribute(b"2.5.4.3") != "Microsoft Windows" or attribute(b"2.5.4.10") != "Microsoft Corporation":
                fail("MANAGEMENT_WINDOWS_SIGNER_REQUIRED")
            encoded = c.cast(cert, c.POINTER(CertContext)).contents
            return 0, hashlib.sha256(c.string_at(encoded.encoded, encoded.length)).hexdigest()
        finally:
            data.action = 2
            self.dll.WinVerifyTrust(t.HANDLE(-1), c.byref(action), c.byref(data))

    def verify(self, path, handle):
        info = FileInfo(c.sizeof(FileInfo), str(path), int(handle), None)
        status, signer = self._verify(info, 1)
        if status == 0:
            return {"method": "WINTRUST_FILE", "signer_certificate_sha256": signer}
        if status & 0xffffffff != 0x800b0100:  # Only absence, not a bad embedded signature, permits catalog lookup.
            fail("MANAGEMENT_SIGNATURE_REJECTED")
        return self.verify_catalog(path, handle)

    def verify_catalog(self, path, handle):
        for algorithm in ("SHA256", "SHA1"):
            admin = t.HANDLE()
            if not self.dll.CryptCATAdminAcquireContext2(c.byref(admin), None, algorithm, None, 0):
                fail("MANAGEMENT_CATALOG_UNKNOWN")
            try:
                size = t.DWORD()
                self.dll.CryptCATAdminCalcHashFromFileHandle2(admin, int(handle), c.byref(size), None, 0)
                if not 0 < size.value <= 64:
                    fail("MANAGEMENT_CATALOG_HASH_UNKNOWN")
                raw_hash = (c.c_ubyte * size.value)()
                if not self.dll.CryptCATAdminCalcHashFromFileHandle2(admin, int(handle), c.byref(size), raw_hash, 0):
                    fail("MANAGEMENT_CATALOG_HASH_UNKNOWN")
                previous = t.HANDLE()
                while True:
                    catalog = self.dll.CryptCATAdminEnumCatalogFromHash(admin, raw_hash, size, 0, c.byref(previous))
                    if not catalog:
                        break
                    previous = t.HANDLE(catalog)
                    class CatalogPath(c.Structure):
                        _fields_ = [("size", t.DWORD), ("path", t.WCHAR * 260)]
                    cat = CatalogPath(size=c.sizeof(CatalogPath))
                    if not self.dll.CryptCATCatalogInfoFromContext(catalog, c.byref(cat), 0):
                        fail("MANAGEMENT_CATALOG_UNKNOWN")
                    member = CatalogInfo(size=c.sizeof(CatalogInfo), catalog=cat.path,
                        tag=bytes(raw_hash).hex().upper(), path=str(path), handle=int(handle),
                        hash=c.addressof(raw_hash), hash_size=size.value, admin=admin)
                    status, signer = self._verify(member, 2)
                    if status == 0:
                        self.dll.CryptCATAdminReleaseCatalogContext(admin, catalog, 0)
                        return {"method": "WINTRUST_CATALOG_" + algorithm,
                                "signer_certificate_sha256": signer}
            finally:
                self.dll.CryptCATAdminReleaseContext(admin, 0)
        fail("MANAGEMENT_SIGNATURE_UNPROVEN")


def _identity(handle):
    import win32file
    info = win32file.GetFileInformationByHandle(handle)
    if info[0] & (0x10 | 0x400):
        fail("MANAGEMENT_IMAGE_TYPE_INVALID")
    final = win32file.GetFinalPathNameByHandle(handle, 0)
    if not final.startswith("\\\\?\\") or final.startswith("\\\\?\\UNC\\"):
        fail("MANAGEMENT_IMAGE_FINAL_PATH_UNKNOWN")
    return {"final_path": windows.path_key(final[4:]), "volume": info[4],
            "file_index": (info[8] << 32) | info[9], "size": (info[5] << 32) | info[6]}


class Admission:
    """Retain file/ancestry pins across the protected management operation."""
    def __init__(self, carrier, manifest_sha256=None):
        self.carrier = Path(carrier)
        self.stack = ExitStack()
        self.verified = {}
        self.defender = None
        self.system = system_directory()
        self.trust = WindowsTrust()
        self.manifest_sha256 = manifest_sha256

    def __enter__(self):
        try:
            self.check()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        self.stack.close()

    def _pin(self, path):
        name = path.name.lower()
        if name == "mpoav.dll":
            return self._pin_defender(path)
        expected = self.system / "wbem" / name if name in WBEM else self.system / name
        if name not in DEPENDENCIES or windows.path_key(path) != windows.path_key(expected):
            fail("MANAGEMENT_SYSTEM_IMAGE_NOT_ADMITTED")
        handle = self.stack.enter_context(windows.dependency_file_guard(path))
        identity = _identity(handle)
        if identity["final_path"] != windows.path_key(expected):
            fail("MANAGEMENT_IMAGE_PHYSICAL_SOURCE_MISMATCH")
        raw = path.read_bytes()  # pinned against writes/rename; WVT consumes this same object's handle
        if pe_machine(raw) != 0x8664:
            fail("MANAGEMENT_IMAGE_ARCHITECTURE_MISMATCH")
        trust = self.trust.verify(path, handle)
        if _identity(handle) != identity:
            fail("MANAGEMENT_IMAGE_IDENTITY_CHANGED")
        return {**identity, "sha256": hashlib.sha256(raw).hexdigest(), "machine": "AMD64",
                "purpose": DEPENDENCIES[name], **trust}, handle

    def _pin_defender(self, path):
        from . import management_defender_origin as defender
        if self.defender is not None:
            fail("MANAGEMENT_DEFENDER_MULTIPLE_OBJECTS")
        origin = defender.Origin(self.stack, path)
        handle = self.stack.enter_context(windows.dependency_file_guard(path))
        identity = _identity(handle)
        if identity["final_path"] != origin.snapshot["path"] or not 0 < identity["size"] <= defender.MAX_IMAGE:
            fail("MANAGEMENT_DEFENDER_PHYSICAL_SOURCE_MISMATCH")
        raw = path.read_bytes()
        if pe_machine(raw) != 0x8664:
            fail("MANAGEMENT_IMAGE_ARCHITECTURE_MISMATCH")
        trust = self.trust.verify(path, handle)
        mapping = defender.Mapping(self.stack, path)
        mapped = mapping.check(raw)
        origin.check()
        if _identity(handle) != identity:
            fail("MANAGEMENT_IMAGE_IDENTITY_CHANGED")
        self.defender = (windows.path_key(path), origin, mapping, raw)
        return {**identity, "sha256": hashlib.sha256(raw).hexdigest(), "machine": "AMD64",
                "purpose": "management_wmi_defender_amsi", "registration_sha256": origin.digest,
                **trust, **mapped}, handle

    def check(self):
        manifest = artifacts.verify_directory(self.carrier,
            manifest_sha256=self.manifest_sha256, require_application_identity=True)
        # The closure verifier rejects case-colliding members. Windows module
        # enumeration may capitalize an exact manifest member's DLL suffix.
        listed = {row["path"].casefold() for row in manifest["files"]}
        # Verification itself may load native providers. Reach a bounded fixed
        # point before admission; new unknown modules deny, never self-enrol.
        rows = {}
        for round_number in range(1, 5):
            before = loaded_images()
            if len(before) > 512:
                fail("MANAGEMENT_IMAGE_CENSUS_BOUND_EXCEEDED")
            for path in before:
                key = windows.path_key(path)
                # Unknown paths remain diagnostic hashes, never material content.
                row = {"name": path.name, "path_sha256": hashlib.sha256(key.encode()).hexdigest()}
                try:
                    if path.is_relative_to(self.carrier):
                        member = path.relative_to(self.carrier).as_posix().casefold()
                        row.update(origin="EXACT_APPLICATION_MANIFEST", member=member)
                        if member not in listed:
                            fail("MANAGEMENT_UNLISTED_APPLICATION_IMAGE")
                    else:
                        row["origin"] = "WINDOWS_SYSTEM_CANDIDATE"
                        if key not in self.verified:
                            self.verified[key] = self._pin(path)
                        elif _identity(self.verified[key][1]) != {
                                k: self.verified[key][0][k] for k in ("final_path", "volume", "file_index", "size")}:
                            fail("MANAGEMENT_IMAGE_IDENTITY_CHANGED")
                        row.update(self.verified[key][0])
                        if self.defender is not None and key == self.defender[0]:
                            _, origin, mapping, raw = self.defender
                            origin.check()
                            row.update(mapping.check(raw))
                    row["status"] = "PASS"
                except Exception as exc:
                    row.update(status="REFUSE", reason_code=getattr(exc, "code", "MANAGEMENT_IMAGE_VERIFICATION_UNKNOWN"),
                               exception_chain=exception_chain(exc))
                # A refusal cannot disappear if its image unloads during census.
                if rows.get(key, {}).get("status") != "REFUSE":
                    rows[key] = row
            after = loaded_images()
            if {windows.path_key(p) for p in before} == {windows.path_key(p) for p in after}:
                report = {"profile": VERSION, "images": list(rows.values()),
                          "rounds": round_number, "census_complete": True,
                          "process_bound": True, "reusable_authority": False}
                refused = [row for row in rows.values() if row["status"] == "REFUSE"]
                if refused:
                    report.update(status="REFUSE", refused_count=len(refused))
                    raise AdmissionError(refused[0]["reason_code"], report)
                return {**report, "status": "PASS", "refused_count": 0}
        raise AdmissionError("MANAGEMENT_IMAGE_CENSUS_UNSTABLE",
            {"profile": VERSION, "images": list(rows.values()), "census_complete": False,
             "status": "REFUSE", "reusable_authority": False})
