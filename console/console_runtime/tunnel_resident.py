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


def run_tunnel(tunnel_client, profile, runtime_key_file, run_dir, *,
               actor_credential_target=DEFAULT_ACTOR_CREDENTIAL_TARGET,
               doctor=False):
    if not PROFILE_PATTERN.fullmatch(profile or ""):
        raise RuntimeError("tunnel profile is invalid")
    if not CREDENTIAL_TARGET_PATTERN.fullmatch(actor_credential_target or ""):
        raise RuntimeError("actor credential target is invalid")
    executable = Path(tunnel_client).resolve()
    if not executable.is_file():
        raise RuntimeError("tunnel-client executable is unavailable")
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
        result = subprocess.run(
            command,
            env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags)
        _log(run_dir, "DOCTOR_EXITED" if doctor else "EXITED",
             profile=profile, returncode=result.returncode)
        return result.returncode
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
    parser.add_argument("--doctor", action="store_true")
    args = parser.parse_args(argv)
    try:
        code = run_tunnel(args.tunnel_client, args.profile,
                          args.runtime_key_file, args.run_dir,
                          actor_credential_target=args.actor_credential_target,
                          doctor=args.doctor)
    except Exception as exc:
        _log(args.run_dir, "FAILED", error_code=type(exc).__name__)
        code = 2
    raise SystemExit(code)


if __name__ == "__main__":
    main()
