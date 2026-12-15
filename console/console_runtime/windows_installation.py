"""Windows observations and exact resource operations; no EMH business authority.

Imports are deferred so pure planning/fixture tests remain portable. A process
handle, not a PID, is the retirement target. Scheduler names are supplied by the
installation coordinator, never inferred from a listener or an executable name.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import ctypes
from ctypes import wintypes
import hashlib
import json
import ntpath
import os
from pathlib import Path
import sys
import threading
import socket
import subprocess
import xml.etree.ElementTree as ET


class WindowsInstallationError(RuntimeError):
    def __init__(self, code, *, security_side_effect=None):
        self.code = code
        self.security_side_effect = security_side_effect
        super().__init__(code)


_CACHE_INITIALIZATION = threading.RLock()
_CACHE_CONTEXT = None


def _manifested_native_relocation(native, expected, guards):
    """Accept only the declared root copy of the same RECORD-verified DLL.

    The manifest proves the relocation, not code authority: both copies must
    still equal the wheel member already verified by the caller.
    """
    from . import artifact_verification as artifacts
    root = Path(sys.executable).parent
    member = "pywin32_system32/" + expected.name
    original = "Lib/site-packages/" + member
    if (expected.name not in ("pythoncom311.dll", "pywintypes311.dll")
            or path_key(expected) != path_key(root / original)
            or path_key(native) != path_key(root / expected.name)):
        return False
    try:
        guards.enter_context(dependency_file_guard(root / "runtime-manifest.json"))
        guards.enter_context(dependency_file_guard(native))
        raw = (root / "runtime-manifest.json").read_bytes()
        manifest, files = artifacts.parse_manifest(raw, artifacts.digest_bytes(raw))
        digest = artifacts.digest_file(expected)
        size = expected.stat().st_size
        if artifacts.digest_file(native) != digest:
            return False
        for name in (original, expected.name):
            item = files.get(name, {})
            if (item.get("sha256") != digest or item.get("size") != size
                    or item.get("mode_class") != "EXECUTABLE"):
                return False
        wheels = [row for row in manifest.get("dependencies", [])
                  if row.get("normalized_name") == "pywin32"
                  and row.get("version") == "312"]
        copies = [row for row in manifest.get("dependency_member_provenance", [])
                  if row.get("materialized_member") == expected.name]
        if len(wheels) != 1 or len(copies) != 1:
            return False
        wheel, copy = wheels[0], copies[0]
        return (copy.get("dependency") == "pywin32"
                and copy.get("materialization") == "RELOCATE_EXACT_BYTES"
                and copy.get("source_member") == member
                and copy.get("source_member_sha256") == digest
                and copy.get("materialized_member_sha256") == digest
                and copy.get("wheel_filename") == wheel.get("artifact_filename")
                and artifacts.valid_digest(wheel.get("sha256"))
                and copy.get("wheel_sha256") == wheel["sha256"])
    except (OSError, ValueError, TypeError, AttributeError,
            artifacts.ArtifactVerificationError, WindowsInstallationError):
        return False


@contextmanager
def _qualified_com_carrier():
    """Bind public installed metadata, bytes, native modules and source ancestry."""
    import base64
    import importlib.metadata
    import importlib.util
    import struct
    if os.name != "nt" or sys.version_info[:2] != (3, 11) or struct.calcsize("P") != 8:
        raise WindowsInstallationError("COM_CARRIER_PLATFORM_MISMATCH")
    distribution = importlib.metadata.distribution("pywin32")
    if distribution.version != "312" or not distribution.files:
        raise WindowsInstallationError("COM_CARRIER_VERSION_MISMATCH")
    package = Path(distribution.locate_file("win32com/__init__.py"))
    spec = importlib.util.find_spec("win32com")
    if spec is None or path_key(spec.origin) != path_key(package):
        raise WindowsInstallationError("COM_SOURCE_IMPORT_CONFLICT")
    digest = hashlib.sha256()
    from contextlib import ExitStack
    with ExitStack() as guards:
        guards.enter_context(path_guard(Path(__file__).parent))
        for anchor in (Path(__file__), Path(sys.executable)):
            guards.enter_context(dependency_file_guard(anchor))
            digest.update(str(path_key(anchor)).encode("utf-8"))
            digest.update(hashlib.sha256(anchor.read_bytes()).digest())
        for member in sorted(distribution.files, key=str):
            if member.hash is None:
                continue
            path = Path(distribution.locate_file(member))
            guards.enter_context(dependency_file_guard(path))
            if member.hash.mode != "sha256":
                raise WindowsInstallationError("COM_CARRIER_HASH_ALGORITHM")
            actual = hashlib.sha256(path.read_bytes()).digest()
            encoded = base64.urlsafe_b64encode(actual).rstrip(b"=").decode("ascii")
            if encoded != member.hash.value:
                raise WindowsInstallationError("COM_CARRIER_MEMBER_CHANGED")
            digest.update(str(member).encode("utf-8") + b"\0" + actual)
        for name in ("pythoncom", "pywintypes"):
            module = sys.modules.get(name)
            if module is not None:
                native = Path(getattr(module, "__file__", ""))
                expected = Path(distribution.locate_file(
                    "pywin32_system32/" + name + "311.dll"))
                if (path_key(native) != path_key(expected)
                        and not _manifested_native_relocation(native, expected, guards)):
                    raise WindowsInstallationError("COM_NATIVE_PREIMPORT_CONFLICT")
        yield package.parent, digest.hexdigest()


def _com_registry_preflight(package):
    """Read the same three public subkey defaults used by pywin32 312."""
    import winreg
    base = r"SOFTWARE\Python\PythonCore\3.11\PythonPath\win32com"
    for name in ("Extensions", "BuildPath", "GenPath"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + "\\" + name) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except FileNotFoundError:
            continue
        if name != "Extensions" or not isinstance(value, str) or path_key(value) != path_key(package.parent / "win32comext"):
            raise WindowsInstallationError("COM_REGISTRY_PATH_CONFLICT")


@contextmanager
def _com_bootstrap_imports():
    """Reject nested code before execution while the guarded root initializes."""
    finders = tuple(sys.meta_path)

    class BootstrapGuard:
        def find_spec(self, fullname, path=None, target=None):
            if not fullname.startswith("win32com."):
                return None
            if fullname != "win32com.gen_py":
                raise WindowsInstallationError("COM_CLIENT_PREIMPORT_CONFLICT")
            # An absent gen_py lets trusted __init__ create its inert namespace.
            # Resolve existing finders only to inspect specs, never their loaders.
            for finder in finders:
                resolve = getattr(finder, "find_spec", None)
                if resolve is None:
                    raise WindowsInstallationError("COM_SOURCE_IMPORT_CONFLICT")
                try:
                    found = resolve(fullname, path, target)
                except ImportError as exc:
                    raise WindowsInstallationError("COM_SOURCE_IMPORT_CONFLICT") from exc
                if found is not None:
                    # RuntimeError is deliberate: pywin32 catches ImportError.
                    raise WindowsInstallationError("COM_EXTERNAL_GEN_PY_REJECTED")
            raise ModuleNotFoundError(name=fullname)

    guard = BootstrapGuard()
    sys.meta_path.insert(0, guard)
    try:
        yield guard
    finally:
        # Remove only our temporary guard; preserve unrelated finder ownership.
        sys.meta_path[:] = [finder for finder in sys.meta_path if finder is not guard]


def _cache_slot_budget(slot):
    """Bound generated members in one native process slot; never delete them."""
    pending = [Path(slot)]
    count = size = 0
    while pending:
        parent = pending.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                count += 1
                if count > 256:
                    raise WindowsInstallationError("COM_CACHE_SLOT_MEMBER_LIMIT")
                info = entry.stat(follow_symlinks=False)
                if info.st_file_attributes & 0x400 or info.st_nlink > 1:
                    raise WindowsInstallationError("COM_CACHE_SLOT_LINK_REJECTED")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                else:
                    size += info.st_size
                    if size > 8 * 1024 * 1024:
                        raise WindowsInstallationError("COM_CACHE_SLOT_BYTE_LIMIT")
    return {"members": count, "bytes": size}


def _management_cache_root(value):
    text = os.fspath(value)
    root = Path(text)
    if (not text or text != text.strip() or not root.is_absolute()
            or root.drive.startswith("\\\\") or ".." in root.parts
            or text.startswith("\\\\?\\") or root == Path(root.anchor)):
        raise WindowsInstallationError("COM_MANAGEMENT_ROOT_INVALID")
    # No creation of the anchor and no ACL repair. A declared unavailable root
    # must fail before any profile default or third-party COM import is used.
    if not root.is_dir():
        raise WindowsInstallationError("COM_MANAGEMENT_ROOT_UNAVAILABLE")
    with path_guard(root):
        return root


def ensure_cache_context(*, control_root=None, deployment_root=None, management_root=None):
    """Lazily bind one native process slot before any COM client import.

    No deletion or parent ACL repair. No-argument observations reuse an
    existing explicit context; an explicit different realm always fails closed.
    """
    global _CACHE_CONTEXT
    if sum(value is not None for value in (control_root, deployment_root, management_root)) > 1:
        raise WindowsInstallationError("COM_CACHE_REALM_CONFLICT")
    with _CACHE_INITIALIZATION:
        if (control_root is None and deployment_root is None and management_root is None
                and _CACHE_CONTEXT is None and "EMH_MANAGEMENT_CACHE_ROOT" in os.environ):
            management_root = os.environ["EMH_MANAGEMENT_CACHE_ROOT"]
        if management_root is not None:
            management_root = _management_cache_root(management_root)
        requested = ("control", path_key(control_root)) if control_root is not None else (
            ("deployment", path_key(deployment_root)) if deployment_root is not None else (
                ("management", path_key(management_root)) if management_root is not None else None))
        if _CACHE_CONTEXT is not None:
            if requested is not None and requested != _CACHE_CONTEXT["realm"]:
                raise WindowsInstallationError("COM_CACHE_REALM_CONFLICT")
            import win32com
            generated = sys.modules.get("win32com.gen_py")
            if (win32com.__gen_path__ != _CACHE_CONTEXT["slot"] or generated is None
                    or list(generated.__path__) != [_CACHE_CONTEXT["slot"]]):
                raise WindowsInstallationError("COM_CACHE_BINDING_CHANGED")
            with path_guard(Path(_CACHE_CONTEXT["slot"])):
                _cache_slot_budget(_CACHE_CONTEXT["slot"])
                package = Path(_CACHE_CONTEXT["source_package"])
                if (path_key(win32com.__file__) != path_key(package / "__init__.py")
                        or [path_key(p) for p in win32com.__path__] !=
                        [path_key(package), path_key(package.parent / "win32comext")]):
                    raise WindowsInstallationError("COM_SOURCE_IMPORT_CONFLICT")
            from .root_relocation import bind_native_temporary_roots
            bind_native_temporary_roots(control_root=control_root, management_root=management_root)
            return dict(_CACHE_CONTEXT)
        if any(name == "win32com" or name.startswith("win32com.") for name in sys.modules):
            raise WindowsInstallationError("COM_CLIENT_PREIMPORT_CONFLICT")
        with _qualified_com_carrier() as (package, carrier_sha):
            _com_registry_preflight(package)
            # A package-local gen_py would be imported by third-party __init__ before
            # binding. Never read it, including a dangling reparse image.
            if os.path.lexists(package / "gen_py"):
                raise WindowsInstallationError("COM_EXTERNAL_GEN_PY_REJECTED")
            if control_root is not None:
                anchor = Path(control_root)
                subtree = ("com-cache",)
            elif deployment_root is not None:
                anchor = Path(deployment_root)
                if (path_key(package.parent) != path_key(anchor / "runtime/packages")
                        or path_key(Path(sys.executable).parent) != path_key(anchor / "runtime")):
                    raise WindowsInstallationError("COM_DEPLOYMENT_CARRIER_MISMATCH")
                subtree = ("state", "com-cache")
            elif management_root is not None:
                anchor = management_root
                subtree = ("com-cache",)
            else:
                anchor = current_profile_directory()
                requested = ("management", path_key(anchor))
                subtree = (".emh-com-cache",)
            from .root_relocation import bind_native_temporary_roots
            bind_native_temporary_roots(control_root=control_root, management_root=management_root)
            with ProcessHandle(os.getpid()) as process:
                native = process.identity()
            with path_guard(anchor):
                slot = anchor
                for component in (*subtree, "pywin32-312-cp311", carrier_sha,
                                  "pid-%d-ct-%d" % (native["pid"], native["creation_time"])):
                    slot = slot / component
                    if not os.path.lexists(slot):
                        protect_new_directory(slot)
                    with path_guard(slot):
                        pass
                with path_guard(slot):
                    _cache_slot_budget(slot)
                    # Execute the already guarded package image, rather than
                    # re-resolving a finder after the source preflight.
                    import importlib.util
                    spec = importlib.util.spec_from_file_location("win32com",
                        package / "__init__.py", submodule_search_locations=[str(package)])
                    win32com = importlib.util.module_from_spec(spec)
                    if "win32com" in sys.modules:
                        raise WindowsInstallationError("COM_CLIENT_PREIMPORT_CONFLICT")
                    try:
                        with _com_bootstrap_imports():
                            sys.modules["win32com"] = win32com
                            spec.loader.exec_module(win32com)
                            _com_registry_preflight(package)
                            generated = sys.modules.get("win32com.gen_py")
                            if (sys.modules.get("win32com") is not win32com
                                    or path_key(win32com.__file__) != path_key(package / "__init__.py")
                                    or [path_key(p) for p in win32com.__path__] !=
                                    [path_key(package), path_key(package.parent / "win32comext")]
                                    or generated is None or getattr(generated, "__file__", None)
                                    or any(not key.startswith("__") for key in vars(generated))):
                                raise WindowsInstallationError("COM_SOURCE_IMPORT_CONFLICT")
                            win32com.__gen_path__ = str(slot)
                            generated.__path__ = [str(slot)]
                    except BaseException:
                        generated = getattr(win32com, "gen_py", None)
                        if (generated is not None
                                and sys.modules.get("win32com.gen_py") is generated
                                and not getattr(generated, "__file__", None)
                                and all(key.startswith("__") for key in vars(generated))):
                            del sys.modules["win32com.gen_py"]
                        if sys.modules.get("win32com") is win32com:
                            del sys.modules["win32com"]
                        raise
            _CACHE_CONTEXT = {"realm": requested, "slot": str(slot),
                              "carrier_sha256": carrier_sha, "process": native,
                              "source_package": str(package)}
            return dict(_CACHE_CONTEXT)


@contextmanager
def com_thread_scope():
    """Own one COM initialization on the calling worker, including S_FALSE.

    Initialize before importing pywin32 (whose first import can itself initialize
    a thread). Never swallow apartment conflicts or balance a failed call.
    COM objects must be created, used and released inside this scope.
    """
    if os.name != "nt":
        yield
        return
    ole = ctypes.OleDLL("ole32")
    initialize = ole.CoInitializeEx
    initialize.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    initialize.restype = ctypes.c_long
    uninitialize = ole.CoUninitialize
    uninitialize.argtypes = []
    uninitialize.restype = None
    # OleDLL raises on failing HRESULTs, including RPC_E_CHANGED_MODE.
    initialize(None, 2)  # COINIT_APARTMENTTHREADED
    try:
        yield
    finally:
        uninitialize()


class ProcessNotRunning(WindowsInstallationError):
    def __init__(self):
        super().__init__("PROCESS_NOT_RUNNING")


class ChildJob:
    """One-child best-effort containment. Never an ownership/exit oracle."""
    def __init__(self):
        self.handle = None
        self.diagnostic = None
        self.assigned = False
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel = kernel
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            self.diagnostic = "CREATE_JOB_FAILED"
            return

        class Basic(ctypes.Structure):
            _fields_ = [("ProcessTime", ctypes.c_int64), ("JobTime", ctypes.c_int64),
                ("Flags", wintypes.DWORD), ("MinWorking", ctypes.c_size_t),
                ("MaxWorking", ctypes.c_size_t), ("ActiveLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("Priority", wintypes.DWORD),
                ("Scheduling", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Basic), ("IO", ctypes.c_uint64 * 6),
                ("ProcessMemory", ctypes.c_size_t), ("JobMemory", ctypes.c_size_t),
                ("PeakProcess", ctypes.c_size_t), ("PeakJob", ctypes.c_size_t)]

        limits = Extended()
        limits.Basic.Flags = 0x2000  # KILL_ON_JOB_CLOSE: containment, not graceful retirement.
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.diagnostic = "SET_JOB_INFORMATION_FAILED"

    def assign(self, process_handle):
        if self.assigned:
            raise WindowsInstallationError("SINGLE_CHILD_JOB_ONLY")
        if self.diagnostic or not self.handle:
            return False
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process_handle)):
            self.diagnostic = "ASSIGN_JOB_FAILED"
            return False
        self.assigned = True
        return True

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class SuspendedApplicationChild:
    """Create the fixed application suspended and already contained by its Job."""
    def __init__(self, argv, environment, cwd, *, job):
        if job.diagnostic or not job.handle:
            raise WindowsInstallationError(job.diagnostic or "JOB_UNAVAILABLE")
        if job.assigned:
            raise WindowsInstallationError("SINGLE_CHILD_JOB_ONLY")
        kernel = job.kernel
        class StartupInfo(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR),
                ("desktop", wintypes.LPWSTR), ("title", wintypes.LPWSTR),
                ("x", wintypes.DWORD), ("y", wintypes.DWORD),
                ("xsize", wintypes.DWORD), ("ysize", wintypes.DWORD),
                ("xchars", wintypes.DWORD), ("ychars", wintypes.DWORD),
                ("fill", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("show", wintypes.WORD), ("reserved_size", wintypes.WORD),
                ("reserved_bytes", ctypes.c_void_p), ("stdin", wintypes.HANDLE),
                ("stdout", wintypes.HANDLE), ("stderr", wintypes.HANDLE)]
        class StartupInfoEx(ctypes.Structure):
            _fields_ = [("startup", StartupInfo), ("attributes", ctypes.c_void_p)]
        class ProcessInfo(ctypes.Structure):
            _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]
        kernel.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD,
            wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        kernel.InitializeProcThreadAttributeList.restype = wintypes.BOOL
        kernel.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        kernel.UpdateProcThreadAttribute.restype = wintypes.BOOL
        kernel.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        kernel.DeleteProcThreadAttributeList.restype = None
        kernel.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
            ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
            wintypes.LPCWSTR, ctypes.POINTER(StartupInfoEx), ctypes.POINTER(ProcessInfo)]
        kernel.CreateProcessW.restype = wintypes.BOOL
        size = ctypes.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if not size.value:
            raise WindowsInstallationError("AT_BIRTH_JOB_UNAVAILABLE")
        attributes = ctypes.create_string_buffer(size.value)
        if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)):
            raise WindowsInstallationError("AT_BIRTH_JOB_UNAVAILABLE")
        info = ProcessInfo()
        try:
            jobs = (wintypes.HANDLE * 1)(job.handle)
            # PROC_THREAD_ATTRIBUTE_JOB_LIST: assignment is part of CreateProcess.
            if not kernel.UpdateProcThreadAttribute(attributes, 0, 0x0002000D,
                    jobs, ctypes.sizeof(jobs), None, None):
                raise WindowsInstallationError("AT_BIRTH_JOB_UNAVAILABLE")
            startup = StartupInfoEx()
            startup.startup.cb = ctypes.sizeof(startup)
            startup.attributes = ctypes.cast(attributes, ctypes.c_void_p)
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            env = ctypes.create_unicode_buffer("\0".join(
                "%s=%s" % (key, value) for key, value in sorted(environment.items(),
                    key=lambda item: item[0].upper())) + "\0\0")
            if not kernel.CreateProcessW(argv[0], command, None, None, False,
                    0x4 | 0x08000000 | 0x80000 | 0x400, env, str(cwd),
                    ctypes.byref(startup), ctypes.byref(info)):
                raise WindowsInstallationError("AT_BIRTH_JOB_CREATE_FAILED")
            job.assigned = True
        finally:
            kernel.DeleteProcThreadAttributeList(attributes)
        self.kernel = kernel
        self.process, self.thread, self.pid = info.process, info.thread, info.pid
        try:
            self.observer = ProcessHandle(self.pid)
        except BaseException:
            job.close()
            kernel.CloseHandle(self.thread)
            kernel.CloseHandle(self.process)
            raise
        self.resumed = False

    def resume(self, stop_identity):
        if (not stop_identity or stop_identity.get("process") != self.observer.identity()
                or self.observer.exited() or self.resumed):
            raise WindowsInstallationError("STOP_IDENTITY_UNAVAILABLE")
        import win32process
        win32process.ResumeThread(self.thread)
        self.resumed = True

    def close(self):
        self.observer.close()
        self.kernel.CloseHandle(self.thread)
        self.kernel.CloseHandle(self.process)


def same_file_identity(requested, expected):
    """True/False for existing objects, None only for absent objects; errors deny."""
    try:
        requested_info = os.stat(requested)
        expected_info = os.stat(expected)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WindowsInstallationError("AMBIGUOUS_PRODUCTION_PATH") from exc
    return os.path.samestat(requested_info, expected_info)


def monotonic_file_identity(path, *, directory=False):
    """Read a file/directory identity and NTFS change-journal epoch by handle.

    A missing or unsupported USN is not replaced with mtime: W1 then has no
    proof that an in-place same-byte rewrite did not occur.
    """
    import win32file
    handle = None
    try:
        handle = win32file.CreateFile(str(path), 0, 7, None, 3,
                                      0x02000000, None)
        info = win32file.GetFileInformationByHandle(handle)
        if bool(info[0] & 0x10) != directory or info[0] & 0x400:
            raise WindowsInstallationError("W1_SOURCE_IDENTITY_UNAVAILABLE")
        return _handle_monotonic_identity(handle, info)
    except WindowsInstallationError:
        raise
    except Exception as exc:
        raise WindowsInstallationError("W1_SOURCE_IDENTITY_UNAVAILABLE") from exc
    finally:
        if handle is not None:
            handle.Close()


def _handle_monotonic_identity(handle, info):
    """NTFS file identity and USN from the *same* already-open object."""
    import struct
    import win32file
    raw = win32file.DeviceIoControl(handle, 0x000900eb,
                                    struct.pack("<HH", 2, 3), 4096)
    if len(raw) < 48:
        raise WindowsInstallationError("W1_SOURCE_IDENTITY_UNAVAILABLE")
    length, major, minor = struct.unpack_from("<IHH", raw)
    if length > len(raw) or minor != 0 or major not in (2, 3):
        raise WindowsInstallationError("W1_SOURCE_IDENTITY_UNAVAILABLE")
    offset = 24 if major == 2 else 40
    if length < offset + 8:
        raise WindowsInstallationError("W1_SOURCE_IDENTITY_UNAVAILABLE")
    return {"volume": info[4], "file_index": (info[8] << 32) | info[9],
            "usn": struct.unpack_from("<q", raw, offset)[0]}


def _handle_no_alternate_streams(handle, *, allow_empty=False):
    """Fail closed unless the NTFS object has only its unnamed data stream."""
    import struct
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    query.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(64 * 1024)
    if not query(int(handle), 7, buffer, len(buffer)):  # FileStreamInfo
        if allow_empty and ctypes.get_last_error() == 38:  # directory with no streams
            return
        raise WindowsInstallationError("RECOVERY_STREAM_CENSUS_UNAVAILABLE")
    offset = 0
    names = []
    while True:
        if offset + 24 > len(buffer):
            raise WindowsInstallationError("RECOVERY_STREAM_CENSUS_INVALID")
        next_offset, name_bytes = struct.unpack_from("<II", buffer.raw, offset)
        if name_bytes < 2 or name_bytes % 2 or offset + 24 + name_bytes > len(buffer):
            raise WindowsInstallationError("RECOVERY_STREAM_CENSUS_INVALID")
        names.append(buffer.raw[offset + 24:offset + 24 + name_bytes].decode("utf-16-le"))
        if next_offset == 0:
            break
        if next_offset < 24 + name_bytes or offset + next_offset <= offset:
            raise WindowsInstallationError("RECOVERY_STREAM_CENSUS_INVALID")
        offset += next_offset
    if names != ["::$DATA"]:
        raise WindowsInstallationError("RECOVERY_ALTERNATE_DATA_STREAM_REJECTED")


def assert_no_alternate_streams(path):
    """Read-only stream census for every selected artifact member/directory."""
    import win32file
    handle = win32file.CreateFile(str(path), 0, 7, None, 3, 0x02000000, None)
    try:
        _handle_no_alternate_streams(handle, allow_empty=Path(path).is_dir())
    finally:
        handle.Close()


def recovery_extra_file(path, *, expected=None, delete=False):
    """Observe or unlink one exact .pyc by a single restrictive Windows handle.

    This is deliberately limited to the selected-artifact recovery extra class;
    the caller derives its root from the live selection and holds path guards.
    No path-based unlink follows the checked handle.
    """
    import hashlib
    import win32file
    path = Path(path)
    if (path.suffix.lower() != ".pyc" or "__pycache__" not in path.parts):
        raise WindowsInstallationError("RECOVERY_EXTRA_PATH_INVALID")
    access = 0x80000000 | (0x10000 if delete else 0)
    try:
        handle = win32file.CreateFile(str(path), access, 0 if delete else 1,
                                      None, 3, 0x00200000, None)
    except Exception as exc:
        if getattr(exc, "winerror", None) in (32, 33):
            raise WindowsInstallationError("RECOVERY_FILE_SHARING_BLOCKED") from exc
        raise
    try:
        info = win32file.GetFileInformationByHandle(handle)
        if info[0] & (0x10 | 0x400) or info[7] != 1:
            raise WindowsInstallationError("RECOVERY_EXTRA_NONREGULAR_OR_LINKED")
        _handle_no_alternate_streams(handle)
        identity_before = _handle_monotonic_identity(handle, info)
        size = win32file.GetFileSize(handle)
        if size > 64 * 1024 * 1024:
            raise WindowsInstallationError("RECOVERY_EXTRA_TOO_LARGE")
        value = hashlib.sha256()
        remaining = size
        while remaining:
            _code, chunk = win32file.ReadFile(handle, min(remaining, 1024 * 1024))
            if not chunk:
                raise WindowsInstallationError("RECOVERY_EXTRA_SHORT_READ")
            value.update(chunk)
            remaining -= len(chunk)
        identity_after = _handle_monotonic_identity(handle, win32file.GetFileInformationByHandle(handle))
        if identity_after != identity_before:
            raise WindowsInstallationError("RECOVERY_EXTRA_CHANGED_DURING_READ")
        observed = {"size": size, "sha256": value.hexdigest(),
                    "identity": {key: str(identity_after[key]) for key in (
                        "volume", "file_index", "usn")}}
        if expected is not None and observed != expected:
            raise WindowsInstallationError("RECOVERY_EXTRA_CHANGED")
        if delete:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            function = kernel.SetFileInformationByHandle
            function.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            function.restype = wintypes.BOOL
            disposition = ctypes.c_ubyte(1)
            if not function(int(handle), 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
                error = ctypes.get_last_error()
                if error in (32, 33):
                    raise WindowsInstallationError("RECOVERY_FILE_SHARING_BLOCKED")
                raise WindowsInstallationError("RECOVERY_HANDLE_DELETE_FAILED")
        return observed
    finally:
        handle.Close()


_cached_process_sid = None


def current_sid():
    global _cached_process_sid
    if _cached_process_sid is not None:
        return _cached_process_sid
    import win32api
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        _cached_process_sid = sid
        return sid
    finally:
        token.Close()


_current_sid_impl = current_sid


def current_profile_directory():
    """Read the current logon token's profile locator without environment defaults."""
    import win32api
    import win32profile
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        profile = Path(win32profile.GetUserProfileDirectory(token))
        if not profile.is_absolute() or not profile.is_dir():
            raise WindowsInstallationError("USER_PROFILE_UNRESOLVED")
        return profile
    finally:
        token.Close()


def path_key(path):
    # Do not resolve away a reparse point before checking it.
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def task_path_key(value, *, optional=False):
    """Task configuration identity, never the observer's effective directory."""
    if optional and value in (None, ""):
        return None
    if (not isinstance(value, str) or not value or value != value.strip()
            or "%" in value or "\x00" in value
            or not ntpath.isabs(value) or not ntpath.splitdrive(value)[0]):
        raise WindowsInstallationError("TASK_PATH_CONFIGURATION_INVALID")
    return ntpath.normcase(ntpath.normpath(value))


def task_directory_key(value, legacy_context=None):
    stable = task_path_key(value, optional=True)
    if stable is None and legacy_context is not None:
        return task_path_key(legacy_context)
    return stable


def account_sid(value):
    import win32security
    if value.startswith("S-1-"):
        return value
    sid, _domain, _kind = win32security.LookupAccountName(None, value)
    return win32security.ConvertSidToStringSid(sid)


_account_sid_impl = account_sid


def path_chain(path):
    value = Path(os.path.abspath(path))
    return [*reversed(value.parents), value]


def assert_regular(path):
    for item in path_chain(path):
        info = item.lstat()
        if info.st_file_attributes & 0x400:
            raise WindowsInstallationError("REPARSE_POINT_REJECTED")


_assert_regular_impl = assert_regular


_acl_sweep_cache = ContextVar("emh_acl_sweep_cache", default=None)


@contextmanager
def acl_sweep_scope():
    """Deduplicate repeated ACL checks on identical paths within one single sweep."""
    if _acl_sweep_cache.get() is not None:
        yield
        return
    token = _acl_sweep_cache.set(set())
    try:
        yield
    finally:
        _acl_sweep_cache.reset(token)


def assert_acl(path, *, ancestor=False):
    sweep = _acl_sweep_cache.get()
    sweep_key = None
    if sweep is not None:
        sweep_key = (os.path.normcase(os.path.abspath(str(path))), bool(ancestor))
        if sweep_key in sweep:
            return
    import win32security as security
    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
    trusted = {current_sid(), "S-1-5-18", "S-1-5-32-544",
               "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
    owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
    if owner not in trusted:
        raise WindowsInstallationError("UNTRUSTED_PATH_OWNER")
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise WindowsInstallationError("NULL_DACL_REJECTED")
    # Ancestors may permit creating a new unrelated child, but must not permit
    # deleting/replacing existing children or rewriting their security.
    mask = 0x10000000 | 0x40000000 | 0x10000 | 0x40000 | 0x80000 | 0x40
    if not ancestor:
        mask |= 0x2 | 0x4 | 0x10 | 0x100
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        (kind, flags), rights, sid = ace
        if flags & 0x8:  # INHERIT_ONLY_ACE has no rights on this object.
            continue
        if kind not in (0, 1):
            raise WindowsInstallationError("UNSUPPORTED_ACL_ACE")
        if kind == 0 and rights & mask and security.ConvertSidToStringSid(sid) not in trusted:
            raise WindowsInstallationError("CROSS_USER_WRITABLE_PATH")
    if sweep is not None and sweep_key is not None:
        sweep.add(sweep_key)


_assert_acl_impl = assert_acl


def protect_new_directory(path):
    """Only create a new leaf beneath already protected ancestry; never repair it."""
    import win32security as security
    path = Path(path)
    assert_regular(path.parent)
    for ancestor in path_chain(path.parent):
        assert_acl(ancestor, ancestor=True)
    # CreateDirectory with an explicit descriptor, not mkdir followed by chmod.
    import win32file
    import pywintypes
    descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;%s)" % current_sid(), 1)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    win32file.CreateDirectory(str(path), attributes)
    assert_acl(path)


def open_lifecycle_metadata(path):
    """Open one existing metadata snapshot, allowing atomic rename/delete.

    Read/write/delete sharing permits replacement while this handle retains the
    old file object. Cooperating publishers replace rather than mutate it.
    This helper never creates, repairs or writes the path.
    """
    import msvcrt
    import win32file
    try:
        handle = win32file.CreateFile(str(path), 0x80000000, 0x1 | 0x2 | 0x4,
                                      None, 3, 0x80, None)
    except Exception as exc:
        code = getattr(exc, "winerror", None)
        if code is None:
            raise
        raise ctypes.WinError(code) from exc
    try:
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
    except BaseException:
        handle.Close()
        raise
    handle.Detach()  # the descriptor owns the native handle from here
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


class MetadataPublicationError(OSError):
    """An attempted metadata publication, never permission to replay it."""
    def __init__(self, cause, *, effect, phase, data_flushed, cleanup):
        super().__init__(getattr(cause, 'errno', None), "METADATA_PUBLICATION_" + effect)
        self.winerror = getattr(cause, 'winerror', None)
        self.effect = effect
        self.phase = phase
        self.data_flushed = data_flushed
        self.cleanup = cleanup


def _metadata_set_information(handle, info_class, buffer):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    call = kernel.SetFileInformationByHandle
    call.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    call.restype = wintypes.BOOL
    if not call(int(handle), info_class, ctypes.byref(buffer), ctypes.sizeof(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())


def _metadata_file_identity(handle):
    import win32file
    info = win32file.GetFileInformationByHandle(handle)
    return info[4], info[8], info[9]


def _metadata_identity_at(path):
    import win32file
    try:
        handle = win32file.CreateFile(str(path), 0, 7, None, 3,
                                      0x00200000 | 0x02000000, None)
    except Exception as exc:
        if getattr(exc, 'winerror', None) in (2, 3):
            return None
        raise
    try:
        return _metadata_file_identity(handle)
    finally:
        handle.Close()


def _metadata_posix_rename(handle, destination):
    # Microsoft WinBase.h FILE_RENAME_INFO union layout; public minwinbase.h
    # FILE_INFO_BY_HANDLE_CLASS FileRenameInfoEx=22 (not the driver Nt class).
    class RenameInfo(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * 1)]
    name = str(destination).encode("utf-16-le")
    buffer = ctypes.create_string_buffer(ctypes.sizeof(RenameInfo) + len(name) + 2)
    value = RenameInfo.from_buffer(buffer)
    value.Flags = 0x1 | 0x2  # REPLACE_IF_EXISTS | POSIX_SEMANTICS only
    value.RootDirectory = None
    value.FileNameLength = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.FileName.offset, name, len(name))
    _metadata_set_information(handle, 22, buffer)


def publish_lifecycle_metadata(path, raw, *, deadline=None):
    """Publish a single prepared native file object; no retry or control authority.

    Cooperating readers share delete. Native rename is the linearization point,
    not a before-image CAS. Flush data before rename and the same handle after;
    neither process-exit tests nor these calls prove physical power-loss recovery.
    """
    import time
    import uuid
    import win32file
    path = Path(os.path.abspath(path))
    temporary = path.with_name('.%s.%s.tmp' % (path.name, uuid.uuid4().hex))
    parents = []
    handle = None
    identity = None
    published = False
    data_flushed = False
    phase = 'PREPARE'
    try:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('METADATA_PUBLICATION_DEADLINE_EXCEEDED')
        # Pin each physical ancestor. No ACL check/repair or new authority is
        # introduced. These handles do not wait for a cooperating metadata lock.
        for parent in path_chain(path.parent):
            guard = win32file.CreateFile(str(parent), 0x80, 3, None, 3,
                                         0x02000000 | 0x00200000, None)
            parents.append(guard)
            info = win32file.GetFileInformationByHandle(guard)
            if not info[0] & 0x10 or info[0] & 0x400:
                raise OSError('METADATA_PARENT_REPARSE_OR_NOT_DIRECTORY')
        try:
            attrs = path.lstat().st_file_attributes
        except FileNotFoundError:
            attrs = 0
        if attrs & (0x400 | 0x10):
            raise OSError('METADATA_TARGET_REPARSE_OR_DIRECTORY')
        # CREATE_NEW; one retained source handle denies other writes/renames.
        # Same directory means same volume; no copy/cross-volume fallback.
        handle = win32file.CreateFile(str(temporary), 0xc0010000, 1, None, 1,
                                      0x80 | 0x00200000, None)
        identity = _metadata_file_identity(handle)
        status, written = win32file.WriteFile(handle, raw)
        if status or written != len(raw):
            raise OSError('METADATA_PREPARATION_INCOMPLETE')
        win32file.FlushFileBuffers(handle)
        data_flushed = True
        if _metadata_identity_at(temporary) != identity:
            raise OSError('METADATA_PREPARED_OBJECT_CHANGED')
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('METADATA_PUBLICATION_DEADLINE_EXCEEDED')
        phase = 'RENAME'
        _metadata_posix_rename(handle, path)
        published = True
        phase = 'POST_RENAME_FILE_FLUSH'
        win32file.FlushFileBuffers(handle)
        # No path readback here: another lawful writer may publish after close.
    except Exception as exc:
        cleanup = 'NOT_CREATED' if handle is None else 'RETAINED'
        effect = 'KNOWN_COMMITTED' if published else 'UNKNOWN'
        if not published:
            try:
                still_owned = (handle is not None and identity is not None
                               and _metadata_identity_at(temporary) == identity)
                at_target = (handle is not None and identity is not None
                             and _metadata_identity_at(path) == identity)
                if at_target:
                    effect = 'KNOWN_COMMITTED'
                elif handle is None or still_owned:
                    effect = 'NO_EFFECT_PROVEN'
                if still_owned and not at_target:
                    # Delete only this pinned object by its own handle. A name
                    # check followed by unlink could delete a foreign temp.
                    _metadata_set_information(handle, 4, ctypes.c_ubyte(1))
                    cleanup = 'OWNED_TEMP_DELETE_ON_CLOSE'
            except Exception:
                cleanup = 'UNKNOWN_RETAINED'
        raise MetadataPublicationError(exc, effect=effect, phase=phase,
                                       data_flushed=data_flushed, cleanup=cleanup) from exc
    finally:
        close_error = None
        for opened in ([handle] if handle is not None else []) + list(reversed(parents)):
            try:
                opened.Close()
            except Exception as exc:
                if close_error is None:
                    close_error = exc
        if close_error is not None:
            raise MetadataPublicationError(
                close_error, effect='KNOWN_COMMITTED' if published else 'UNKNOWN',
                phase='CLOSE', data_flushed=data_flushed,
                cleanup='HANDLE_CLOSE_FAILED') from close_error


def writer_lock_active(path):
    """Read the existing Windows locked byte, never create or write metadata.

    WriterLock locks [0,1); Windows rejects reads on another handle while it is
    locked. Missing means no current owner, not a lease against future owners.
    Empty files and access errors are UNKNOWN, never evidence of quiescence.
    """
    import win32file
    try:
        handle = win32file.CreateFile(str(path), 0x80000000, 3, None, 3, 0, None)
    except Exception as exc:
        if getattr(exc, 'winerror', None) in (2, 3):
            return False
        raise WindowsInstallationError('OWNER_LOCK_OBSERVATION_UNKNOWN') from exc
    try:
        try:
            _result, value = win32file.ReadFile(handle, 1)
        except Exception as exc:
            if getattr(exc, 'winerror', None) == 33:
                return True
            raise WindowsInstallationError('OWNER_LOCK_OBSERVATION_UNKNOWN') from exc
        if not value:
            raise WindowsInstallationError('OWNER_LOCK_OBSERVATION_UNKNOWN')
        return False
    finally:
        handle.Close()


@contextmanager
def path_guard(path):
    """Pin existing ancestry against rename/delete for the duration of an action."""
    import win32file
    handles = []
    try:
        for item in path_chain(path):
            handle = win32file.CreateFile(
                str(item), 0x80, 3, None, 3, 0x02000000 | 0x00200000, None)
            handles.append(handle)
            assert_regular(item)
            assert_acl(item, ancestor=item != Path(path))
        yield tuple((str(item), item.stat().st_dev, item.stat().st_ino)
                    for item in path_chain(path))
    finally:
        for handle in reversed(handles):
            handle.Close()


@contextmanager
def dependency_file_guard(path):
    """Pin a protected executable against rewrite/replacement while it is used.

    The parent chain is held without delete sharing and the executable itself is
    opened read-only with read sharing only.  A pre-existing writer therefore
    makes admission fail, while a successful guard prevents in-place writes,
    rename and deletion until the caller releases the handle.
    """
    import win32file
    path = Path(path)
    handle = None
    with path_guard(path.parent):
        try:
            try:
                handle = win32file.CreateFile(
                    str(path), 0x80000000, 0x1, None, 3,
                    0x80 | 0x00200000, None)
                assert_regular(path)
                for item in path_chain(path):
                    assert_acl(item, ancestor=item != path)
            except WindowsInstallationError:
                raise
            except Exception as exc:
                raise WindowsInstallationError(
                    "DEPENDENCY_FILE_GUARD_UNAVAILABLE") from exc
            # Exceptions from the guarded caller are not guard setup failures.
            yield handle
        finally:
            if handle is not None:
                handle.Close()


class ProcessHandle:
    def __init__(self, pid, *, allow_maintenance=False):
        import win32api
        import win32security
        self.pid = int(pid)
        try:
            self.handle = win32api.OpenProcess(
                0x1000 | 0x100000 | (1 if allow_maintenance else 0), False, self.pid)
        except Exception as exc:
            if getattr(exc, "winerror", None) in (87, 1168):
                raise ProcessNotRunning() from exc
            raise
        self.allow_maintenance = allow_maintenance
        try:
            if self.exited():
                raise ProcessNotRunning()
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            times = kernel.GetProcessTimes
            times.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
            times.restype = wintypes.BOOL
            created, ended, system, user = (wintypes.FILETIME() for _ in range(4))
            if not times(int(self.handle), ctypes.byref(created), ctypes.byref(ended),
                         ctypes.byref(system), ctypes.byref(user)):
                raise WindowsInstallationError("PROCESS_CREATION_TIME_UNAVAILABLE")
            self.created = (created.dwHighDateTime << 32) | created.dwLowDateTime
            query = kernel.QueryFullProcessImageNameW
            query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                              ctypes.POINTER(wintypes.DWORD)]
            query.restype = wintypes.BOOL
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not query(int(self.handle), 0, buffer, ctypes.byref(size)):
                if self.exited():
                    raise ProcessNotRunning()
                raise WindowsInstallationError("PROCESS_IMAGE_UNAVAILABLE")
            self.executable = path_key(buffer.value)
            token = win32security.OpenProcessToken(self.handle, 8)
            try:
                self.sid = win32security.ConvertSidToStringSid(
                    win32security.GetTokenInformation(token, win32security.TokenUser)[0])
            finally:
                token.Close()
        except BaseException:
            self.handle.Close()
            raise

    def identity(self):
        return {"pid": self.pid, "creation_time": self.created,
                "executable": self.executable, "owner_sid": self.sid}

    def exited(self, wait_ms=0):
        import win32event
        return win32event.WaitForSingleObject(self.handle, wait_ms) == 0

    def retire_maintenance(self, expected):
        if (not self.allow_maintenance or self.identity() != expected
                or self.sid != current_sid()):
            raise WindowsInstallationError("EXACT_PROCESS_IDENTITY_REQUIRED")
        if not self.exited():
            import win32api
            win32api.TerminateProcess(self.handle, 0xE001)

    def close(self):
        self.handle.Close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


_PROC_QUERY_LIMITED = 0x1000
_nt_proc_apis = None


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class _ProcessBasicInfo(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_long),
        ("PebBaseAddress", ctypes.c_void_p),
        ("AffinityMask", ctypes.c_size_t),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


def _native_proc_apis():
    global _nt_proc_apis
    if _nt_proc_apis is None:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True, winmode=0x800)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, ctypes.c_uint32, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        _nt_proc_apis = (ntdll, kernel32)
    return _nt_proc_apis


def _nt_query_command_line(handle):
    ntdll, _ = _native_proc_apis()
    size = 4096
    for _ in range(4):
        buf = ctypes.create_string_buffer(size)
        ret = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(handle, 60, buf, size, ctypes.byref(ret))
        if status == 0:
            us = _UnicodeString.from_buffer_copy(buf)
            if not us.Buffer or us.Length == 0:
                return None
            return ctypes.wstring_at(us.Buffer, us.Length // 2)
        if (status & 0xFFFFFFFF) in (0xC0000004, 0xC0000023) and ret.value > size:
            size = ret.value + 256
            continue
        return None
    return None


def _native_process_record(pid):
    """Query one exact PID via native Win32 without touching any other process."""
    ntdll, kernel32 = _native_proc_apis()
    target = int(pid)
    if target <= 0:
        raise WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
    handle = kernel32.OpenProcess(_PROC_QUERY_LIMITED, False, target)
    if not handle:
        raise WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
    try:
        pbi = _ProcessBasicInfo()
        ret = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret))
        if status != 0 or int(pbi.UniqueProcessId) != target:
            raise WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
        command = _nt_query_command_line(handle)
        if command is None:
            raise WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
        return int(pbi.InheritedFromUniqueProcessId), command
    finally:
        kernel32.CloseHandle(handle)


def process_details(pid, *, project=None):
    parent_pid, command = _native_process_record(pid)
    argv = split_command(command)
    if project is not None:
        return project(argv)  # G1 returns only classifier fields, never raw argv.
    return {"parent_pid": parent_pid, "argv": argv}


def selected_process_details(pids):
    """Project exact live launch facts for the four selected managed processes."""
    if len(pids) != 4 or len(set(pids)) != 4 or any(type(pid) is not int or pid <= 0 for pid in pids):
        raise WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
    rows = {}
    for pid in pids:
        parent_pid, command = _native_process_record(pid)
        rows[pid] = {"parent_pid": parent_pid, "argv": split_command(command)}
    return rows


def boot_identity():
    ensure_cache_context()
    import win32com.client
    rows = list(win32com.client.GetObject("winmgmts:").ExecQuery(
        "SELECT LastBootUpTime FROM Win32_OperatingSystem"))
    if len(rows) != 1 or not rows[0].LastBootUpTime:
        raise WindowsInstallationError("BOOT_IDENTITY_UNAVAILABLE")
    return str(rows[0].LastBootUpTime)



# Source contract: Microsoft KUSER_SHARED_DATA and MSRC user-mode mapping.
# The published windows-sys 0.52.0 C binding fixes this prefix's widths/array.
# Keep the qualification list exact. Both OS observations must also agree.
_BOOT_SESSION_VERSIONS = ((10, 0, 26200), (10, 0, 26300))


def _qualified_boot_version(version):
    return (type(version) is tuple and len(version) == 3
            and all(type(part) is int for part in version)
            and version in _BOOT_SESSION_VERSIONS)


class _BootSessionPrefix(ctypes.Structure):
    _fields_ = [
        ("tick_low", ctypes.c_uint32), ("tick_multiplier", ctypes.c_uint32),
        ("interrupt", ctypes.c_uint32 * 3), ("system", ctypes.c_uint32 * 3),
        ("timezone", ctypes.c_uint32 * 3), ("image_low", ctypes.c_uint16),
        ("image_high", ctypes.c_uint16), ("system_root", ctypes.c_uint16 * 260),
        ("stack_depth", ctypes.c_uint32), ("crypto_exponent", ctypes.c_uint32),
        ("timezone_id", ctypes.c_uint32), ("large_page", ctypes.c_uint32),
        ("ait_sampling", ctypes.c_uint32), ("appcompat", ctypes.c_uint32),
        ("rng_seed_version", ctypes.c_uint64), ("validation_runlevel", ctypes.c_uint32),
        ("timezone_stamp", ctypes.c_int32), ("build", ctypes.c_uint32),
        ("product_type", ctypes.c_uint32), ("product_valid", ctypes.c_ubyte),
        ("reserved0", ctypes.c_ubyte), ("architecture", ctypes.c_uint16),
        ("major", ctypes.c_uint32), ("minor", ctypes.c_uint32),
        ("processor_features", ctypes.c_ubyte * 64), ("reserved1", ctypes.c_uint32),
        ("reserved3", ctypes.c_uint32), ("time_slip", ctypes.c_uint32),
        ("alternative_architecture", ctypes.c_uint32), ("boot_id", ctypes.c_uint32)]


def _boot_session_observation():
    """Read only this process's OS-owned shared page and system-directory ID."""
    class MemoryInfo(ctypes.Structure):
        _fields_ = [("base", ctypes.c_void_p), ("allocation_base", ctypes.c_void_p),
            ("allocation_protect", ctypes.c_uint32), ("partition", ctypes.c_uint16),
            ("region_size", ctypes.c_size_t), ("state", ctypes.c_uint32),
            ("protect", ctypes.c_uint32), ("kind", ctypes.c_uint32)]

    class FileIdInfo(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]

    def need(value):
        if not value:
            raise WindowsInstallationError("BOOT_SESSION_IDENTITY_UNAVAILABLE")

    need(os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8)
    version = tuple(sys.getwindowsversion()[:3])
    need(_qualified_boot_version(version))
    need((ctypes.sizeof(_BootSessionPrefix), ctypes.alignment(_BootSessionPrefix),
          _BootSessionPrefix.boot_id.offset, ctypes.sizeof(MemoryInfo),
          ctypes.sizeof(FileIdInfo)) == (712, 8, 708, 48, 24))
    kernel = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800)

    def api(name, args, result):
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
        return function

    current = api("GetCurrentProcess", [], wintypes.HANDLE)()
    process_machine, native_machine = ctypes.c_uint16(), ctypes.c_uint16()
    need(api("IsWow64Process2", [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p],
             wintypes.BOOL)(current, ctypes.byref(process_machine), ctypes.byref(native_machine)))
    need(process_machine.value == 0 and native_machine.value == 0x8664)
    page, shared, copied = MemoryInfo(), _BootSessionPrefix(), ctypes.c_size_t()
    need(api("VirtualQuery", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t],
             ctypes.c_size_t)(0x7FFE0000, ctypes.byref(page), ctypes.sizeof(page)) == 48)
    need(page.base == page.allocation_base == 0x7FFE0000
         and page.region_size >= ctypes.sizeof(shared) and page.state == 0x1000
         and page.protect == page.allocation_protect == 2)
    need(api("ReadProcessMemory", [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.c_void_p], wintypes.BOOL)(
        current, 0x7FFE0000, ctypes.byref(shared), ctypes.sizeof(shared), ctypes.byref(copied)))
    need(copied.value == ctypes.sizeof(shared))
    need((shared.major, shared.minor, shared.build) == version
         and shared.architecture == 9 and shared.image_low == shared.image_high == 0x8664)
    directory, mount, volume = (ctypes.create_unicode_buffer(size) for size in (32768, 32768, 64))
    length = api("GetSystemWindowsDirectoryW", [wintypes.LPWSTR, wintypes.UINT],
                 wintypes.UINT)(directory, len(directory))
    need(0 < length < len(directory))
    shared_root = bytes(shared.system_root).decode("utf-16-le").split("\0", 1)[0]
    need(path_key(directory.value) == path_key(shared_root))
    need(api("GetVolumePathNameW", [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD],
             wintypes.BOOL)(directory.value, mount, len(mount)))
    need(api("GetVolumeNameForVolumeMountPointW",
             [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD],
             wintypes.BOOL)(mount.value, volume, len(volume)))
    import re
    match = re.fullmatch(r"\\\\\?\\Volume\{([0-9a-fA-F-]{36})\}\\", volume.value)
    need(match is not None)
    handle = api("CreateFileW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE],
        wintypes.HANDLE)(directory.value, 0x80, 7, None, 3, 0x02000000 | 0x00200000, None)
    need(handle not in (None, ctypes.c_void_p(-1).value))
    try:
        # FileAttributeTagInfo and FileIdInfo refer to the same opened directory.
        attributes = (ctypes.c_uint32 * 2)()
        query = api("GetFileInformationByHandleEx",
                    [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
                    wintypes.BOOL)
        need(query(handle, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)))
        need(attributes[0] & 0x10 and not attributes[0] & 0x400)
        identity = FileIdInfo()
        need(query(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)))
        return {"version": version, "boot_counter": int(shared.boot_id),
                "volume_guid": match.group(1), "volume_serial": int(identity.volume),
                "directory_file_id": bytes(identity.file_id)}
    finally:
        need(api("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)(handle))


def boot_session_identity():
    """Versioned local OS boot-attempt identity, independent of DMTF boot time.

    The kernel's 32-bit loader sequence is scoped by system volume/directory
    identity. Zero/exhaustion and unknown observations deny; there is no clock,
    WMI, cached-proof or class90 BootIdentifier fallback. Snapshot/bootstat
    rollback, copied OS domains and future layouts are not qualified by this ID.
    """
    import uuid
    try:
        observed = _boot_session_observation()
        counter, volume = observed["boot_counter"], observed["volume_serial"]
        file_id, guid = observed["directory_file_id"], uuid.UUID(observed["volume_guid"])
        version = observed["version"]
        if (not _qualified_boot_version(version)
                or type(counter) is not int or not 0 < counter < 0xFFFFFFFF
                or type(volume) is not int or not 0 < volume < 2**64
                or not isinstance(file_id, bytes) or len(file_id) != 16
                or not any(file_id) or guid.int == 0):
            raise WindowsInstallationError("BOOT_SESSION_IDENTITY_UNAVAILABLE")
        return ("EMH_BOOT_SESSION_V1:KUSD:AMD64:%d.%d.%d:%s:%016x:%s:%08x"
                % (*version, guid.hex, volume, file_id.hex(), counter))
    except WindowsInstallationError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise WindowsInstallationError("BOOT_SESSION_IDENTITY_UNAVAILABLE") from exc


_nt_sysinfo_lock = threading.Lock()
_nt_sysinfo_api = None
_nt_sysinfo_buf_size = 2 * 1024 * 1024
_nt_sysinfo_buf = None
_tunnel_inv_lock = threading.Lock()
_tunnel_inv_cache = None


def _nt_process_snapshot():
    """Return frozenset of (pid, create_time, image_name_lower) via one read-only
    kernel syscall without ever reading any process command line."""
    global _nt_sysinfo_api, _nt_sysinfo_buf_size, _nt_sysinfo_buf
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    import struct
    with _nt_sysinfo_lock:
        if _nt_sysinfo_api is None:
            ntdll = ctypes.WinDLL("ntdll", use_last_error=True, winmode=0x800)
            fn = ntdll.NtQuerySystemInformation
            fn.argtypes = [ctypes.c_uint32, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            fn.restype = ctypes.c_long
            _nt_sysinfo_api = fn
        fn = _nt_sysinfo_api
        if _nt_sysinfo_buf is None:
            _nt_sysinfo_buf = (ctypes.c_ubyte * _nt_sysinfo_buf_size)()
        ret = wintypes.ULONG(0)
        for _ in range(5):
            st = fn(5, _nt_sysinfo_buf, _nt_sysinfo_buf_size, ctypes.byref(ret))
            if st == 0:
                mv = memoryview(_nt_sysinfo_buf)
                unpack_u32 = struct.Struct("<I").unpack_from
                unpack_i64 = struct.Struct("<q").unpack_from
                unpack_u16 = struct.Struct("<H").unpack_from
                unpack_u64 = struct.Struct("<Q").unpack_from
                procs = []
                off = 0
                while True:
                    next_off = unpack_u32(mv, off)[0]
                    create_time = unpack_i64(mv, off + 32)[0]
                    img_len = unpack_u16(mv, off + 56)[0]
                    img_ptr = unpack_u64(mv, off + 64)[0]
                    pid = unpack_u64(mv, off + 80)[0]
                    name = ctypes.wstring_at(img_ptr, img_len // 2).casefold() if (img_ptr and img_len) else ""
                    procs.append((pid, create_time, name))
                    if next_off == 0:
                        break
                    off += next_off
                return frozenset(procs)
            if (st & 0xFFFFFFFF) == 0xC0000004:
                _nt_sysinfo_buf_size = max(_nt_sysinfo_buf_size * 2, int(ret.value) + 131072)
                _nt_sysinfo_buf = (ctypes.c_ubyte * _nt_sysinfo_buf_size)()
                continue
            return None
        return None


def tunnel_process_inventory():
    """Get possible managed tunnel processes across generations on this host.

    WMI performs the command-line predicates inside the Windows provider so
    unrelated process command lines never enter EMH memory. Only PID and
    executable name leave the provider. An unreadable interpreter or an
    unrecognized extra forwarder prevents a claim of exclusive ownership or
    clean absence.
    """
    global _tunnel_inv_cache
    ensure_cache_context()
    import win32com.client
    unpatched_wmi = getattr(win32com.client.GetObject, "__module__", "") == "win32com.client"
    snap_before = None
    if unpatched_wmi:
        snap_before = _nt_process_snapshot()
        if snap_before is not None:
            with _tunnel_inv_lock:
                cached = _tunnel_inv_cache
            if (cached is not None and snap_before <= cached["procs"]
                    and cached["live_identities"] <= snap_before):
                return set(cached["wrappers"]), set(cached["clients"])
    wmi = win32com.client.GetObject("winmgmts:")
    predicate = (
        "Name='tunnel-client.exe' OR Name='cloudflared.exe' OR "
        "CommandLine LIKE '%console_runtime.tunnel_resident%' OR "
        "CommandLine LIKE '%console_runtime.legacy_tunnel_transport%' OR "
        "CommandLine LIKE '%.emh-legacy-transport%launcher.py%' OR "
        "((Name='python.exe' OR Name='pythonw.exe') AND CommandLine IS NULL)"
    )
    if unpatched_wmi and snap_before is not None:
        with _tunnel_inv_lock:
            cached = _tunnel_inv_cache
        if cached is not None and cached["live_identities"] <= snap_before:
            delta = snap_before - cached["procs"]
            if 1 <= len(delta) <= 24:
                pid_clause = " OR ".join(
                    "ProcessId=%d" % pid for pid in sorted({item[0] for item in delta})
                )
                delta_query = (
                    "SELECT ProcessId,Name FROM Win32_Process WHERE ("
                    + pid_clause + ") AND (" + predicate + ")"
                )
                delta_wrappers, delta_clients = set(), set()
                for row in wmi.ExecQuery(delta_query):
                    pid = int(row.ProcessId)
                    if pid <= 0 or not row.Name:
                        raise WindowsInstallationError("TUNNEL_PROCESS_INVENTORY_UNKNOWN")
                    target = delta_clients if row.Name.casefold() in ("tunnel-client.exe", "cloudflared.exe") else delta_wrappers
                    target.add(pid)
                snap_after = _nt_process_snapshot()
                if (snap_after is not None and snap_after <= snap_before
                        and cached["live_identities"] <= snap_after):
                    wrappers = set(cached["wrappers"]) | delta_wrappers
                    clients = set(cached["clients"]) | delta_clients
                    by_pid = {item[0]: item for item in snap_after}
                    tracked = wrappers | clients
                    if all(pid in by_pid for pid in tracked):
                        live_ids = frozenset(by_pid[pid] for pid in tracked)
                        with _tunnel_inv_lock:
                            _tunnel_inv_cache = {
                                "procs": snap_after,
                                "wrappers": frozenset(wrappers),
                                "clients": frozenset(clients),
                                "live_identities": live_ids,
                            }
                    return wrappers, clients
    query = "SELECT ProcessId,Name FROM Win32_Process WHERE " + predicate
    wrappers, clients = set(), set()
    for row in wmi.ExecQuery(query):
        pid = int(row.ProcessId)
        if pid <= 0 or not row.Name:
            raise WindowsInstallationError("TUNNEL_PROCESS_INVENTORY_UNKNOWN")
        target = clients if row.Name.casefold() in ("tunnel-client.exe", "cloudflared.exe") else wrappers
        target.add(pid)
    if unpatched_wmi and snap_before is not None:
        snap_after = _nt_process_snapshot()
        if snap_after is not None and snap_after <= snap_before:
            by_pid = {item[0]: item for item in snap_after}
            tracked = wrappers | clients
            if all(pid in by_pid for pid in tracked):
                live_ids = frozenset(by_pid[pid] for pid in tracked)
                with _tunnel_inv_lock:
                    _tunnel_inv_cache = {
                        "procs": snap_after,
                        "wrappers": frozenset(wrappers),
                        "clients": frozenset(clients),
                        "live_identities": live_ids,
                    }
    return wrappers, clients


def writer_process_rows(candidate_pids):
    """Query only bounded candidate PIDs, without command lines or basenames."""
    if any(type(pid) is not int or pid <= 0 for pid in candidate_pids):
        raise WindowsInstallationError("WRITER_CANDIDATE_PID_INVALID")
    if not candidate_pids:
        return []
    ensure_cache_context()
    import win32com.client
    where = " OR ".join("ProcessId=%d" % pid for pid in sorted(set(candidate_pids)))
    return [{"pid": int(row.ProcessId),
             "executable": row.ExecutablePath}
        for row in win32com.client.GetObject("winmgmts:").ExecQuery(
            "SELECT ProcessId,ExecutablePath FROM Win32_Process WHERE " + where)]


def rollout_ingress_observation(scheduler):
    """Separate, non-authoritative ingress diagnostics; never a writer gate.

    A Task observation does not prove forwarder code provenance. Keep it UNKNOWN
    without inspecting ingress argv, importing code, or granting stop authority.
    """
    result = {"task": "EMH-MCP-Tunnel", "state": None, "instances": [],
        "provenance_status": "UNKNOWN", "role": "UNKNOWN_INGRESS",
        "stoppable": False, "in_writer_cohort": False, "blocks_writer_quiescence": False}
    try:
        task = scheduler.observe(result["task"])
        result.update(state=task["state"] if task else "ABSENT",
            instances=[{k: row[k] for k in ("guid", "engine_pid", "state")}
                       for row in task["instances"]] if task else [])
    except Exception:
        # An unavailable diagnostic is not evidence of absence or trusted ingress.
        result["observation_error"] = "INGRESS_OBSERVATION_UNAVAILABLE"
    return result


def retirement_file_identity(path, *, directory=False):
    """Resolve by handle for retirement equality, never protected-source trust.

    Reparse-backed Task actions are allowed here only. Record the resolved file
    identity in the declaration so every pre-stop scan detects target changes.
    Do not execute, import, change ACLs, or weaken path_guard/assert_regular.
    """
    import win32file
    try:
        handle = win32file.CreateFile(str(path), 0, 7, None, 3, 0x02000000, None)
        try:
            info = win32file.GetFileInformationByHandle(handle)
            if bool(info[0] & 0x10) != directory:
                raise WindowsInstallationError("RETIREMENT_FILE_TYPE_MISMATCH")
            final = win32file.GetFinalPathNameByHandle(handle, 0)
            if not final.startswith("\\\\?\\") or final.startswith("\\\\?\\UNC\\"):
                raise WindowsInstallationError("RETIREMENT_LOCAL_FILE_REQUIRED")
            return {"volume": info[4], "file_index": (info[8] << 32) | info[9],
                    "resolved_path": final.casefold()}
        finally:
            handle.Close()
    except WindowsInstallationError:
        raise
    except Exception as exc:
        raise WindowsInstallationError("RETIREMENT_FILE_IDENTITY_UNAVAILABLE") from exc


def writer_argv_facts(argv, declared=None):
    """Closed projection; unrecognized values must never leave this function."""
    args = argv[1:]
    cli = list(args)
    while cli and cli[0] in ("-I", "-B"):
        cli = cli[1:]
    facts = {"declared_args_match": declared is not None and args == declared,
             "external_cli": cli[:3] == ["-m", "console_runtime.installation", "continue-v2-rollout"],
             "module_console_runtime_server": args[:2] == ["-m", "console_runtime.server"],
             "runtime_site_packages_present": False, "runtime_site_packages_identity": None,
             "host_loopback": False, "port": None, "legacy_shape": False}
    required = {"--runtime-site-packages", "--host", "--port"}
    options = args[2:]
    if (facts["declared_args_match"] and facts["module_console_runtime_server"]
            and len(options) == 6 and set(options[::2]) == required):
        flags = dict(zip(options[::2], options[1::2]))
        facts.update(runtime_site_packages_present=True,
            host_loopback=flags["--host"] == "127.0.0.1",
            port=8787 if flags["--port"] == "8787" else None)
        if facts["host_loopback"] and facts["port"] == 8787:
            facts["runtime_site_packages_identity"] = retirement_file_identity(
                flags["--runtime-site-packages"], directory=True)
            facts["legacy_shape"] = True
    return facts


def bound_module_origin(executable, module, source_root):
    """Recognize an existing isolated Python launch, not package existence alone.

    An explicit _pth disables registry/environment/user-site resolution. No site
    hooks are accepted for source Console authority. The first resolving package
    must be the controlled source package. Ordinary unbound -m remains UNKNOWN.
    This reads launch inputs, never imports code from a running process.
    """
    root = Path(source_root).resolve()
    exe = Path(executable)
    assert_regular(exe)
    for parent in path_chain(exe):
        assert_acl(parent, ancestor=parent != exe)
    paths = list(exe.parent.glob("python*._pth"))
    if len(paths) != 1:
        return False
    assert_regular(paths[0])
    for parent in path_chain(paths[0]):
        assert_acl(parent, ancestor=parent != paths[0])
    lines = [line.strip() for line in paths[0].read_text("utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if not lines or any(line.startswith("import ") for line in lines):
        return False
    package = module.split(".")[0]
    for line in lines:
        search = (exe.parent / line).resolve()
        # Archive/import hooks with a same-named package cannot be ruled out by
        # looking at a directory. Only the standard Python library zip is allowed.
        if search.suffix.lower() == ".zip":
            import zipfile
            with zipfile.ZipFile(search) as archive:
                if any(name == package + ".py" or name.startswith(package + "/")
                       for name in archive.namelist()):
                    return False
        elif (search / package).exists() or (search / (package + ".py")).exists():
            if same_file_identity(search, root / "console") is not True:
                return False
            for target in (search / package / "__init__.py",
                           search.joinpath(*module.split(".")).with_suffix(".py")):
                assert_regular(target)
                for parent in path_chain(target):
                    assert_acl(parent, ancestor=parent != target)
            return True
    return False


def rollout_writer_snapshot(*, tasks, source_root, before, legacy, carrier, bound_members=()):
    """One complete input model for suppression, wait, final, cold and activate.

    Task facts come from Scheduler.observe (including its descriptor checks).
    Only managed writer Tasks, writer listeners and operation-bound identities
    admit a PID. Carrier identity alone neither admits nor exempts a candidate.
    """
    from .writer_cohort import PROOFS, LEGACY_PROOFS, LEGACY_CONSOLE, RETIREMENT_ONLY, same_identity, identity_valid
    observations = []
    source = Path(source_root)
    tasks = {name: tasks.get(name) for name in
        ("EMH-Console-Watchdog", "EMH-Console-Autostart", before["task_name"])}
    if (any(not identity_valid(identity) for identity in bound_members)
            or len({identity["pid"] for identity in bound_members}) != len(bound_members)):
        raise WindowsInstallationError("WRITER_BOUND_MEMBERS_INVALID")
    bound = {identity["pid"]: identity for identity in bound_members}
    ports = {8787, 8790, before["port"]}
    for task in tasks.values():
        for action in (task or {}).get("actions", []):
            args = action["arguments"]
            if "--port" in args:
                try:
                    ports.add(int(args[args.index("--port") + 1]))
                except (ValueError, IndexError):
                    raise WindowsInstallationError("WRITER_PORT_BINDING_INVALID")
    listeners = {port: cold_listener_pids(port) for port in ports}
    task_pids = {instance["engine_pid"] for task in tasks.values() if task
                 for instance in task["instances"]}
    candidates = task_pids | set(bound) | {pid for owners in listeners.values() for pid in owners}
    seen = set()
    for row in writer_process_rows(candidates):
        pid = row["pid"]
        if pid not in candidates:
            raise WindowsInstallationError("WRITER_SCAN_OUTSIDE_UNIVERSE")
        if pid in seen:
            raise WindowsInstallationError("WRITER_SCAN_DUPLICATE_PID")
        seen.add(pid)
        observed = {"pid": pid, "role": "UNKNOWN", "authoritative": False}
        observations.append(observed)
        if row["executable"] is None:
            continue
        try:
            with ProcessHandle(pid) as handle:
                identity = handle.identity()
                observed["identity"] = identity
                if (pid in bound and not same_identity(identity, bound[pid]) or handle.exited()
                        or same_file_identity(row["executable"], identity["executable"]) is not True):
                    continue
                matches = [(name, task, instance) for name, task in tasks.items() if task
                    for instance in task["instances"] if instance["engine_pid"] == pid]
                if len(matches) != 1:
                    continue
                name, task, instance = matches[0]
                actions = task.get("actions", [])
                if (task.get("definition_security_valid") is not True
                        or not isinstance(task.get("identity"), str) or len(task["identity"]) != 64
                        or len(actions) != 1 or task.get("principal") != identity["owner_sid"]
                        or identity["owner_sid"] != current_sid()
                        or not instance.get("guid") or len(task["instances"]) != 1):
                    continue
                action = actions[0]
                if (action["type"] != 0
                        or same_file_identity(action["path"], identity["executable"]) is not True):
                    continue
                facts = process_details(pid, project=lambda argv: writer_argv_facts(argv, action["arguments"]))
                if not facts["declared_args_match"] or handle.exited():
                    continue
                binding = {"task": name, "task_identity": task["identity"],
                    "instance": instance["guid"],
                    "source_root": str(source), "store": None}
                role = "UNKNOWN"
                if (name == "EMH-Console-Autostart" and facts["legacy_shape"]
                        and task.get("definition_security_valid") is True
                        and isinstance(task.get("definition_identity"), str)
                        and len(task["definition_identity"]) == 64
                        and instance.get("state") == 4 and listeners[8787] == [pid]):
                    target = retirement_file_identity(action["path"])
                    if (target != retirement_file_identity(identity["executable"])
                            or handle.exited() or cold_listener_pids(8787) != [pid]):
                        continue
                    binding.update(definition_identity=task["definition_identity"],
                        executable_identity=target, argv_facts=facts,
                        authority=dict(RETIREMENT_ONLY),
                        source_path_trust="UNVERIFIED_OR_REJECTED")
                    observed.update(role=LEGACY_CONSOLE, authoritative=True,
                        proof={key: True for key in LEGACY_PROOFS}, binding=binding)
                    continue
                if name == before["task_name"]:
                    if (legacy and same_identity(legacy.get("process"), identity)
                            and legacy.get("selection_id") == before["selection_id"]
                            and task["identity"] == before["task_identity"]
                            and same_file_identity(identity["executable"],
                                Path(before["roots"]["install_root"]) / "pythonw.exe") is True
                            and listeners[before["port"]] == [pid]):
                        binding.update(incarnation=legacy["incarnation"],
                            store=before["roots"]["data_root"])
                        role = "GATEWAY"
                else:
                    args = action["arguments"]
                    if len(args) >= 2 and args[:2] == ["-m", "console_runtime.server"]:
                        # Explicit CLI overrides win over inherited EMH routing.
                        options = args[2:]
                        required = {"--host", "--port", "--canonical-root", "--run-dir", "--readmodel-dir"}
                        if (len(options) == 2 * len(required)
                                and set(options[::2]) == required):
                            flags = dict(zip(options[::2], options[1::2]))
                            port = int(flags["--port"])
                            # The approved source and its store need not share a
                            # tree. Explicit CLI routing may bind either source
                            # layout or the selected installation's exact roots.
                            routes = [(source / "console/run", source)]
                            if "runtime_root" in before["roots"]:
                                routes.append((Path(before["roots"]["runtime_root"]),
                                               Path(before["roots"]["data_root"])))
                            routed = any(path_key(flags["--run-dir"]) == path_key(run)
                                and path_key(flags["--canonical-root"]) == path_key(data / "canonical-main")
                                and path_key(flags["--readmodel-dir"]) == path_key(data / "readmodel/generated-v0.1")
                                for run, data in routes)
                            if (routed and flags["--host"] == "127.0.0.1"
                                    and same_file_identity(action["cwd"], source / "console") is True
                                    and listeners[port] == [pid]
                                    and bound_module_origin(identity["executable"], "console_runtime.server", source)):
                                role = "CONSOLE"
                                binding["store"] = path_key(Path(flags["--run-dir"]) / "candidates.jsonl")
                    else:
                        for module, candidate_role in (("resident", "RESTART_SOURCE"),):
                            entry = source / "console/console_runtime" / (module + ".py")
                            entry_bound = (args[:2] == ["-m", "console_runtime." + module]
                                or bool(args) and same_file_identity(args[0], entry) is True)
                            if entry_bound:
                                origin = bound_module_origin(identity["executable"], "console_runtime." + module, source)
                                if origin:
                                    role = candidate_role
                                break
                if role != "UNKNOWN":
                    observed.update(role=role, authoritative=True,
                        proof={key: True for key in PROOFS}, binding=binding)
        except ProcessNotRunning:
            # Query-to-handle race is incomplete evidence, not a zero-writer scan.
            continue
    if task_pids - seen or any(set(owners) - seen for owners in listeners.values()):
        raise WindowsInstallationError("WRITER_SCAN_INCOMPLETE")
    for pid in set(bound) - seen:
        # A WMI omission alone cannot retire a durable operation member.
        try:
            with ProcessHandle(pid) as handle:
                if not handle.exited():
                    observations.append({"pid": pid, "identity": handle.identity(),
                        "role": "UNKNOWN", "authoritative": False})
        except ProcessNotRunning:
            pass
    return {"complete": True, "observations": observations}


def task_migration_effect(actual, before_identity, target_identity):
    if actual and actual["identity"] == target_identity and not actual["enabled"]:
        return "TARGET_MATCH"
    if actual and actual["identity"] == before_identity and not actual["enabled"]:
        return "BEFORE_MATCH"
    return "UNKNOWN_EFFECT"


def cold_listener_pids(port):
    """Cold proof accounts for IPv6 as well as the existing IPv4 observation."""
    owners = set(listener_pids(port))
    function = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                        wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    function.restype = wintypes.DWORD
    size = wintypes.DWORD()
    if function(None, ctypes.byref(size), False, 23, 3, 0) not in (0, 122):
        raise WindowsInstallationError("IPV6_LISTENER_OBSERVATION_FAILED")
    buffer = ctypes.create_string_buffer(size.value)
    if function(buffer, ctypes.byref(size), False, 23, 3, 0) != 0:
        raise WindowsInstallationError("IPV6_LISTENER_OBSERVATION_FAILED")
    values = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))
    owners.update(int(values[1 + index * 14 + 13]) for index in range(values[0])
        if socket.ntohs(values[1 + index * 14 + 5] & 0xFFFF) == port)
    return sorted(owners)


def split_command(command):
    argc = ctypes.c_int()
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    pointer = shell.CommandLineToArgvW(command, ctypes.byref(argc))
    if not pointer:
        raise WindowsInstallationError("COMMAND_LINE_INVALID")
    try:
        return [pointer[index] for index in range(argc.value)]
    finally:
        kernel = ctypes.WinDLL("kernel32")
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        kernel.LocalFree(pointer)


def _ipv4_listeners():
    iphlp = ctypes.WinDLL("iphlpapi")
    function = iphlp.GetExtendedTcpTable
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                         wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    function.restype = wintypes.DWORD
    size = wintypes.DWORD()
    if function(None, ctypes.byref(size), False, 2, 3, 0) not in (0, 122):
        raise WindowsInstallationError("LISTENER_OBSERVATION_FAILED")
    buffer = ctypes.create_string_buffer(size.value)
    if function(buffer, ctypes.byref(size), False, 2, 3, 0) != 0:
        raise WindowsInstallationError("LISTENER_OBSERVATION_FAILED")
    values = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))
    return [(int(values[1 + index * 6 + 1]), socket.ntohs(values[1 + index * 6 + 2] & 0xFFFF),
             int(values[1 + index * 6 + 5])) for index in range(values[0])]


def listener_pids(port):
    """Observe all IPv4 listeners, including wildcard conflicts, without connecting."""
    return sorted({pid for _, observed_port, pid in _ipv4_listeners() if observed_port == port})


def selected_loopback_listeners(pid):
    address = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
    return sorted({port for bound, port, owner in _ipv4_listeners() if bound == address and owner == pid})


def loopback_connection_owner(client, server):
    """Read the kernel's exact established IPv4 client tuple, never HTTP headers.

    A reverse proxy's connection belongs to the proxy. Its loopback address
    alone therefore cannot authenticate a selected local Connector.
    """
    if (not isinstance(client, (tuple, list)) or len(client) != 2
            or not isinstance(server, (tuple, list)) or len(server) != 2
            or client[0] != "127.0.0.1" or server[0] != "127.0.0.1"
            or any(type(v) is not int or not 0 < v < 65536
                   for v in (client[1], server[1]))):
        raise WindowsInstallationError("LOCAL_CONNECTOR_SOCKET_UNPROVEN")
    function = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                        wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    function.restype = wintypes.DWORD
    size = wintypes.DWORD()
    if function(None, ctypes.byref(size), False, 2, 5, 0) not in (0, 122):
        raise WindowsInstallationError("LOCAL_CONNECTOR_SOCKET_UNPROVEN")
    buffer = ctypes.create_string_buffer(size.value)
    if function(buffer, ctypes.byref(size), False, 2, 5, 0) != 0:
        raise WindowsInstallationError("LOCAL_CONNECTOR_SOCKET_UNPROVEN")
    values = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))
    address = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
    owners = {int(values[1 + k * 6 + 5]) for k in range(values[0])
        if (values[1 + k * 6] == 5
            and values[1 + k * 6 + 1] == address
            and socket.ntohs(values[1 + k * 6 + 2] & 0xFFFF) == client[1]
            and values[1 + k * 6 + 3] == address
            and socket.ntohs(values[1 + k * 6 + 4] & 0xFFFF) == server[1])}
    if len(owners) != 1:
        raise WindowsInstallationError("LOCAL_CONNECTOR_SOCKET_UNPROVEN")
    return owners.pop()


def remove_matching_json(path, matches):
    """Compare and delete the SAME file object, blocking concurrent replacement."""
    import win32file
    try:
        handle = win32file.CreateFile(str(path), 0x80000000 | 0x10000,
            1, None, 3, 0x00200000, None)
    except Exception as exc:
        if getattr(exc, "winerror", None) in (2, 3):
            return False
        raise
    try:
        if win32file.GetFileInformationByHandle(handle)[0] & 0x400:
            raise WindowsInstallationError("LOCATOR_REPARSE_REJECTED")
        if win32file.GetFileSize(handle) > 32768:
            return False
        _code, raw = win32file.ReadFile(handle, 32768)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            return False
        if not isinstance(value, dict) or not matches(value):
            return False
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel.SetFileInformationByHandle
        function.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        function.restype = wintypes.BOOL
        disposition = ctypes.c_ubyte(1)
        if not function(int(handle), 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise WindowsInstallationError("LOCATOR_COMPARE_DELETE_FAILED")
        return True
    finally:
        handle.Close()


def task_identity(xml):
    """Canonical configuration identity; running/enabled state is observed separately."""
    root = ET.fromstring(xml)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    for path in ("t:RegistrationInfo/t:Date", "t:RegistrationInfo/t:URI"):
        element = root.find(path, ns)
        if element is not None:
            root.find("t:RegistrationInfo", ns).remove(element)
    enabled = root.find("t:Settings/t:Enabled", ns)
    if enabled is not None:
        enabled.text = "OBSERVED_SEPARATELY"
    # The XML is Scheduler-normalized on first registration. All other fields
    # (including restart/queue/logon/action/principal) remain identity-bound.
    encoded = ET.canonicalize(ET.tostring(root, encoding="unicode"), strip_text=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _is_native_com_dispatch(obj):
    ole = getattr(obj, "_oleobj_", None)
    return ole is not None and type(ole).__name__ == "PyIDispatch"


class Scheduler:
    tunnel_inventory = staticmethod(tunnel_process_inventory)
    _running_guid_lock = threading.Lock()
    _running_guid_paths = {}  # instance_guid -> casefolded task path
    _describe_cache_lock = threading.Lock()
    _describe_cache = {}  # (xml_text, security_descriptor, current_sid, include_def_id) -> observation

    @classmethod
    def _running_item_path(cls, item):
        if _is_native_com_dispatch(item):
            guid = item.InstanceGuid
            with cls._running_guid_lock:
                cached = cls._running_guid_paths.get(guid)
            if cached is not None:
                return cached
            path_cf = item.Path.casefold()
            with cls._running_guid_lock:
                if len(cls._running_guid_paths) >= 256:
                    cls._running_guid_paths.pop(next(iter(cls._running_guid_paths)), None)
                cls._running_guid_paths[guid] = path_cf
            return path_cf
        return item.Path.casefold()

    def __init__(self):
        ensure_cache_context()
        import win32com.client
        self.service = win32com.client.Dispatch("Schedule.Service")
        self.service.Connect()
        self.folder = self.service.GetFolder("\\")

    def task(self, name):
        if not name or "\\" in name or "/" in name:
            raise WindowsInstallationError("TASK_NAME_INVALID")
        try:
            return self.folder.GetTask(name)
        except Exception as exc:
            detail = getattr(exc, "excepinfo", None)
            code = detail[5] if detail else getattr(exc, "hresult", 0)
            if code == -2147024894:
                return None
            raise

    def instances(self, name):
        # Hidden tasks on supported Windows builds can report GetInstances(0)
        # empty while State=Running. Enumerate with TASK_ENUM_HIDDEN and retain
        # only the exact registered task path; never infer absence from count=0.
        target = ("\\" + name).casefold()
        result = []
        for item in self.service.GetRunningTasks(1):
            try:
                if self._running_item_path(item) == target:
                    result.append(item)
            except Exception as exc:
                if not self.instance_has_ended(exc):
                    raise
        return result

    @staticmethod
    def instance_has_ended(exc):
        # SCHED_E_TASK_NOT_RUNNING: COM objects may expire after enumeration,
        # including an unrelated task while collecting this exact task's rows.
        # Access denied and all unknown errors are NOT evidence of absence.
        detail = getattr(exc, 'excepinfo', None)
        return (detail[5] if detail else getattr(exc, 'hresult', None)) == -2147216629

    def observe_many(self, names):
        """One hidden-instance census for named generation roles.

        Keep fresh definitions, ACLs, states and per-instance identities. A
        second call or the retired-absence proof performs its own census.
        """
        names = tuple(dict.fromkeys(names))
        by_path = {("\\" + name).casefold(): name for name in names}
        running = {name: [] for name in names}
        for item in self.service.GetRunningTasks(1):
            try:
                name = by_path.get(self._running_item_path(item))
                if name is not None:
                    running[name].append(item)
            except Exception as exc:
                if not self.instance_has_ended(exc):
                    raise
        rows = {}
        for name in names:
            task = self.task(name)
            if task is None and running[name]:
                raise WindowsInstallationError("TASK_INSTANCE_WITHOUT_DEFINITION")
            rows[name] = self._observe_task(task, lambda name=name: running[name])
        return rows

    def observe(self, name):
        return self._observe_task(self.task(name), lambda: self.instances(name))

    def _observe_task(self, task, running):
        if task is None:
            return None
        try:
            descriptor = task.GetSecurityDescriptor(5)
            definition = task.Definition
        except Exception as exc:
            raise WindowsInstallationError("TASK_DESCRIPTOR_UNKNOWN") from exc
        observation = self.describe(definition, descriptor, _include_definition_identity=True)
        observation["definition_security_valid"] = True
        instances = []
        for instance in running():
            try:
                instances.append({"guid": instance.InstanceGuid,
                    "engine_pid": int(instance.EnginePID), "state": int(instance.State)})
            except Exception as exc:
                if not self.instance_has_ended(exc):
                    raise
        observation.update({"enabled": bool(task.Enabled), "state": int(task.State),
                            "instances": instances})
        return observation

    def observe_retired_absence(self, name):
        """Two-observation absence proof for a retired legacy task.

        Returns True only when exact GetTask(name) proves NOT_FOUND (0x80070002),
        independent GetRunningTasks(TASK_ENUM_HIDDEN) proves zero running instances
        for \\<name>, and a closing GetTask(name) recheck still proves NOT_FOUND.
        Access denied and all non-NOT_FOUND errors propagate to fail closed.
        """
        if self.task(name) is not None:
            return False
        instances = []
        for instance in self.instances(name):
            try:
                instances.append({
                    "guid": instance.InstanceGuid,
                    "engine_pid": int(instance.EnginePID),
                    "state": int(instance.State),
                })
            except Exception as exc:
                if not self.instance_has_ended(exc):
                    raise
        if instances:
            return False
        return self.task(name) is None

    def plan(self, xml):
        definition = self.service.NewTask(0)
        definition.XmlText = xml
        return self.describe(definition)

    def identity_pair(self, name, historical_context):
        task = self.task(name)
        if task is None:
            raise WindowsInstallationError("TASK_DESCRIPTOR_UNKNOWN")
        definition, descriptor = task.Definition, task.GetSecurityDescriptor(5)
        return {"stable_identity": self.describe(definition, descriptor)["identity"],
                "legacy_identity": self.describe(definition, descriptor,
                    _legacy_context=historical_context)["identity"]}

    @staticmethod
    def security_descriptor():
        return "O:%sD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;%s)" % (current_sid(), current_sid())

    @staticmethod
    def _security_semantics(security_descriptor):
        import win32security as security
        descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            security_descriptor or Scheduler.security_descriptor(), 1)
        owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        trusted = {current_sid(), "S-1-5-18", "S-1-5-32-544"}
        if owner not in trusted:
            raise WindowsInstallationError("UNTRUSTED_TASK_OWNER")
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None:
            raise WindowsInstallationError("NULL_TASK_DACL_REJECTED")
        entries = []
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if len(ace) != 3 or ace[0][0] not in (0, 1):
                raise WindowsInstallationError("UNSUPPORTED_TASK_ACE")
            (kind, flags), mask, sid = ace
            sid = security.ConvertSidToStringSid(sid)
            if kind == 0 and not flags & 8 and mask & 0x500d0156 and sid not in trusted:
                raise WindowsInstallationError("CROSS_USER_WRITABLE_TASK")
            entries.append((kind, flags, mask, sid))
        if all(entry[0] == 0 for entry in entries):
            # Scheduler appends a redundant principal read ACE on registration.
            # Union only allow-only DACLs with identical SID/flags. If denies
            # exist, preserve ACE order instead of inventing effective access.
            merged = {}
            for kind, flags, mask, sid in entries:
                key = (kind, flags, sid)
                merged[key] = merged.get(key, 0) | mask
            entries = sorted((kind, flags, mask, sid) for (kind, flags, sid), mask in merged.items())
        return {"owner": owner, "aces": entries}

    @staticmethod
    def describe(definition, security_descriptor=None, *, _legacy_context=None,
                 _include_definition_identity=False):
        can_cache = (
            _legacy_context is None
            and isinstance(security_descriptor, str)
            and _is_native_com_dispatch(definition)
            and account_sid is _account_sid_impl
            and current_sid is _current_sid_impl
        )
        xml_text = None
        cache_key = None
        if can_cache:
            xml_text = definition.XmlText
            if isinstance(xml_text, str):
                cache_key = (
                    xml_text,
                    security_descriptor,
                    current_sid(),
                    bool(_include_definition_identity),
                )
                with Scheduler._describe_cache_lock:
                    cached = Scheduler._describe_cache.get(cache_key)
                if cached is not None:
                    return copy.deepcopy(cached)
        security = Scheduler._security_semantics(security_descriptor)
        actions = list(definition.Actions)
        principal = definition.Principal
        principal_user_id = principal.UserId
        all_literal_sids = isinstance(principal_user_id, str) and principal_user_id.startswith("S-1-")
        observation = {
                "security_owner": security["owner"],
                "principal": account_sid(principal_user_id),
                "logon_type": principal.LogonType,
                "run_level": principal.RunLevel,
                "actions": [{"type": action.Type, "path": task_path_key(action.Path),
                             "arguments": split_command('"placeholder" ' + action.Arguments)[1:],
                             "cwd": task_directory_key(action.WorkingDirectory, _legacy_context)} for action in actions]}
        settings = definition.Settings
        # Scheduler rewrites XML defaults, element order and account spelling on
        # Enabled assignment. Compare normalized API semantics, not that XML.
        semantics = {key: observation[key] for key in
                     ("principal", "logon_type", "run_level", "actions")}
        semantics["security"] = security
        semantics["settings"] = {key: getattr(settings, key) for key in (
            "AllowDemandStart", "AllowHardTerminate", "DisallowStartIfOnBatteries",
            "StopIfGoingOnBatteries", "ExecutionTimeLimit", "Hidden",
            "MultipleInstances", "RestartCount", "RestartInterval",
            "RunOnlyIfIdle", "RunOnlyIfNetworkAvailable", "StartWhenAvailable",
            "WakeToRun", "Priority", "DeleteExpiredTaskAfter")}
        idle = settings.IdleSettings
        network = settings.NetworkSettings
        semantics["idle"] = {key: getattr(idle, key) for key in
                             ("IdleDuration", "WaitTimeout", "StopOnIdleEnd", "RestartOnIdle")}
        semantics["network"] = {key: getattr(network, key) for key in ("Id", "Name")}
        observation["settings"] = semantics["settings"]
        # Preserve all trigger semantics, normalizing only identity spellings.
        tree = ET.fromstring(xml_text if xml_text is not None else definition.XmlText)
        namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
        setting_nodes = tree.find(namespace + 'Settings')
        supported = {'MultipleInstancesPolicy', 'DisallowStartIfOnBatteries', 'StopIfGoingOnBatteries',
            'AllowHardTerminate', 'StartWhenAvailable', 'RunOnlyIfNetworkAvailable', 'IdleSettings',
            'NetworkSettings', 'AllowStartOnDemand', 'Enabled', 'Hidden', 'RunOnlyIfIdle',
            'WakeToRun', 'ExecutionTimeLimit', 'DeleteExpiredTaskAfter', 'Priority',
            'RestartOnFailure', 'UseUnifiedSchedulingEngine', 'DisallowStartOnRemoteAppSession'}
        if setting_nodes is not None:
            if any(node.tag not in {namespace + name for name in supported} for node in setting_nodes):
                raise WindowsInstallationError('TASK_SETTINGS_UNSUPPORTED')
            for name, default in (('UseUnifiedSchedulingEngine', 'false'),
                                  ('DisallowStartOnRemoteAppSession', 'false')):
                node = setting_nodes.find(namespace + name)
                text = default if node is None else node.text
                if text not in ('true', 'false'):
                    raise WindowsInstallationError('TASK_SETTINGS_UNSUPPORTED')
                semantics['settings'][name] = text == 'true'
        triggers = tree.find(namespace + "Triggers")
        if triggers is not None:
            for element in triggers.iter():
                if element.tag == namespace + "UserId" and element.text:
                    if not element.text.startswith("S-1-"):
                        all_literal_sids = False
                    element.text = account_sid(element.text)
            for trigger in triggers:
                if trigger.find(namespace + "Enabled") is None:
                    ET.SubElement(trigger, namespace + "Enabled").text = "true"
                trigger[:] = sorted(trigger, key=lambda node: node.tag)
        semantics["triggers"] = (ET.canonicalize(
            ET.tostring(triggers, encoding="unicode"), strip_text=True) if triggers is not None else "")
        def identity(fields):
            return hashlib.sha256(json.dumps(
                fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        observation["identity"] = identity(semantics)
        if _include_definition_identity:
            # Recovery also names this exact definition under the default descriptor.
            # Acceptance uses the identity bound to the live owner and ACL above.
            semantics["security"] = Scheduler._security_semantics(None)
            observation["definition_identity"] = identity(semantics)
        if cache_key is not None and all_literal_sids:
            with Scheduler._describe_cache_lock:
                if len(Scheduler._describe_cache) >= 64:
                    Scheduler._describe_cache.pop(next(iter(Scheduler._describe_cache)), None)
                Scheduler._describe_cache[cache_key] = copy.deepcopy(observation)
        return observation

    def assert_folder_boundary(self):
        """Allow child creation, not untrusted replacement/security control.

        Scheduler root normally grants authenticated users file-write (create)
        rights. That is not DELETE_CHILD, DELETE, WRITE_DAC or WRITE_OWNER.
        Object-inheritable write grants are checked separately for Task children.
        No permission is repaired here, including filesystem ancestry permissions.
        """
        import win32security as security
        try:
            descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                self.folder.GetSecurityDescriptor(5), 1)
        except Exception as exc:
            raise WindowsInstallationError("TASK_FOLDER_DESCRIPTOR_UNKNOWN") from exc
        trusted = {current_sid(), "S-1-5-18", "S-1-5-32-544"}
        owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        acl = descriptor.GetSecurityDescriptorDacl()
        if owner not in trusted or acl is None:
            raise WindowsInstallationError("TASK_FOLDER_SECURITY_BOUNDARY_CONFLICT")
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if len(ace) != 3 or ace[0][0] not in (0, 1):
                raise WindowsInstallationError("TASK_FOLDER_SECURITY_BOUNDARY_CONFLICT")
            (kind, flags), mask, sid = ace
            sid = security.ConvertSidToStringSid(sid)
            if kind != 0 or sid in trusted:
                continue
            parent_control = not flags & 8 and mask & 0x500d0040
            # CREATOR OWNER inherit-only entries are substituted for the new
            # object's owner, not a grant to an unrelated low-privilege writer.
            child_write = flags & 1 and mask & 0x500d0156 and not (flags & 8 and sid == "S-1-3-0")
            if parent_control or child_write:
                raise WindowsInstallationError("TASK_FOLDER_SECURITY_BOUNDARY_CONFLICT")
        task_directory = Path(os.environ["SYSTEMROOT"]) / "System32" / "Tasks"
        try:
            assert_regular(task_directory)
            for path in path_chain(task_directory):
                assert_acl(path, ancestor=True)
        except WindowsInstallationError:
            raise
        except Exception as exc:
            raise WindowsInstallationError("TASK_FOLDER_BOUNDARY_UNKNOWN") from exc

    def inspect_security_recovery(self, name, xml, identity, *, allow_inherited_registration=False):
        """Read-only security gate shared by coordinator planning and the setter."""
        if self.plan(xml)["identity"] != identity:
            raise WindowsInstallationError("TASK_SECURITY_PLAN_CONFLICT")
        self.assert_folder_boundary()
        before = self.observe(name)
        if not before or before["definition_identity"] != identity:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        if before["identity"] == identity:
            return before  # A previous write completed; do not blindly repeat it.
        if (not allow_inherited_registration or before["enabled"] or before["instances"]
                or before["state"] in (2, 4)):
            raise WindowsInstallationError("TASK_SECURITY_RECOVERY_NOT_AUTHORIZED")
        task = self.task(name)
        if task is None:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        try:
            definition, descriptor = task.Definition, task.GetSecurityDescriptor(5)
        except Exception as exc:
            raise WindowsInstallationError("TASK_DESCRIPTOR_UNKNOWN") from exc
        checked = self.describe(definition, descriptor)
        if (checked["identity"] != before["identity"] or task.Enabled
                or self.describe(definition)["identity"] != identity):
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        # Recognize only the tested inherited-registration policies, not any
        # weak ACL or any trusted-looking owner. Preserve the original target.
        # The owner/creator can be the current user or its Administrators group.
        sid = current_sid()
        inherited = ["O:%sD:(A;ID;0x1f019f;;;BA)(A;ID;0x1f019f;;;SY)"
                     "(A;ID;FA;;;%s)(A;;FR;;;%s)" % (owner, owner, sid)
                     for owner in (sid, "S-1-5-32-544")]
        if checked["identity"] not in {self.describe(definition, sd)["identity"] for sd in inherited}:
            raise WindowsInstallationError("TASK_SECURITY_RECOVERY_PATTERN_UNKNOWN")
        return before

    def reconcile_security(self, name, xml, identity, *, allow_inherited_registration=False):
        """Recheck immediately before path-bound write; never consume an old plan.

        No CAS against noncooperating authorized external writers is promised.
        Post-write conflicts disclose possible effects and never restore an ACL.
        """
        before = self.inspect_security_recovery(name, xml, identity,
            allow_inherited_registration=allow_inherited_registration)
        if before['identity'] == identity:
            return before
        task = self.task(name)
        if task is None:
            raise WindowsInstallationError('TASK_OWNERSHIP_CONFLICT')
        try:
            task.SetSecurityDescriptor(self.security_descriptor(), 0x10)
        except Exception as exc:
            detail = getattr(exc, "excepinfo", None)
            code = detail[5] if detail else getattr(exc, "hresult", getattr(exc, "winerror", None))
            reason = ("TASK_SECURITY_PERMISSION_REQUIRED" if code in (
                5, 1307, 1314, -2147024891, -2147023589, -2147023582)
                      else "TASK_SECURITY_WRITE_OUTCOME_UNKNOWN")
            raise WindowsInstallationError(reason, security_side_effect="POSSIBLE_OR_OBSERVED") from exc
        try:
            after = self.observe(name)  # A fresh Task object, not cached definition.
            self.assert_folder_boundary()
        except Exception as exc:
            raise WindowsInstallationError("POST_WRITE_IDENTITY_UNKNOWN",
                security_side_effect="POSSIBLE_OR_OBSERVED") from exc
        if (not after or after["identity"] != identity or after["enabled"] != before["enabled"]
                or after["instances"] or after["state"] in (2, 4)):
            raise WindowsInstallationError("POST_WRITE_IDENTITY_CONFLICT",
                security_side_effect="POSSIBLE_OR_OBSERVED")
        return after

    def register(self, name, xml, *, expected_identity=None):
        self.assert_folder_boundary()
        before = self.observe(name)
        if (before or {}).get("identity") != expected_identity:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        try:
            self.folder.RegisterTask(name, xml, 2 if before is None else 4,
                                     current_sid(), None, 3, self.security_descriptor())
        except Exception as exc:
            detail = getattr(exc, "excepinfo", None)
            code = detail[5] if detail else getattr(exc, "hresult", getattr(exc, "winerror", None))
            if code in (5, 1307, 1314, -2147024891, -2147023589, -2147023582):
                raise WindowsInstallationError("TASK_REGISTRATION_PERMISSION_REQUIRED") from exc
            raise
        return self.observe(name)

    def enable(self, name, identity, enabled):
        self.assert_folder_boundary()
        if (self.observe(name) or {}).get("identity") != identity:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        self.task(name).Enabled = bool(enabled)
        return self.observe(name)

    def start(self, name, identity):
        if (self.observe(name) or {}).get("identity") != identity:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        return self.task(name).Run(None).InstanceGuid

    def stop_instance(self, name, identity, guid):
        if (self.observe(name) or {}).get("identity") != identity:
            raise WindowsInstallationError("TASK_OWNERSHIP_CONFLICT")
        instances = [item for item in self.instances(name) if item.InstanceGuid == guid]
        if len(instances) != 1:
            raise WindowsInstallationError("TASK_INSTANCE_NOT_FOUND")
        instances[0].Stop()

    def delete(self, name, identity):
        observed = self.observe(name)
        if observed is None:
            return
        if (observed["identity"] != identity or observed["instances"] or observed["enabled"]
                or observed["state"] in (2, 4)):
            raise WindowsInstallationError("TASK_NOT_FENCED_AND_RETIRED")
        self.folder.DeleteTask(name, 0)
