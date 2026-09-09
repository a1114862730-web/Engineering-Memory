"""Portable, stdlib-only EMH platform capability probe.

The probe writes only caller-selected output plus scratch objects below the
system temporary directory.  It never imports product code, reads credentials,
dumps the environment, changes Git state, or changes host configuration.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import hashlib
import importlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


SCHEMA_VERSION = "EMH_PLATFORM_EVIDENCE_BUNDLE_V1"
EVIDENCE_LEVELS = (
    "L0_STATIC",
    "L1_REFERENCE_NATIVE",
    "L2_COMPATIBILITY_ENVIRONMENT",
    "L3_NATIVE_HOSTED",
    "L4_CLEAN_MACHINE_REAL_USER",
)
STATUSES = ("SATISFIED", "UNAVAILABLE", "NOT_APPLICABLE", "BROKEN", "UNKNOWN")
CAPABILITY_IDS = (
    "PLATFORM_IDENTITY",
    "ARCHITECTURE",
    "USER_HOME",
    "USER_CONFIG_LOCATION",
    "TEMP_LOCATION",
    "PATH_SEMANTICS",
    "FILESYSTEM_CASE_SENSITIVITY",
    "FILE_PERMISSION_MODEL",
    "TEMP_READ_WRITE",
    "ATOMIC_REPLACE",
    "PROCESS_SPAWN",
    "EXECUTABLE_DISCOVERY",
    "GIT_CAPABILITY",
    "SQLITE_CAPABILITY",
    "SERVICE_MANAGER_CAPABILITY",
    "SYMLINK_CAPABILITY",
)

_WINDOWS_USER_PATH = re.compile(
    r"(?i)(?:[a-z]:)?[\\/]+Users[\\/]+[^\\/\s\"']+"
    r"(?P<tail>(?:[\\/][^\s\"']*)?)")
_UNC_USER_PATH = re.compile(
    r"(?i)[\\/]{2}[^\\/\s]+[\\/]+Users[\\/]+[^\\/\s\"']+"
    r"(?P<tail>(?:[\\/][^\s\"']*)?)")
_POSIX_USER_PATH = re.compile(
    r"(?i)/(?:home|Users)/[^/\s\"']+(?P<tail>(?:/[^\s\"']*)?)")
_POSIX_ABSOLUTE_PATH = re.compile(r"(?<![A-Za-z0-9>:/])/(?!/)[^\s\"']+")
_WINDOWS_ABSOLUTE_PATH = re.compile(
    r"(?i)(?<![A-Za-z0-9])[a-z]:[\\/][^\s\"']+")
_UNC_PATH = re.compile(r"(?<!:)[\\/]{2}[^\\/\s]+[\\/][^\s\"']+")
_CREDENTIAL_LIKE = re.compile(
    r"(?i)(?:^|[\\/\s_.:=\-])(?:\.ssh|credentials?|secrets?|tokens?|"
    r"password|passwd|private[ _-]?key|authorization|bearer)(?:$|[\\/\s_.:=\-])|"
    r"\b(?:sk|ghp|gho|ghu|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{8,}")
_SSH_URI_IDENTITY = re.compile(
    r"(?i)(?P<prefix>\bssh://)[A-Za-z0-9._-]+@")
_USER_HOST_IDENTITY = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+<>-])[A-Za-z0-9._-]+@"
    r"(?P<host>[A-Za-z0-9.-]+)(?=[:/\s]|$)")
_VERSION_TEXT = re.compile(
    r"(?:REDACTED_METADATA|UNKNOWN|"
    r"(?:(?:Windows|Linux|Darwin|git version) )?"
    r"[0-9][A-Za-z0-9._+~-]*|"
    r"#[0-9]+(?: +(?:[A-Z][A-Z0-9_]*|[A-Z][a-z]{2}|"
    r"[0-9][0-9:+-]*))*)")
_MACHINE_CODE = re.compile(r"[A-Z][A-Z0-9_]*")
_SAFE_EXECUTABLE_NAMES = {
    "git", "git.exe", "python", "python.exe", "python3", "python3.exe",
    "pythonw.exe", "schtasks", "schtasks.exe", "systemctl", "launchctl",
}
_SQLITE_UNSET = object()


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def _relative_to(path, root):
    try:
        return path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return None


def _placeholder_path(label, tail):
    suffix = (tail or "").replace("\\", "/")
    return label + suffix.rstrip(".,;:)")


def _replace_literal_casefold(text, needle, replacement):
    if not needle:
        return text
    return re.sub(re.escape(needle), lambda _match: replacement, text,
                  flags=re.IGNORECASE)


def sanitize_text(value, *, home=None, temp=None, workspace=None):
    """Sanitize one free-form string without depending on the current host OS."""
    text = str(value)
    roots = (
        ("<TEMP>", temp or tempfile.gettempdir()),
        ("<WORKSPACE>", workspace or Path(__file__).resolve().parents[1]),
        ("<HOME>", home or Path.home()),
    )
    for label, root in roots:
        root_text = str(root)
        for spelling in {root_text, root_text.replace("\\", "/")}:
            text = _replace_literal_casefold(text, spelling, label)

    text = _UNC_USER_PATH.sub(
        lambda match: _placeholder_path("<HOME>", match.group("tail")), text)
    text = _WINDOWS_USER_PATH.sub(
        lambda match: _placeholder_path("<HOME>", match.group("tail")), text)
    text = _POSIX_USER_PATH.sub(
        lambda match: _placeholder_path("<HOME>", match.group("tail")), text)
    text = _WINDOWS_ABSOLUTE_PATH.sub("<EXTERNAL>", text)
    text = _UNC_PATH.sub("<EXTERNAL>", text)
    text = _POSIX_ABSOLUTE_PATH.sub("<EXTERNAL>", text)

    text = _SSH_URI_IDENTITY.sub(
        lambda match: match.group("prefix") + "<USER>@", text)
    text = _USER_HOST_IDENTITY.sub(
        lambda match: "<USER>@" + match.group("host"), text)

    identity = Path(home or Path.home()).name
    if identity:
        text = _replace_literal_casefold(text, identity, "<USER>")
    if _CREDENTIAL_LIKE.search(text):
        return "<REDACTED_CREDENTIAL>"
    return text


def sensitive_text_category(value, *, actual_home=None):
    """Return a safe reason code when a string crosses the evidence boundary."""
    text = str(value)
    if actual_home and str(actual_home).casefold() in text.casefold():
        return "REAL_HOME_PATH_FORBIDDEN"
    if (_WINDOWS_USER_PATH.search(text) or _UNC_USER_PATH.search(text)
            or _POSIX_USER_PATH.search(text)):
        return "IDENTIFYING_ABSOLUTE_PATH_FORBIDDEN"
    if _WINDOWS_ABSOLUTE_PATH.search(text) or _UNC_PATH.search(text):
        return "ABSOLUTE_PATH_FORBIDDEN"
    if _POSIX_ABSOLUTE_PATH.search(text):
        return "ABSOLUTE_PATH_FORBIDDEN"
    if _SSH_URI_IDENTITY.search(text) or _USER_HOST_IDENTITY.search(text):
        return "SSH_REMOTE_IDENTITY_FORBIDDEN"
    identity = Path(actual_home or Path.home()).name
    if identity and identity.casefold() in text.casefold():
        return "IDENTITY_SEGMENT_FORBIDDEN"
    if _CREDENTIAL_LIKE.search(text):
        return "CREDENTIAL_LIKE_VALUE_FORBIDDEN"
    return None


def sanitize_serializable(value):
    """Apply the sensitive boundary to every string in a JSON-like value."""
    if isinstance(value, dict):
        return {key: sanitize_serializable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_serializable(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_serializable(item) for item in value]
    if isinstance(value, str):
        return sanitize_text(value)
    return value


def sanitize_version_text(value):
    """Keep machine version syntax while closing arbitrary free-form identity."""
    text = sanitize_text(value)
    return text if _VERSION_TEXT.fullmatch(text) else "REDACTED_METADATA"


def _sanitize_machine_code(value):
    text = sanitize_text(value)
    return text if _MACHINE_CODE.fullmatch(text) else "REDACTED_METADATA"


def sanitize_evidence_bundle(value):
    """Apply field semantics in addition to the host-independent string boundary."""
    bundle = sanitize_serializable(value)
    if not isinstance(bundle, dict):
        return bundle

    platform_data = bundle.get("platform")
    if isinstance(platform_data, dict):
        for field in ("version", "release"):
            if isinstance(platform_data.get(field), str):
                platform_data[field] = sanitize_version_text(platform_data[field])
    runtime_data = bundle.get("runtime")
    if isinstance(runtime_data, dict) and isinstance(runtime_data.get("python"), str):
        runtime_data["python"] = sanitize_version_text(runtime_data["python"])
    git_data = bundle.get("git")
    if isinstance(git_data, dict) and isinstance(git_data.get("version"), str):
        git_data["version"] = sanitize_version_text(git_data["version"])

    capabilities = bundle.get("capabilities")
    if isinstance(capabilities, list):
        for capability in capabilities:
            if not isinstance(capability, dict):
                continue
            if isinstance(capability.get("provider"), str):
                capability["provider"] = _sanitize_machine_code(capability["provider"])
            for field in ("evidence", "errors"):
                if isinstance(capability.get(field), list):
                    capability[field] = [
                        _sanitize_machine_code(item) if isinstance(item, str) else item
                        for item in capability[field]
                    ]
            for field in ("reason_code", "errno_class"):
                if isinstance(capability.get(field), str):
                    capability[field] = _sanitize_machine_code(capability[field])

    for field in ("limitations", "warnings"):
        if isinstance(bundle.get(field), list):
            bundle[field] = [
                _sanitize_machine_code(item) if isinstance(item, str) else item
                for item in bundle[field]
            ]
    return bundle


def sanitize_path(value, *, home=None, temp=None, workspace=None, system_root=None,
                  keep_name=False):
    """Return a semantic path without exposing a username or absolute root."""
    path = Path(value)
    home_path = Path(home or Path.home())
    identity = home_path.name
    anchors = (
        ("<TEMP>", Path(temp or tempfile.gettempdir())),
        ("<WORKSPACE>", Path(workspace or Path(__file__).resolve().parents[1])),
        ("<SYSTEM>", Path(system_root)) if system_root else None,
        ("<HOME>", home_path),
    )
    for item in anchors:
        if item is None:
            continue
        label, root = item
        relative = _relative_to(path, root)
        if relative is not None:
            suffix = relative.as_posix()
            if identity:
                suffix = re.sub(re.escape(identity), "<USER>", suffix,
                                flags=re.IGNORECASE)
            result = label if suffix == "." else label + "/" + suffix
            return sanitize_text(result, home=home_path, temp=temp, workspace=workspace)
    if keep_name and path.name:
        name = re.split(r"[\\/]", str(value))[-1]
        if name.casefold() in _SAFE_EXECUTABLE_NAMES:
            return "<EXTERNAL_EXECUTABLE>/" + name
        return "<EXTERNAL_EXECUTABLE>"
    sanitized = sanitize_text(str(value), home=home_path, temp=temp, workspace=workspace)
    if sanitized.startswith("<"):
        return sanitized
    return "<EXTERNAL>"


def _capability(identifier, status, provider, observed_value=None, evidence=(), errors=(),
                reason_code=None, errno_class=None):
    return {
        "id": identifier,
        "status": status,
        "provider": provider,
        "observed_value": observed_value,
        "evidence": list(evidence),
        "errors": list(errors),
        "reason_code": reason_code,
        "errno_class": errno_class,
    }


def _safe_run(argv, *, cwd, timeout=15):
    try:
        result = subprocess.run(
            argv,
            cwd=str(cwd),
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return result, None
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    except OSError as exc:
        return None, type(exc).__name__.upper()


def _errno_class(exc):
    value = getattr(exc, "errno", None)
    unsupported = {item for item in (
        getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None)) if item is not None}
    permission = {item for item in (
        getattr(errno, "EPERM", None), getattr(errno, "EACCES", None))
        if item is not None}
    if value in unsupported:
        return "KNOWN_UNSUPPORTED"
    if value in permission or isinstance(exc, PermissionError):
        return "PERMISSION_DENIED"
    if value == getattr(errno, "EIO", None):
        return "UNEXPECTED_IO_FAILURE"
    return "OTHER_OS_ERROR"


def _probe_filesystem(*, remover=shutil.rmtree):
    capabilities = {}
    result = {
        "case_sensitive": None,
        "symlink": "UNKNOWN",
        "writable_temp": False,
        "cleanup": {"status": "UNKNOWN", "reason_code": None},
    }
    try:
        scratch = Path(tempfile.mkdtemp(prefix="emh-platform-probe-"))
    except OSError as exc:
        code = type(exc).__name__.upper()
        for identifier in (
                "FILESYSTEM_CASE_SENSITIVITY", "FILE_PERMISSION_MODEL",
                "TEMP_READ_WRITE", "ATOMIC_REPLACE", "SYMLINK_CAPABILITY"):
            capabilities[identifier] = _capability(
                identifier, "BROKEN", "PYTHON_STDLIB", errors=(code,))
        return capabilities, result

    try:
        payload = scratch / "read-write-probe"
        try:
            payload.write_bytes(b"emh-platform-probe")
            result["writable_temp"] = payload.read_bytes() == b"emh-platform-probe"
            status = "SATISFIED" if result["writable_temp"] else "BROKEN"
            capabilities["TEMP_READ_WRITE"] = _capability(
                "TEMP_READ_WRITE", status, "PYTHON_PATHLIB",
                result["writable_temp"], ("TEMP_CREATE_WRITE_READ",))
        except OSError as exc:
            capabilities["TEMP_READ_WRITE"] = _capability(
                "TEMP_READ_WRITE", "BROKEN", "PYTHON_PATHLIB", False,
                errors=(type(exc).__name__.upper(),))

        try:
            lower = scratch / "emh-case-probe"
            lower.write_text("case", encoding="ascii")
            result["case_sensitive"] = not (scratch / "EMH-CASE-PROBE").exists()
            capabilities["FILESYSTEM_CASE_SENSITIVITY"] = _capability(
                "FILESYSTEM_CASE_SENSITIVITY", "SATISFIED", "FILESYSTEM_PROBE",
                result["case_sensitive"], ("ALTERNATE_CASE_LOOKUP",))
        except OSError as exc:
            capabilities["FILESYSTEM_CASE_SENSITIVITY"] = _capability(
                "FILESYSTEM_CASE_SENSITIVITY", "BROKEN", "FILESYSTEM_PROBE",
                errors=(type(exc).__name__.upper(),))

        try:
            source = scratch / "replace-source"
            target = scratch / "replace-target"
            source.write_text("new", encoding="ascii")
            target.write_text("old", encoding="ascii")
            os.replace(source, target)
            replaced = target.read_text(encoding="ascii") == "new" and not source.exists()
            capabilities["ATOMIC_REPLACE"] = _capability(
                "ATOMIC_REPLACE", "SATISFIED" if replaced else "BROKEN",
                "OS_REPLACE", replaced, ("SAME_DIRECTORY_REPLACE",))
        except OSError as exc:
            capabilities["ATOMIC_REPLACE"] = _capability(
                "ATOMIC_REPLACE", "BROKEN", "OS_REPLACE",
                errors=(type(exc).__name__.upper(),))

        permission_provider = (
            "WINDOWS_ACL_WITH_MODE_EMULATION" if os.name == "nt" else "POSIX_MODE_BITS")
        try:
            payload.stat()
            capabilities["FILE_PERMISSION_MODEL"] = _capability(
                "FILE_PERMISSION_MODEL", "SATISFIED", permission_provider,
                permission_provider, ("TEMP_FILE_STAT",))
        except OSError as exc:
            capabilities["FILE_PERMISSION_MODEL"] = _capability(
                "FILE_PERMISSION_MODEL", "BROKEN", permission_provider,
                errors=(type(exc).__name__.upper(),))

        link_target = scratch / "symlink-target"
        link_path = scratch / "symlink-probe"
        try:
            link_target.write_text("target", encoding="ascii")
            os.symlink(link_target, link_path)
            linked = link_path.is_symlink() and link_path.read_text(encoding="ascii") == "target"
            result["symlink"] = "SATISFIED" if linked else "BROKEN"
            capabilities["SYMLINK_CAPABILITY"] = _capability(
                "SYMLINK_CAPABILITY", result["symlink"], "OS_SYMLINK",
                linked, ("TEMP_FILE_SYMLINK",))
        except OSError as exc:
            classification = _errno_class(exc)
            unavailable = classification in ("KNOWN_UNSUPPORTED", "PERMISSION_DENIED")
            result["symlink"] = "UNAVAILABLE" if unavailable else "BROKEN"
            capabilities["SYMLINK_CAPABILITY"] = _capability(
                "SYMLINK_CAPABILITY", result["symlink"], "OS_SYMLINK", False,
                errors=(type(exc).__name__.upper(),),
                reason_code=("SYMLINK_KNOWN_UNAVAILABLE" if unavailable
                             else "SYMLINK_EXECUTION_FAILED"),
                errno_class=classification)
    finally:
        try:
            remover(scratch)
            result["cleanup"] = {"status": "SATISFIED", "reason_code": None}
        except OSError as exc:
            result["cleanup"] = {
                "status": "FAILED",
                "reason_code": "SCRATCH_CLEANUP_%s" % type(exc).__name__.upper(),
            }
    return capabilities, result


def _probe_process():
    try:
        with tempfile.TemporaryDirectory(prefix="emh-platform-child-") as scratch:
            result, error = _safe_run(
                [sys.executable, "-I", "-c", "print('EMH_PLATFORM_CHILD_OK')"],
                cwd=scratch)
    except OSError as exc:
        result, error = None, type(exc).__name__.upper()
    if error:
        return _capability("PROCESS_SPAWN", "BROKEN", "PYTHON_SUBPROCESS",
                           errors=(error,))
    passed = result.returncode == 0 and result.stdout.strip() == "EMH_PLATFORM_CHILD_OK"
    return _capability(
        "PROCESS_SPAWN", "SATISFIED" if passed else "BROKEN",
        "PYTHON_SUBPROCESS_SHELL_FALSE", passed,
        ("ISOLATED_CHILD_PROCESS",),
        () if passed else ("CHILD_PROCESS_NONZERO_OR_OUTPUT_MISMATCH",))


def _probe_git(cwd, *, which=shutil.which, runner=_safe_run):
    executable = which("git")
    if not executable:
        return (
            _capability("GIT_CAPABILITY", "UNAVAILABLE", "PATH_DISCOVERY", False,
                        ("GIT_EXECUTABLE_NOT_FOUND",)),
            {"executable": None, "version": None, "availability": "UNAVAILABLE",
             "repository_state": "UNKNOWN"},
        )
    safe_executable = sanitize_path(executable, system_root=os.environ.get("SYSTEMROOT"),
                                    keep_name=True)
    version_result, error = runner([executable, "--version"], cwd=cwd)
    if error or version_result.returncode != 0:
        return (
            _capability("GIT_CAPABILITY", "BROKEN", "GIT_CLI", False,
                        errors=((error or "GIT_VERSION_NONZERO"),)),
            {"executable": safe_executable, "version": None,
             "availability": "BROKEN", "repository_state": "UNKNOWN"},
        )
    version = sanitize_version_text(version_result.stdout.strip())
    worktree_result, worktree_error = runner(
        [executable, "-C", str(cwd), "rev-parse", "--is-inside-work-tree"], cwd=cwd)
    if worktree_error:
        return (
            _capability("GIT_CAPABILITY", "BROKEN", "GIT_CLI", False,
                        errors=(worktree_error,), reason_code="GIT_REV_PARSE_FAILED",
                        errno_class=("TIMEOUT" if worktree_error == "TIMEOUT"
                                     else "EXECUTION_ERROR")),
            {"executable": safe_executable, "version": version,
             "availability": "BROKEN", "repository_state": "UNKNOWN"},
        )
    if worktree_result.returncode == 0 and worktree_result.stdout.strip().lower() == "true":
        repository_state = "INSIDE_WORK_TREE"
    elif worktree_result.returncode == 0:
        bare_result, bare_error = runner(
            [executable, "-C", str(cwd), "rev-parse", "--is-bare-repository"], cwd=cwd)
        if (not bare_error and bare_result.returncode == 0
                and bare_result.stdout.strip().lower() == "true"):
            repository_state = "BARE_REPOSITORY"
        else:
            return (
                _capability("GIT_CAPABILITY", "BROKEN", "GIT_CLI", False,
                            errors=((bare_error or "GIT_BARE_CLASSIFICATION_FAILED"),),
                            reason_code="GIT_REV_PARSE_FAILED",
                            errno_class=("TIMEOUT" if bare_error == "TIMEOUT"
                                         else "UNEXPECTED_RESULT")),
                {"executable": safe_executable, "version": version,
                 "availability": "BROKEN", "repository_state": "UNKNOWN"},
            )
    else:
        stderr = getattr(worktree_result, "stderr", "") or ""
        if re.search(r"(?i)not a git repository|outside repository", stderr):
            repository_state = "NOT_REPOSITORY"
        else:
            return (
                _capability("GIT_CAPABILITY", "BROKEN", "GIT_CLI", False,
                            errors=("GIT_REV_PARSE_NONZERO",),
                            reason_code="GIT_REV_PARSE_FAILED",
                            errno_class="UNEXPECTED_RESULT"),
                {"executable": safe_executable, "version": version,
                 "availability": "BROKEN", "repository_state": "UNKNOWN"},
            )
    capability = _capability(
        "GIT_CAPABILITY", "SATISFIED", "GIT_CLI", True,
        ("GIT_VERSION_READ_ONLY", "GIT_REPOSITORY_CLASSIFIED"))
    return capability, {
        "executable": safe_executable,
        "version": version,
        "availability": "SATISFIED",
        "repository_state": repository_state,
    }


def _probe_sqlite(module=_SQLITE_UNSET, *, importer=importlib.import_module):
    if module is _SQLITE_UNSET:
        try:
            module = importer("sqlite3")
        except ImportError:
            return _capability(
                "SQLITE_CAPABILITY", "UNAVAILABLE", "PYTHON_SQLITE3", False,
                evidence=("SQLITE_MODULE_NOT_AVAILABLE",),
                reason_code="SQLITE_MODULE_UNAVAILABLE",
                errno_class="MODULE_UNAVAILABLE")
    try:
        connection = module.connect(":memory:")
        try:
            value = connection.execute("SELECT 40 + 2").fetchone()[0]
        finally:
            connection.close()
    except Exception as exc:
        return _capability("SQLITE_CAPABILITY", "BROKEN", "PYTHON_SQLITE3",
                           errors=(type(exc).__name__.upper(),),
                           reason_code="SQLITE_OPERATION_FAILED",
                           errno_class="EXECUTION_ERROR")
    passed = value == 42
    return _capability(
        "SQLITE_CAPABILITY", "SATISFIED" if passed else "BROKEN",
        "PYTHON_SQLITE3", sanitize_text(module.sqlite_version), ("IN_MEMORY_QUERY",),
        reason_code=None if passed else "SQLITE_RESULT_MISMATCH",
        errno_class=None if passed else "UNEXPECTED_RESULT")


def _service_manager(system):
    if system == "Windows":
        observed = "WINDOWS_TASK_SCHEDULER" if shutil.which("schtasks") else "NONE_DETECTED"
    elif system == "Linux":
        observed = (
            "SYSTEMD_ACTIVE" if Path("/run/systemd/system").is_dir()
            else "SYSTEMD_PRESENT_STATE_UNKNOWN" if shutil.which("systemctl")
            else "NONE_DETECTED")
    elif system == "Darwin":
        observed = "LAUNCHD" if shutil.which("launchctl") else "NONE_DETECTED"
    else:
        observed = "NONE_DETECTED"
    status = "SATISFIED" if observed in (
        "WINDOWS_TASK_SCHEDULER", "SYSTEMD_ACTIVE", "LAUNCHD") else "UNKNOWN"
    capability = _capability(
        "SERVICE_MANAGER_CAPABILITY", status, observed, observed,
        ("READ_ONLY_SERVICE_MANAGER_DISCOVERY",))
    return capability, {"observed": observed}


def _config_location(system):
    if system == "Windows":
        return "WINDOWS_USER_CONFIG", "<HOME>/AppData/Local/emh"
    if system == "Darwin":
        return "MACOS_USER_CONFIG", "<HOME>/Library/Application Support/emh"
    if os.environ.get("XDG_CONFIG_HOME"):
        return "XDG_CONFIG_HOME", "<USER_CONFIG>/emh"
    return "XDG_DEFAULT_CONFIG", "<HOME>/.config/emh"


def collect_bundle(evidence_level, *, cwd=None, observed_at=None):
    if evidence_level not in EVIDENCE_LEVELS:
        raise ValueError("INVALID_EVIDENCE_LEVEL")
    cwd = Path(cwd or Path.cwd())
    system = platform.system() or "UNKNOWN"
    release = platform.release() or "UNKNOWN"
    version = sanitize_version_text(platform.version() or "UNKNOWN")
    architecture = platform.machine() or "UNKNOWN"
    observed_at = observed_at or _utc_now()

    capabilities = {
        "PLATFORM_IDENTITY": _capability(
            "PLATFORM_IDENTITY", "SATISFIED", "PYTHON_PLATFORM", system,
            ("PLATFORM_SYSTEM", "PLATFORM_RELEASE")),
        "ARCHITECTURE": _capability(
            "ARCHITECTURE", "SATISFIED" if architecture != "UNKNOWN" else "UNKNOWN",
            "PYTHON_PLATFORM", architecture, ("PLATFORM_MACHINE",)),
        "USER_HOME": _capability(
            "USER_HOME", "SATISFIED", "PYTHON_PATHLIB", "<HOME>",
            ("HOME_PATH_CLASSIFIED_NOT_RECORDED",)),
        "TEMP_LOCATION": _capability(
            "TEMP_LOCATION", "SATISFIED", "PYTHON_TEMPFILE", "<TEMP>",
            ("SYSTEM_TEMP_CLASSIFIED_NOT_RECORDED",)),
        "PATH_SEMANTICS": _capability(
            "PATH_SEMANTICS", "SATISFIED", "PYTHON_OS",
            "separator=%s;path_list_separator=%s" % (repr(os.sep), repr(os.pathsep)),
            ("OS_PATH_SEPARATORS",)),
    }
    config_provider, config_value = _config_location(system)
    capabilities["USER_CONFIG_LOCATION"] = _capability(
        "USER_CONFIG_LOCATION", "SATISFIED", config_provider, config_value,
        ("CONFIG_PATH_CLASSIFIED_NOT_RECORDED",))

    filesystem_capabilities, filesystem = _probe_filesystem()
    capabilities.update(filesystem_capabilities)
    capabilities["PROCESS_SPAWN"] = _probe_process()
    executable = sanitize_path(
        sys.executable, system_root=os.environ.get("SYSTEMROOT"), keep_name=True)
    capabilities["EXECUTABLE_DISCOVERY"] = _capability(
        "EXECUTABLE_DISCOVERY", "SATISFIED" if Path(sys.executable).is_file() else "BROKEN",
        "PYTHON_SYS_EXECUTABLE", executable, ("CURRENT_INTERPRETER_FILE",))
    git_capability, git = _probe_git(cwd)
    capabilities["GIT_CAPABILITY"] = git_capability
    capabilities["SQLITE_CAPABILITY"] = _probe_sqlite()
    service_capability, service_manager = _service_manager(system)
    capabilities["SERVICE_MANAGER_CAPABILITY"] = service_capability

    bundle = {
        "schema_version": SCHEMA_VERSION,
        "observation_id": "PENDING",
        "observed_at": observed_at,
        "evidence_level": evidence_level,
        "platform": {
            "os": system,
            "version": version,
            "release": release,
            "architecture": architecture,
        },
        "runtime": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
        },
        "environment": {
            "home": "<HOME>",
            "temp": "<TEMP>",
            "cwd": sanitize_path(cwd),
            "path_separator": os.sep,
        },
        "capabilities": [capabilities[name] for name in CAPABILITY_IDS],
        "git": git,
        "filesystem": filesystem,
        "service_manager": service_manager,
        "limitations": [
            "CAPABILITY_OBSERVATION_IS_NOT_PRODUCT_SUPPORT",
            "L2_IS_NOT_NATIVE_PRODUCT_ACCEPTANCE" if evidence_level == "L2_COMPATIBILITY_ENVIRONMENT"
            else "CLEAN_MACHINE_LIFECYCLE_NOT_OBSERVED",
        ],
        "warnings": [],
    }
    if filesystem["cleanup"]["status"] == "FAILED":
        bundle["warnings"].append(filesystem["cleanup"]["reason_code"])
    bundle = sanitize_evidence_bundle(bundle)
    identity_bytes = json.dumps(
        bundle, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    bundle["observation_id"] = "PLATFORM-" + hashlib.sha256(identity_bytes).hexdigest()[:32].upper()
    return bundle


def _write_bundle(bundle, output):
    encoded = json.dumps(
        sanitize_evidence_bundle(bundle), ensure_ascii=False, indent=2, sort_keys=True
    ) + "\n"
    Path(output).write_text(encoded, encoding="utf-8", newline="\n")
    return encoded


def main(argv=None):
    parser = argparse.ArgumentParser(description="Probe EMH platform capabilities safely")
    parser.add_argument("--evidence-level", choices=EVIDENCE_LEVELS,
                        default="L0_STATIC")
    parser.add_argument("--json", action="store_true", help="write JSON to stdout")
    parser.add_argument("--output", help="write JSON to an existing directory")
    args = parser.parse_args(argv)
    try:
        bundle = collect_bundle(args.evidence_level)
        encoded = json.dumps(
            sanitize_evidence_bundle(bundle), ensure_ascii=False, indent=2,
            sort_keys=True) + "\n"
        if args.output:
            _write_bundle(bundle, args.output)
        if args.json or not args.output:
            sys.stdout.write(encoded)
        return 0
    except Exception as exc:
        payload = {
            "status": "HARNESS_FAILURE",
            "code": "PROBE_EXECUTION_FAILED",
            "category": type(exc).__name__.upper(),
            "errno": getattr(exc, "errno", None),
        }
        sys.stderr.write(json.dumps(payload, sort_keys=True) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
