"""Portable, stdlib-only EMH platform capability probe.

The probe writes only caller-selected output plus scratch objects below the
system temporary directory.  It never imports product code, reads credentials,
dumps the environment, changes Git state, or changes host configuration.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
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


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def _relative_to(path, root):
    try:
        return path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return None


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
            return label if suffix == "." else label + "/" + suffix
    if keep_name and path.name:
        return "<EXTERNAL_EXECUTABLE>/" + path.name
    return "<EXTERNAL>"


def _capability(identifier, status, provider, observed_value=None, evidence=(), errors=()):
    return {
        "id": identifier,
        "status": status,
        "provider": provider,
        "observed_value": observed_value,
        "evidence": list(evidence),
        "errors": list(errors),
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


def _probe_filesystem():
    capabilities = {}
    result = {
        "case_sensitive": None,
        "symlink": "UNKNOWN",
        "writable_temp": False,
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
        except PermissionError:
            result["symlink"] = "UNAVAILABLE"
            capabilities["SYMLINK_CAPABILITY"] = _capability(
                "SYMLINK_CAPABILITY", "UNAVAILABLE", "OS_SYMLINK", False,
                evidence=("SYMLINK_PERMISSION_UNAVAILABLE",))
        except OSError as exc:
            result["symlink"] = "BROKEN"
            capabilities["SYMLINK_CAPABILITY"] = _capability(
                "SYMLINK_CAPABILITY", "BROKEN", "OS_SYMLINK", False,
                errors=(type(exc).__name__.upper(),))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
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
    version = version_result.stdout.strip()
    worktree_result, worktree_error = runner(
        [executable, "-C", str(cwd), "rev-parse", "--is-inside-work-tree"], cwd=cwd)
    if worktree_error:
        repository_state = "UNKNOWN"
    elif worktree_result.returncode == 0 and worktree_result.stdout.strip().lower() == "true":
        repository_state = "INSIDE_WORK_TREE"
    elif worktree_result.returncode == 0:
        bare_result, bare_error = runner(
            [executable, "-C", str(cwd), "rev-parse", "--is-bare-repository"], cwd=cwd)
        repository_state = (
            "BARE_REPOSITORY" if not bare_error and bare_result.returncode == 0
            and bare_result.stdout.strip().lower() == "true" else "NOT_REPOSITORY")
    else:
        repository_state = "NOT_REPOSITORY"
    capability = _capability(
        "GIT_CAPABILITY", "SATISFIED", "GIT_CLI", True,
        ("GIT_VERSION_READ_ONLY", "GIT_REPOSITORY_CLASSIFIED"))
    return capability, {
        "executable": safe_executable,
        "version": version,
        "availability": "SATISFIED",
        "repository_state": repository_state,
    }


def _probe_sqlite():
    try:
        connection = sqlite3.connect(":memory:")
        try:
            value = connection.execute("SELECT 40 + 2").fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return _capability("SQLITE_CAPABILITY", "BROKEN", "PYTHON_SQLITE3",
                           errors=(type(exc).__name__.upper(),))
    passed = value == 42
    return _capability(
        "SQLITE_CAPABILITY", "SATISFIED" if passed else "BROKEN",
        "PYTHON_SQLITE3", sqlite3.sqlite_version, ("IN_MEMORY_QUERY",))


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
    version = platform.version() or "UNKNOWN"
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
    identity_bytes = json.dumps(
        bundle, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    bundle["observation_id"] = "PLATFORM-" + hashlib.sha256(identity_bytes).hexdigest()[:32].upper()
    return bundle


def _write_bundle(bundle, output):
    encoded = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    Path(output).write_text(encoded, encoding="utf-8", newline="\n")
    return encoded


def main(argv=None):
    parser = argparse.ArgumentParser(description="Probe EMH platform capabilities safely")
    parser.add_argument("--evidence-level", choices=EVIDENCE_LEVELS,
                        default="L0_STATIC")
    parser.add_argument("--json", action="store_true", help="write JSON to stdout")
    parser.add_argument("--output", help="write JSON to an existing directory")
    args = parser.parse_args(argv)
    bundle = collect_bundle(args.evidence_level)
    encoded = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        _write_bundle(bundle, args.output)
    if args.json or not args.output:
        sys.stdout.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
