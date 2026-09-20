"""Silent credential carrier for the official outbound-only tunnel-client."""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

from .generation_convergence import (
    GenerationConvergenceError, attestation_headers,
    require_external_dependencies, runtime_manifest_attestation,
    validate_external_dependencies,
)


DEFAULT_RUNTIME_KEY_FILE = (
    Path.home() / "AppData" / "Roaming" / "tunnel-client" /
    "secrets" / "openai-tunnel-runtime.key")
DEFAULT_ACTOR_CREDENTIAL_TARGET = "EMH/WEB_CHATGPT"
ACTOR_BEARER_ENV = "EMH_WEB_CHATGPT_BEARER"
LOG_FILE = "tunnel-resident.log"
PROFILE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CREDENTIAL_TARGET_PATTERN = re.compile(
    r"^EMH/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOG_FIELDS = frozenset(("profile", "returncode", "error_code"))
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_CHILD_TERMINATION_TIMEOUT_SECONDS = 5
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
    row = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "status": status, **safe}
    path = Path(run_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")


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


def run_tunnel(tunnel_client, profile, runtime_key_file, run_dir, *,
               actor_credential_target=DEFAULT_ACTOR_CREDENTIAL_TARGET,
               external_dependencies=None, doctor=False):
    if not PROFILE_PATTERN.fullmatch(profile or ""):
        raise RuntimeError("tunnel profile is invalid")
    if not CREDENTIAL_TARGET_PATTERN.fullmatch(actor_credential_target or ""):
        raise RuntimeError("actor credential target is invalid")
    executable = Path(tunnel_client).resolve()
    try:
        dependencies = validate_external_dependencies(external_dependencies)
        tunnel = next(item for item in dependencies
                      if item["name"] == "tunnel-client")
        if executable != Path(tunnel["locator"]).resolve():
            raise GenerationConvergenceError(
                "TUNNEL_CLIENT_LOCATOR_MISMATCH")
        require_external_dependencies(dependencies)
    except GenerationConvergenceError as exc:
        raise RuntimeError(exc.code) from exc
    runtime_key = Path(runtime_key_file).resolve()
    expected_runtime_key = DEFAULT_RUNTIME_KEY_FILE.resolve()
    if runtime_key != expected_runtime_key or not runtime_key.is_file():
        raise RuntimeError("tunnel runtime key file is unavailable")
    if runtime_key.is_symlink():
        raise RuntimeError("tunnel runtime key file must not be a symlink")
    actor_credential = read_generic_credential(actor_credential_target)
    environment = os.environ.copy()
    environment.pop("CONTROL_PLANE_API_KEY", None)
    environment.pop("OPENAI_API_KEY", None)
    environment[ACTOR_BEARER_ENV] = "Bearer " + actor_credential
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _log(run_dir, "DOCTOR_STARTING" if doctor else "STARTING", profile=profile)
    try:
        command = ([str(executable), "doctor", "--profile", profile, "--explain"]
                   if doctor else [str(executable), "run", "--profile", profile])
        command.extend([
            "--control-plane.api-key",
            "file:" + str(runtime_key),
            "--mcp.extra-headers",
            "Authorization: env:" + ACTOR_BEARER_ENV,
            "--mcp.discovery-extra-headers",
            "Authorization: env:" + ACTOR_BEARER_ENV,
        ])
        carrier_headers = attestation_headers(runtime_manifest_attestation())
        if not carrier_headers:
            raise RuntimeError("TUNNEL_CARRIER_ATTESTATION_UNAVAILABLE")
        for name, value in sorted(carrier_headers.items()):
            command.extend(["--mcp.extra-headers", "%s: %s" % (name, value),
                            "--mcp.discovery-extra-headers",
                            "%s: %s" % (name, value)])
        if doctor:
            result = subprocess.run(
                command,
                env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags)
            returncode = result.returncode
        else:
            # Bind before spawn so there is no CreateProcess-to-Assign race.
            # The child inherits job membership, but never the job handle.
            _bind_current_process_to_kill_on_close_job()
            process = subprocess.Popen(
                command,
                env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, close_fds=True)
            try:
                returncode = process.wait()
            except BaseException:
                _terminate_spawned_child(process)
                raise
        _log(run_dir, "DOCTOR_EXITED" if doctor else "EXITED",
             profile=profile, returncode=returncode)
        return returncode
    finally:
        environment.pop(ACTOR_BEARER_ENV, None)
        actor_credential = None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="emh-tunnel-resident")
    parser.add_argument("--tunnel-client", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--runtime-key-file",
                        default=str(DEFAULT_RUNTIME_KEY_FILE))
    parser.add_argument("--actor-credential-target",
                        default=DEFAULT_ACTOR_CREDENTIAL_TARGET)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--external-dependency", action="append", required=True)
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args(argv)
    try:
        dependencies = [json.loads(item) for item in args.external_dependency]
        code = run_tunnel(args.tunnel_client, args.profile,
                          args.runtime_key_file, args.run_dir,
                          actor_credential_target=args.actor_credential_target,
                          external_dependencies=dependencies,
                          doctor=args.doctor)
    except Exception as exc:
        _log(args.run_dir, "FAILED", error_code=type(exc).__name__)
        code = 2
    raise SystemExit(code)


if __name__ == "__main__":
    main()
