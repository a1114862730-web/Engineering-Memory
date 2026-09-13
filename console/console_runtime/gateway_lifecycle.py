"""Artifact-shipped, current-user lifecycle for the loopback MCP Gateway."""
import argparse
import ctypes
import getpass
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid
from xml.sax.saxutils import escape

from .distribution import (
    DistributionMode, DistributionRoots, resolve_carrier,
    standard_discovery_locator_path,
)
from .paths import ResolvedEmhRoots


SCHEMA_VERSION = "EMH_GATEWAY_LIFECYCLE_V1"
TASK_NAME = "EMH-MCP-Gateway"
STATE_FILE = "gateway-lifecycle.json"
PID_FILE = "mcp-gateway.pid"
STOP_FILE = "gateway-stop.request"
CONTROL_DIR = "gateway-lifecycle"


class GatewayLifecycleError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _atomic_json(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    try:
        temporary.write_text(
            json.dumps(body, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n",
            encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _safe_directory(path, *, create=False):
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir() or path.is_symlink():
        raise GatewayLifecycleError(
            "UNSAFE_RUNTIME_DIRECTORY", "runtime path must be a regular directory")
    attributes = getattr(path.stat(), "st_file_attributes", 0)
    if attributes & getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise GatewayLifecycleError(
            "UNSAFE_RUNTIME_DIRECTORY", "runtime path must not be a reparse point")


def _resolve_roots(*, state_root, install_root, resource_root=None,
                   data_root=None, config_root=None, run_root=None):
    resolved = ResolvedEmhRoots.resolve(
        state_root=state_root, install_root=install_root,
        resource_root=resource_root or install_root, data_root=data_root,
        config_root=config_root, run_root=run_root)
    return resolved, DistributionRoots.resolve(
        install_root=resolved.install_root,
        resource_root=resolved.resource_root,
        data_root=resolved.data_root,
        runtime_root=resolved.run_root,
        config_root=resolved.config_root)


def _state_path(roots):
    return roots.runtime_root / STATE_FILE


def _control_dir(roots):
    return roots.runtime_root / CONTROL_DIR


def _stop_path(roots):
    return roots.runtime_root / STOP_FILE


def _read_state(roots):
    try:
        body = json.loads(_state_path(roots).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    required = {
        "schema_version", "task_name", "endpoint", "port", "roots",
        "interpreter", "mechanism", "autostart", "graceful_stop",
    }
    if (not isinstance(body, dict) or set(body) != required
            or body.get("schema_version") != SCHEMA_VERSION
            or body.get("task_name") != TASK_NAME
            or body.get("roots") != roots.as_dict()
            or not isinstance(body.get("port"), int)
            or body.get("endpoint") != "http://127.0.0.1:%d/mcp" % body.get("port", 0)
            or body.get("mechanism") != "WINDOWS_TASK_SCHEDULER"
            or body.get("graceful_stop") != "STOP_FILE_TO_UVICORN_SHOULD_EXIT"):
        raise GatewayLifecycleError(
            "LIFECYCLE_STATE_INVALID", "lifecycle state failed closed validation")
    return body


def _schtasks(arguments):
    try:
        return subprocess.run(
            ["schtasks.exe", *arguments], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            shell=False, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GatewayLifecycleError(
            "TASK_SCHEDULER_UNAVAILABLE", "Windows Task Scheduler is unavailable") from exc


def _task_exists():
    return _schtasks(["/Query", "/TN", TASK_NAME]).returncode == 0


def _process_exists(pid):
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return False
        ctypes.windll.kernel32.CloseHandle(process)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _runtime_pid(roots):
    try:
        value = (roots.runtime_root / PID_FILE).read_text(
            encoding="ascii").strip()
        pid = int(value)
    except (OSError, ValueError):
        return None
    return pid if _process_exists(pid) else None


def _listener_ready(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def _locator_snapshot(roots, state):
    if state is None:
        return {"present": False, "matches": False, "instance_id": None}
    from .mcp_server import read_discovery_locator
    locator = read_discovery_locator(
        locator_path=standard_discovery_locator_path())
    present = locator.get("installed") is True
    cli_entry = locator.get("cli_entry")
    matches = (
        present
        and locator.get("instance_id") == "EMH_LOCAL_USER_DEFAULT"
        and locator.get("gateway") == state["endpoint"]
        and isinstance(cli_entry, str)
        and Path(cli_entry).resolve(strict=False)
        == (roots.install_root / "console" / "emh.py").resolve(strict=False)
    )
    return {
        "present": present,
        "matches": matches,
        "instance_id": locator.get("instance_id") if present else None,
    }


def _runtime_snapshot(roots, state):
    task_registered = _task_exists()
    pid = _runtime_pid(roots)
    listener = bool(state and _listener_ready(state["port"]))
    locator = _locator_snapshot(roots, state)
    running = pid is not None and listener and locator["matches"]
    if not state and not task_registered:
        lifecycle_status = "NOT_INSTALLED"
    elif task_registered and not pid and not listener:
        lifecycle_status = "INSTALLED_STOPPED"
    elif task_registered and running:
        lifecycle_status = "RUNNING"
    else:
        lifecycle_status = "DEGRADED"
    return {
        "schema_version": SCHEMA_VERSION,
        "status": lifecycle_status,
        "installed": state is not None and task_registered,
        "task_name": TASK_NAME,
        "task_registered": task_registered,
        "mechanism": "WINDOWS_TASK_SCHEDULER" if state else None,
        "process_running": pid is not None,
        "listener_ready": listener,
        "pid": pid,
        "endpoint": state.get("endpoint") if state else None,
        "interpreter": state.get("interpreter") if state else None,
        "locator_present": locator["present"],
        "locator_matches": locator["matches"],
        "instance_id": locator["instance_id"],
        "autostart": bool(state and state.get("autostart")),
        "graceful_stop": bool(state),
    }


def _wait_for(predicate, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


def _current_user():
    username = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return "%s\\%s" % (domain, username) if domain else username


def _task_xml(*, user, pythonw, arguments, working_directory):
    values = {
        "user": escape(user), "pythonw": escape(str(pythonw)),
        "arguments": escape(subprocess.list2cmdline(arguments)),
        "working_directory": escape(str(working_directory)),
    }
    return """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Author>{user}</Author></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>false</AllowHardTerminate><StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable><Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Enabled>true</Enabled>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{pythonw}</Command><Arguments>{arguments}</Arguments><WorkingDirectory>{working_directory}</WorkingDirectory></Exec></Actions>
</Task>
""".format(**values)


def _probe_private_runtime(pythonw, install_root):
    try:
        result = subprocess.run(
            [str(pythonw), "-I", "-B", "-c",
             "import mcp,uvicorn,jsonschema,referencing;"
             "import console_runtime.gateway_lifecycle"],
            cwd=str(install_root), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            shell=False, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GatewayLifecycleError(
            "PRIVATE_RUNTIME_PROBE_FAILED",
            "private Gateway runtime could not be executed") from exc
    if result.returncode != 0:
        raise GatewayLifecycleError(
            "PRIVATE_RUNTIME_PROBE_FAILED",
            "private Gateway runtime dependency closure is incomplete")


def install(*, roots, interpreter, port=8790,
            delegation_mode="CONFIRM_ON_HIGH_IMPACT"):
    if os.name != "nt":
        raise GatewayLifecycleError("WINDOWS_REQUIRED", "Gateway lifecycle requires Windows")
    if not 1 <= int(port) <= 65535:
        raise GatewayLifecycleError("PORT_INVALID", "port must be in [1, 65535]")
    if not roots.install_root.is_dir() or not roots.resource_root.is_dir():
        raise GatewayLifecycleError(
            "PRODUCT_ROOT_MISSING", "install and resource roots must already exist")
    _safe_directory(roots.runtime_root, create=True)
    control = _control_dir(roots)
    _safe_directory(control, create=True)
    if _runtime_pid(roots) is not None:
        raise GatewayLifecycleError(
            "GATEWAY_RUNNING", "stop the current Gateway before reinstalling")

    spec = resolve_carrier(
        "GATEWAY", roots=roots, interpreter=interpreter,
        mode=DistributionMode.RELEASE)
    pythonw = spec.executable.with_name("pythonw.exe")
    if not pythonw.is_file():
        raise GatewayLifecycleError(
            "PRIVATE_PYTHONW_MISSING", "private pythonw.exe is required")
    _probe_private_runtime(pythonw, roots.install_root)
    run_arguments = [
        "-I", "-B", "-m", "console_runtime.gateway_lifecycle", "run",
        "--install-root", str(roots.install_root),
        "--resource-root", str(roots.resource_root),
        "--data-root", str(roots.data_root),
        "--runtime-root", str(roots.runtime_root),
        "--config-root", str(roots.config_root),
        "--port", str(int(port)), "--delegation-mode", delegation_mode,
    ]
    xml_path = control / "task-mcp-gateway.xml"
    xml_path.write_text(_task_xml(
        user=_current_user(), pythonw=pythonw, arguments=run_arguments,
        working_directory=roots.install_root), encoding="utf-16")
    created = _schtasks(["/Create", "/XML", str(xml_path),
                        "/TN", TASK_NAME, "/F"])
    if created.returncode != 0:
        raise GatewayLifecycleError(
            "TASK_REGISTRATION_FAILED", "Gateway task registration failed")
    state = {
        "schema_version": SCHEMA_VERSION,
        "task_name": TASK_NAME,
        "endpoint": "http://127.0.0.1:%d/mcp" % int(port),
        "port": int(port),
        "roots": roots.as_dict(),
        "interpreter": str(spec.executable),
        "mechanism": "WINDOWS_TASK_SCHEDULER",
        "autostart": True,
        "graceful_stop": "STOP_FILE_TO_UVICORN_SHOULD_EXIT",
    }
    _atomic_json(_state_path(roots), state)
    return _runtime_snapshot(roots, state)


def status(*, roots):
    return _runtime_snapshot(roots, _read_state(roots))


def start(*, roots, wait_seconds=30):
    state = _read_state(roots)
    if state is None or not _task_exists():
        raise GatewayLifecycleError("GATEWAY_NOT_INSTALLED", "Gateway is not installed")
    snapshot = _runtime_snapshot(roots, state)
    if snapshot["status"] == "RUNNING":
        return snapshot
    stop_file = _stop_path(roots)
    if stop_file.exists():
        stop_file.unlink()
    started = _schtasks(["/Run", "/TN", TASK_NAME])
    if started.returncode != 0:
        raise GatewayLifecycleError("TASK_START_FAILED", "Gateway task did not start")
    if not _wait_for(
            lambda: _runtime_snapshot(roots, state)["status"] == "RUNNING",
            wait_seconds):
        raise GatewayLifecycleError(
            "GATEWAY_START_TIMEOUT", "Gateway did not become ready before timeout")
    return _runtime_snapshot(roots, state)


def stop(*, roots, wait_seconds=30):
    state = _read_state(roots)
    if state is None:
        raise GatewayLifecycleError("GATEWAY_NOT_INSTALLED", "Gateway is not installed")
    if _runtime_pid(roots) is None and not _listener_ready(state["port"]):
        return _runtime_snapshot(roots, state)
    _atomic_json(_stop_path(roots), {
        "schema_version": SCHEMA_VERSION,
        "request": "GRACEFUL_STOP",
    })
    if not _wait_for(
            lambda: (_runtime_pid(roots) is None
                     and not _listener_ready(state["port"])), wait_seconds):
        raise GatewayLifecycleError(
            "GRACEFUL_STOP_TIMEOUT",
            "Gateway did not stop gracefully; no forced termination was attempted")
    return _runtime_snapshot(roots, state)


def _remove_matching_locator(state):
    path = standard_discovery_locator_path()
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if (body.get("instance_id") == "EMH_LOCAL_USER_DEFAULT"
            and body.get("gateway") == state["endpoint"]):
        path.unlink()


def uninstall(*, roots, wait_seconds=30):
    state = _read_state(roots)
    if state is None:
        if _task_exists():
            raise GatewayLifecycleError(
                "LIFECYCLE_STATE_MISSING",
                "registered Gateway task has no validated lifecycle state")
        return _runtime_snapshot(roots, None)
    stop(roots=roots, wait_seconds=wait_seconds)
    deleted = _schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    if deleted.returncode != 0 and _task_exists():
        raise GatewayLifecycleError(
            "TASK_DELETE_FAILED", "Gateway task deletion failed")
    _remove_matching_locator(state)
    for path in (
            _state_path(roots), _stop_path(roots),
            _control_dir(roots) / "task-mcp-gateway.xml"):
        if path.exists():
            path.unlink()
    control = _control_dir(roots)
    if control.is_dir() and not any(control.iterdir()):
        control.rmdir()
    return _runtime_snapshot(roots, None)


def run(*, roots, port=8790,
        delegation_mode="CONFIRM_ON_HIGH_IMPACT"):
    for name, value in roots.release_environment().items():
        os.environ[name] = value
    stop_file = _stop_path(roots)
    if stop_file.exists():
        stop_file.unlink()
    from . import mcp_server
    return mcp_server.main([
        "--host", "127.0.0.1", "--port", str(int(port)),
        "--canonical-root", str(roots.data_root / "canonical-main"),
        "--run-dir", str(roots.runtime_root),
        "--readmodel-dir", str(roots.data_root / "readmodel" / "generated-v0.1"),
        "--stop-file", str(stop_file),
        "--delegation-mode", delegation_mode,
    ])


def execute(action, *, state_root, install_root, resource_root=None,
            data_root=None, config_root=None, run_root=None, interpreter=None,
            port=8790, delegation_mode="CONFIRM_ON_HIGH_IMPACT",
            wait_seconds=30):
    _resolved, roots = _resolve_roots(
        state_root=state_root, install_root=install_root,
        resource_root=resource_root, data_root=data_root,
        config_root=config_root, run_root=run_root)
    interpreter = interpreter or roots.install_root / "python.exe"
    functions = {
        "install": lambda: install(
            roots=roots, interpreter=interpreter, port=port,
            delegation_mode=delegation_mode),
        "status": lambda: status(roots=roots),
        "start": lambda: start(roots=roots, wait_seconds=wait_seconds),
        "stop": lambda: stop(roots=roots, wait_seconds=wait_seconds),
        "uninstall": lambda: uninstall(roots=roots, wait_seconds=wait_seconds),
    }
    if action not in functions:
        raise GatewayLifecycleError("ACTION_INVALID", "unsupported lifecycle action")
    return functions[action]()


def _parser():
    parser = argparse.ArgumentParser(prog="emh-gateway-lifecycle")
    sub = parser.add_subparsers(dest="action", required=True)
    run_parser = sub.add_parser("run", help=argparse.SUPPRESS)
    for name in ("install-root", "resource-root", "data-root",
                 "runtime-root", "config-root"):
        run_parser.add_argument("--" + name, required=True)
    run_parser.add_argument("--port", type=int, default=8790)
    run_parser.add_argument(
        "--delegation-mode",
        choices=("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT"),
        default="CONFIRM_ON_HIGH_IMPACT")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    roots = DistributionRoots.resolve(
        install_root=args.install_root, resource_root=args.resource_root,
        data_root=args.data_root, runtime_root=args.runtime_root,
        config_root=args.config_root)
    try:
        run(roots=roots, port=args.port, delegation_mode=args.delegation_mode)
    except GatewayLifecycleError:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
