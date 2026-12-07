"""Silent credential carrier for the official outbound-only tunnel-client."""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time
import traceback
from contextvars import ContextVar
from ctypes import wintypes
from pathlib import Path

from .generation_convergence import (
    GenerationConvergenceError, attestation_headers,
    external_dependency_contract_sha256, guarded_external_dependencies,
    require_bundled_cloudflared, require_runtime_carrier_members,
    runtime_manifest_attestation, validate_external_dependencies,
)


DEFAULT_RUNTIME_KEY_FILE = (
    Path.home() / "AppData" / "Roaming" / "tunnel-client" /
    "secrets" / "openai-tunnel-runtime.key")
DEFAULT_ACTOR_CREDENTIAL_TARGET = "EMH/WEB_CHATGPT"
ACTOR_BEARER_ENV = "EMH_WEB_CHATGPT_BEARER"
LOG_FILE = "tunnel-resident.log"
RUNTIME_ATTESTATION_FILE = "tunnel-generation.json"
PROFILE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CREDENTIAL_TARGET_PATTERN = re.compile(
    r"^EMH/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOG_FIELDS = frozenset(("profile", "returncode", "error_code", "stage", "reason_code", "frames"))
_STARTUP_STAGE = ContextVar("tunnel_startup_stage", default="UNKNOWN")
_STARTUP_STAGES = frozenset(("UNKNOWN", "CONTROL_CONTEXT", "ROLE_ADMISSION",
    "CARRIER_ATTESTATION", "CARRIER_MEMBERS", "DEPENDENCIES", "KEY_LOCATION",
    "DEPENDENCY_GUARD", "ACTOR_CREDENTIAL", "CHILD_COMMAND", "CHILD_START",
    "RUNTIME_WITNESS", "CHILD_WAIT", "COMPLETE"))
_FAILURE_TYPES = frozenset(("WriterAlreadyActiveError", "InstallationError",
    "WindowsInstallationError", "RecoveryContractError", "GenerationConvergenceError",
    "RuntimeError", "OSError", "ValueError", "TypeError", "PermissionError",
    "FileNotFoundError", "SecurityError"))
_FAILURE_REASONS = frozenset(("UPGRADE_ENTRY_TIMEOUT", "UPGRADE_ENTRY_TIMEOUT_INVALID",
    "UPGRADE_ENTRY_REVOKED", "UPGRADE_ENTRY_INSTANCE_CHANGED", "UPGRADE_RUNTIME_NOT_READY",
    "RESTART_ENTRY_TASK_IDENTITY_INVALID", "RESTART_ENTRY_ROOTS_MISMATCH",
    "CONTROL_LOCK_NOT_REENTRANT", "CONTROL_RECORD_LOCKED", "CONTROL_RECORD_BUSY",
    "RESTART_POLICY_ABSENT", "ROOT_RELOCATION_ENTRY_CONTROLLER_NOT_RETAINED"))
_FRAME_FILES = frozenset(["console/console_runtime/" + name for name in (
    "tunnel_resident.py", "committed_upgrade.py", "same_selection_recovery.py",
    "restart_policy.py", "root_relocation.py", "installation.py", "windows_installation.py")] +
    ["runtime/writer_lock.py"])
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_CHILD_TERMINATION_TIMEOUT_SECONDS = 5
_MAX_ANCESTRY_DEPTH = 8
_PROCESS_LIFETIME_JOB_HANDLE = None


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", wintypes.LPVOID), ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_generic_credential(target):
    if sys.platform != "win32":
        raise RuntimeError("Windows Credential Manager is required")
    advapi = ctypes.WinDLL("Advapi32.dll")
    cred_read = advapi.CredReadW
    cred_read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    cred_read.restype = wintypes.BOOL
    cred_free = advapi.CredFree
    cred_free.argtypes = [wintypes.LPVOID]
    pointer = ctypes.POINTER(CREDENTIALW)()
    if not cred_read(target, 1, 0, ctypes.byref(pointer)):  # CRED_TYPE_GENERIC
        raise RuntimeError("tunnel runtime credential is unavailable")
    try:
        credential = pointer.contents
        raw = ctypes.string_at(
            credential.CredentialBlob, credential.CredentialBlobSize)
        value = raw.decode("utf-16-le").rstrip("\x00")
        if not value:
            raise RuntimeError("tunnel runtime credential is empty")
        return value
    finally:
        cred_free(pointer)


def _log(run_dir, status, **fields):
    # Keep the log schema closed.  In particular, never serialize a child
    # environment or exception message: either can contain the runtime key.
    safe = {key: value for key, value in fields.items() if key in _LOG_FIELDS}
    if "stage" in safe:
        safe["stage"] = safe["stage"] if safe["stage"] in _STARTUP_STAGES else "UNKNOWN"
    if "reason_code" in safe:
        safe["reason_code"] = (safe["reason_code"] if safe["reason_code"] in
            _FAILURE_REASONS | {"WRITER_ALREADY_ACTIVE"} else "UNCLASSIFIED")
    if "frames" in safe:
        safe["frames"] = [{"file": row["file"], "line": row["line"]}
            for row in safe["frames"] if isinstance(row, dict)
            and row.get("file") in _FRAME_FILES and type(row.get("line")) is int
            and 0 < row["line"] < 10000000][-6:]
    row = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "status": status, **safe}
    path = Path(run_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")


def _startup_failure(exc):
    """Closed diagnostic facts only; never format an exception or read source."""
    safe = {"error_code": "Exception", "stage": "UNKNOWN",
            "reason_code": "UNCLASSIFIED", "frames": []}
    try:
        kind = type(exc).__name__
        safe["error_code"] = kind if kind in _FAILURE_TYPES else "Exception"
        stage = _STARTUP_STAGE.get()
        safe["stage"] = stage if stage in _STARTUP_STAGES else "UNKNOWN"
        reason = getattr(exc, "code", None)
        if isinstance(reason, str) and reason in _FAILURE_REASONS:
            safe["reason_code"] = reason
        elif kind == "WriterAlreadyActiveError":
            safe["reason_code"] = "WRITER_ALREADY_ACTIVE"
        root = Path(__file__).absolute().parents[2]
        known = {os.path.normcase(os.path.abspath(root / name)): name for name in _FRAME_FILES}
        # extract_tb would consult linecache for arbitrary traceback filenames.
        for index, (frame, line) in enumerate(traceback.walk_tb(exc.__traceback__)):
            if index >= 32:
                break
            name = known.get(os.path.normcase(os.path.abspath(frame.f_code.co_filename)))
            if name is not None:
                safe["frames"].append({"file": name, "line": int(line)})
        safe["frames"] = safe["frames"][-6:]
    except Exception:
        pass
    return safe


def _record_startup_failure(run_dir, exc):
    # Diagnostic I/O must not replace the original failure or its exit status.
    try:
        _log(run_dir, "FAILED", **_startup_failure(exc))
    except Exception:
        pass


def _load_job_api():
    if sys.platform != "win32":
        raise RuntimeError("Windows Job Objects are required")
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _last_windows_error():
    return ctypes.WinError(ctypes.get_last_error())


def _bind_current_process_to_kill_on_close_job():
    """Bind this wrapper and all future children to its process lifetime."""
    global _PROCESS_LIFETIME_JOB_HANDLE
    if _PROCESS_LIFETIME_JOB_HANDLE is not None:
        raise RuntimeError("process lifetime job is already initialized")
    kernel32 = _load_job_api()
    job_handle = kernel32.CreateJobObjectW(None, None)
    if not job_handle:
        raise _last_windows_error()
    try:
        limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        if not kernel32.SetInformationJobObject(
                job_handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits), ctypes.sizeof(limits)):
            raise _last_windows_error()
        if not kernel32.AssignProcessToJobObject(
                job_handle, kernel32.GetCurrentProcess()):
            raise _last_windows_error()
    except BaseException:
        kernel32.CloseHandle(job_handle)
        raise
    # CreateJobObjectW(NULL, NULL) returns a non-inheritable handle.  Keep the
    # sole handle open for the wrapper process lifetime: closing it here would
    # also kill this wrapper, while process termination closes it in the kernel
    # and atomically terminates every process in the nested job.
    _PROCESS_LIFETIME_JOB_HANDLE = job_handle


def _terminate_spawned_child(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_CHILD_TERMINATION_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=_CHILD_TERMINATION_TIMEOUT_SECONDS)


def _path_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _validate_carrier_generation(expected_generation, selected_runtime_root):
    if (not isinstance(expected_generation, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_generation)
            or not selected_runtime_root):
        raise RuntimeError("TUNNEL_CARRIER_GENERATION_REQUIRED")
    selected = Path(selected_runtime_root)
    carrier_root = Path(__file__).resolve().parents[2]
    if (not selected.is_absolute()
            or _path_key(selected) != _path_key(carrier_root)):
        raise RuntimeError("TUNNEL_CARRIER_ROOT_MISMATCH")
    attestation = runtime_manifest_attestation(selected)
    if (attestation.get("status") != "ATTESTED"
            or attestation.get("carrier_generation") != expected_generation):
        raise RuntimeError("TUNNEL_CARRIER_GENERATION_MISMATCH")
    return attestation


def _child_process_identity(pid):
    """Observe one live process incarnation from the OS, never from a caller."""
    from . import windows_installation as windows
    try:
        handle = windows.ProcessHandle(int(pid))
    except (windows.ProcessNotRunning, windows.WindowsInstallationError, OSError):
        return None
    try:
        identity = handle.identity()
    finally:
        handle.handle.Close()
    try:
        parent = windows.process_details(int(pid))["parent_pid"]
    except (windows.WindowsInstallationError, OSError):
        parent = None
    identity["parent_pid"] = parent
    return identity


def _observe_child_identity(pid, *, expected_executable, expected_parent_pid):
    """Prove that one live child process really is the accepted executable.

    Both the executable path and the OS-reported parent are taken from the OS.
    A caller-supplied pid can therefore never be presented as the accepted
    dependency, and an unrelated process that merely holds the pid cannot pass.
    """
    identity = _child_process_identity(pid)
    if identity is None:
        return None
    if _path_key(identity.get("executable")) != _path_key(expected_executable):
        return None
    if identity.get("parent_pid") != int(expected_parent_pid):
        return None
    return identity


def _observe_spawned_child(pid, *, dependencies):
    """Bind the spawned tunnel-client child incarnation from the OS.

    The child must report this wrapper as its parent and must run exactly the
    accepted tunnel-client executable.  Cloudflared is not observed here: it is
    a component bundled inside this binary, proven separately through the
    binary's own mechanical inspection surface.
    """
    client_identity = _observe_child_identity(
        pid,
        expected_executable=Path(next(
            item["locator"] for item in dependencies
            if item["name"] == "tunnel-client")),
        expected_parent_pid=os.getpid())
    if client_identity is None:
        raise RuntimeError("TUNNEL_CHILD_IDENTITY_UNAVAILABLE")
    return client_identity


def _descendant_pids(root_pid):
    """Bounded breadth of the live process tree below one pid."""
    import win32com.client
    try:
        rows = list(win32com.client.GetObject("winmgmts:").ExecQuery(
            "SELECT ProcessId,ParentProcessId FROM Win32_Process"))
    except Exception:  # noqa: BLE001 - enumeration failure denies, never widens
        return []
    children = {}
    for row in rows:
        children.setdefault(int(row.ParentProcessId), []).append(int(row.ProcessId))
    found = []
    frontier = [int(root_pid)]
    for _ in range(_MAX_ANCESTRY_DEPTH):
        nxt = []
        for pid in frontier:
            for child in children.get(pid, []):
                if child not in found:
                    found.append(child)
                    nxt.append(child)
        if not nxt:
            break
        frontier = nxt
    return found


def _write_runtime_attestation(run_dir, *, generation_id, dependencies,
                               dependency_root, client_identity,
                               bundled_cloudflared):
    from . import windows_installation as windows
    wrapper_pid = os.getpid()
    handle = windows.ProcessHandle(wrapper_pid)
    try:
        wrapper_creation_time = handle.identity()["creation_time"]
    finally:
        handle.handle.Close()
    if int(client_identity["pid"]) == wrapper_pid:
        raise RuntimeError("TUNNEL_CHILD_IDENTITY_IS_WRAPPER")
    row = {
        "version": "EMH_TUNNEL_RUNTIME_ATTESTATION_V3",
        "wrapper_pid": wrapper_pid,
        "wrapper_creation_time": wrapper_creation_time,
        "child_pid": int(client_identity["pid"]),
        "child_identity": dict(client_identity),
        # The Cloudflared actually in use: a component bundled inside the
        # executed tunnel-client, observed from that binary, never a standalone
        # file elsewhere on disk.
        "bundled_cloudflared": dict(bundled_cloudflared),
        # Write-time containment witness, kept for audit only: the walked chain
        # contains short-lived intermediates (cmd.exe/conhost.exe) that need not
        # survive, so it is deliberately not an acceptance criterion.
        "child_ancestry": ([int(client_identity["parent_pid"])]
                           if client_identity.get("parent_pid") else []),
        "generation_id": generation_id,
        "external_dependency_contract_sha256":
            external_dependency_contract_sha256(dependencies),
        "external_dependency_root": str(Path(dependency_root)),
    }
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / RUNTIME_ATTESTATION_FILE
    temporary = directory / (".%s.%s.tmp" % (
        RUNTIME_ATTESTATION_FILE, os.getpid()))
    raw = (json.dumps(row, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with temporary.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return row


def _remove_runtime_attestation(run_dir, expected):
    path = Path(run_dir) / RUNTIME_ATTESTATION_FILE
    try:
        raw = path.read_bytes()
        if len(raw) > 4096 or json.loads(raw.decode("utf-8")) != expected:
            return
        path.unlink()
    except (FileNotFoundError, OSError, UnicodeError, ValueError):
        return


def _require_carrier_members(selected_runtime_root, manifest_sha256):
    """Verify the selected runtime's actual bytes; a named seam for isolation."""
    return require_runtime_carrier_members(
        selected_runtime_root, manifest_sha256=manifest_sha256)


def run_tunnel(tunnel_client, profile, runtime_key_file, run_dir, *,
               actor_credential_target=DEFAULT_ACTOR_CREDENTIAL_TARGET,
               external_dependencies=None, external_dependency_root=None,
               expected_generation=None, selected_runtime_root=None,
               carrier_manifest_sha256=None, bundled_cloudflared=None,
               doctor=False, installation_control_root=None):
    if not PROFILE_PATTERN.fullmatch(profile or ""):
        raise RuntimeError("tunnel profile is invalid")
    if not CREDENTIAL_TARGET_PATTERN.fullmatch(actor_credential_target or ""):
        raise RuntimeError("actor credential target is invalid")
    from .same_selection_recovery import admit_entry
    _STARTUP_STAGE.set("ROLE_ADMISSION")
    permit = admit_entry("tunnel", control_root=installation_control_root,
        run_root=run_dir, selected_runtime_root=selected_runtime_root)
    _STARTUP_STAGE.set("CARRIER_ATTESTATION")
    _validate_carrier_generation(expected_generation, selected_runtime_root)
    # Metadata equality is not runtime identity: prove the actual materialized
    # carrier bytes before any dependency execution, child spawn or MATCH
    # publication.  Every failure here is fail-closed.
    try:
        _STARTUP_STAGE.set("CARRIER_MEMBERS")
        _require_carrier_members(selected_runtime_root, carrier_manifest_sha256)
    except GenerationConvergenceError as exc:
        raise RuntimeError(exc.code) from exc
    except OSError as exc:
        raise RuntimeError("TUNNEL_CARRIER_VERIFICATION_UNAVAILABLE") from exc
    executable = Path(tunnel_client)
    try:
        _STARTUP_STAGE.set("DEPENDENCIES")
        dependencies = validate_external_dependencies(external_dependencies)
        tunnel = next(item for item in dependencies
                      if item["name"] == "tunnel-client")
        if _path_key(executable) != _path_key(tunnel["locator"]):
            raise GenerationConvergenceError(
                "TUNNEL_CLIENT_LOCATOR_MISMATCH")
        # The Cloudflared in use is the component bundled inside this executed
        # binary; an unrelated standalone cloudflared.exe is never consulted.
        observed_bundled = require_bundled_cloudflared(
            executable, bundled_cloudflared)
    except GenerationConvergenceError as exc:
        raise RuntimeError(exc.code) from exc
    _STARTUP_STAGE.set("KEY_LOCATION")
    runtime_key = Path(runtime_key_file).resolve()
    expected_runtime_key = DEFAULT_RUNTIME_KEY_FILE.resolve()
    if runtime_key != expected_runtime_key or not runtime_key.is_file():
        raise RuntimeError("tunnel runtime key file is unavailable")
    if runtime_key.is_symlink():
        raise RuntimeError("tunnel runtime key file must not be a symlink")
    try:
        _STARTUP_STAGE.set("DEPENDENCY_GUARD")
        with guarded_external_dependencies(
                dependencies,
                dependency_root=external_dependency_root):
            if permit:
                permit.check()
            _STARTUP_STAGE.set("ACTOR_CREDENTIAL")
            actor_credential = read_generic_credential(actor_credential_target)
            environment = os.environ.copy()
            environment.pop("CONTROL_PLANE_API_KEY", None)
            environment.pop("OPENAI_API_KEY", None)
            environment[ACTOR_BEARER_ENV] = "Bearer " + actor_credential
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _log(run_dir, "DOCTOR_STARTING" if doctor else "STARTING",
                 profile=profile)
            try:
                _STARTUP_STAGE.set("CHILD_COMMAND")
                command = ([str(executable), "doctor", "--profile", profile,
                            "--explain"] if doctor else
                           [str(executable), "run", "--profile", profile])
                command.extend([
                    "--control-plane.api-key",
                    "file:" + str(runtime_key),
                    "--mcp.extra-headers",
                    "Authorization: env:" + ACTOR_BEARER_ENV,
                    "--mcp.discovery-extra-headers",
                    "Authorization: env:" + ACTOR_BEARER_ENV,
                ])
                carrier_headers = attestation_headers(
                    runtime_manifest_attestation(selected_runtime_root))
                if not carrier_headers:
                    raise RuntimeError("TUNNEL_CARRIER_ATTESTATION_UNAVAILABLE")
                for name, value in sorted(carrier_headers.items()):
                    command.extend([
                        "--mcp.extra-headers", "%s: %s" % (name, value),
                        "--mcp.discovery-extra-headers",
                        "%s: %s" % (name, value)])
                runtime_attestation = None
                if doctor:
                    from contextlib import nullcontext
                    _STARTUP_STAGE.set("CHILD_START")
                    with permit.guarded() if permit else nullcontext():
                        result = subprocess.run(
                            command,
                            env=environment, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags)
                    returncode = result.returncode
                else:
                    # Bind before spawn so there is no CreateProcess-to-Assign race.
                    # The child inherits job membership, but never the job handle.
                    from contextlib import nullcontext
                    _STARTUP_STAGE.set("CHILD_START")
                    with permit.guarded() if permit else nullcontext():
                        _bind_current_process_to_kill_on_close_job()
                        process = subprocess.Popen(
                            command,
                            env=environment, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags, close_fds=True)
                    # Observe the accepted child incarnation from the OS; neither
                    # pid nor path is ever trusted from the caller.  Publication
                    # happens only after a complete identity is observed.
                    try:
                        client_identity = _observe_spawned_child(
                            process.pid, dependencies=dependencies)
                        _STARTUP_STAGE.set("RUNTIME_WITNESS")
                        with permit.guarded() if permit else nullcontext():
                            runtime_attestation = _write_runtime_attestation(
                                run_dir, generation_id=expected_generation,
                                dependencies=dependencies,
                                dependency_root=external_dependency_root,
                                client_identity=client_identity,
                                bundled_cloudflared=observed_bundled)
                        _STARTUP_STAGE.set("CHILD_WAIT")
                        returncode = process.wait()
                    except BaseException:
                        _terminate_spawned_child(process)
                        raise
                    finally:
                        _remove_runtime_attestation(
                            run_dir, runtime_attestation)
                _log(run_dir, "DOCTOR_EXITED" if doctor else "EXITED",
                     profile=profile, returncode=returncode)
                return returncode
            finally:
                environment.pop(ACTOR_BEARER_ENV, None)
                actor_credential = None
    except GenerationConvergenceError as exc:
        raise RuntimeError(exc.code) from exc


def main(argv=None):
    parser = argparse.ArgumentParser(prog="emh-tunnel-resident")
    parser.add_argument("--tunnel-client", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--runtime-key-file",
                        default=str(DEFAULT_RUNTIME_KEY_FILE))
    parser.add_argument("--actor-credential-target",
                        default=DEFAULT_ACTOR_CREDENTIAL_TARGET)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--installation-control-root", default=None)
    parser.add_argument("--selected-runtime-root", required=True)
    parser.add_argument("--control-root", required=True)
    parser.add_argument("--expected-generation", required=True)
    parser.add_argument("--carrier-manifest-sha256", required=True)
    parser.add_argument("--bundled-cloudflared", required=True,
                        help="reviewed identity of the Cloudflared bundled "
                             "inside tunnel-client, as JSON")
    parser.add_argument("--external-dependency-root", required=True)
    parser.add_argument("--external-dependency", action="append", required=True)
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args(argv)
    stage_token = _STARTUP_STAGE.set("CONTROL_CONTEXT")
    try:
        from .windows_installation import ensure_cache_context, path_guard
        from .installation import read_record, require_no_migration_intent, RECORD, _roots
        control = Path(args.control_root)
        with path_guard(control):
            record = require_no_migration_intent(read_record(control / RECORD))
            selected = record and record.get("current")
            if (not selected or _path_key(_roots(selected).install_root) !=
                    _path_key(args.selected_runtime_root)
                    or selected["artifact"]["manifest_sha256"] != args.carrier_manifest_sha256):
                raise RuntimeError("TUNNEL_SELECTED_CONTROL_MISMATCH")
            ensure_cache_context(control_root=control)
        dependencies = [json.loads(item) for item in args.external_dependency]
        bundled_cloudflared = json.loads(args.bundled_cloudflared)
        code = run_tunnel(args.tunnel_client, args.profile,
                          args.runtime_key_file, args.run_dir,
                          actor_credential_target=args.actor_credential_target,
                          external_dependencies=dependencies,
                          external_dependency_root=args.external_dependency_root,
                          expected_generation=args.expected_generation,
                          selected_runtime_root=args.selected_runtime_root,
                          carrier_manifest_sha256=args.carrier_manifest_sha256,
                          bundled_cloudflared=bundled_cloudflared,
                          installation_control_root=args.installation_control_root,
                          doctor=args.doctor)
    except Exception as exc:
        _record_startup_failure(args.run_dir, exc)
        code = 2
    finally:
        _STARTUP_STAGE.reset(stage_token)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
