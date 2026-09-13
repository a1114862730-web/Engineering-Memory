import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import time

import pytest


REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY / "console"))

from console_runtime import gateway_lifecycle as lifecycle  # noqa: E402
from console_runtime import mcp_server  # noqa: E402
from console_runtime.distribution import DistributionRoots  # noqa: E402


def _roots(tmp_path):
    install = tmp_path / "Program Files" / "EngineeringMemory"
    state = tmp_path / "Local AppData" / "EngineeringMemory" / "state"
    install.mkdir(parents=True)
    (install / "python.exe").write_bytes(b"python")
    (install / "pythonw.exe").write_bytes(b"pythonw")
    (install / "schema" / "v0.1").mkdir(parents=True)
    return DistributionRoots.resolve(
        install_root=install, resource_root=install,
        data_root=state / "data", runtime_root=state / "run",
        config_root=state / "config")


def _state(roots, port=8790):
    return {
        "schema_version": lifecycle.SCHEMA_VERSION,
        "task_name": lifecycle.TASK_NAME,
        "endpoint": "http://127.0.0.1:%d/mcp" % port,
        "port": port,
        "roots": roots.as_dict(),
        "interpreter": str(roots.install_root / "python.exe"),
        "mechanism": "WINDOWS_TASK_SCHEDULER",
        "autostart": True,
        "graceful_stop": "STOP_FILE_TO_UVICORN_SHOULD_EXIT",
    }


def _write_state(roots, port=8790):
    roots.runtime_root.mkdir(parents=True, exist_ok=True)
    lifecycle._atomic_json(lifecycle._state_path(roots), _state(roots, port))


def test_install_registers_current_user_task_and_external_runtime_state(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    commands = []

    def fake_schtasks(arguments):
        commands.append(list(arguments))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lifecycle.os, "name", "nt")
    monkeypatch.setattr(lifecycle, "_schtasks", fake_schtasks)
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: None)
    monkeypatch.setattr(lifecycle, "_listener_ready", lambda _port: False)
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": False, "matches": False, "instance_id": None})
    monkeypatch.setattr(lifecycle, "_probe_private_runtime", lambda *_: None)
    monkeypatch.setenv("USERDOMAIN", "CLEANVM")
    monkeypatch.setenv("USERNAME", "r6user")

    result = lifecycle.install(
        roots=roots, interpreter=roots.install_root / "python.exe")

    assert result["status"] == "INSTALLED_STOPPED"
    assert commands[0][0:2] == ["/Create", "/XML"]
    assert commands[0][-3:] == ["/TN", lifecycle.TASK_NAME, "/F"]
    xml_path = lifecycle._control_dir(roots) / "task-mcp-gateway.xml"
    xml = xml_path.read_text(encoding="utf-16")
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml
    assert "<AllowHardTerminate>false</AllowHardTerminate>" in xml
    assert "<LogonTrigger>" in xml and "CLEANVM\\r6user" in xml
    assert "console_runtime.gateway_lifecycle" in xml
    assert str(roots.runtime_root) in xml
    assert str(roots.install_root / "pythonw.exe") in xml
    assert str(roots.install_root / "pythonw.exe") != sys.executable
    state = json.loads(lifecycle._state_path(roots).read_text(encoding="utf-8"))
    assert state == _state(roots)
    assert not lifecycle._state_path(roots).is_relative_to(roots.install_root)


def test_private_runtime_probe_uses_only_artifact_pythonw(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lifecycle.subprocess, "run", fake_run)

    lifecycle._probe_private_runtime(
        roots.install_root / "pythonw.exe", roots.install_root)

    assert captured["command"][0] == str(roots.install_root / "pythonw.exe")
    assert captured["command"][1:3] == ["-I", "-B"]
    assert captured["kwargs"]["cwd"] == str(roots.install_root)
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["stdin"] is lifecycle.subprocess.DEVNULL
    assert sys.executable not in captured["command"]


def test_private_runtime_probe_blocks_before_registration_on_import_failure(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    monkeypatch.setattr(
        lifecycle.subprocess, "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1))

    with pytest.raises(lifecycle.GatewayLifecycleError) as captured:
        lifecycle._probe_private_runtime(
            roots.install_root / "pythonw.exe", roots.install_root)

    assert captured.value.code == "PRIVATE_RUNTIME_PROBE_FAILED"


def test_status_reports_pid_listener_and_task_as_one_runtime(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: True)
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: 4242)
    monkeypatch.setattr(lifecycle, "_listener_ready", lambda port: port == 8790)
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": True, "matches": True,
        "instance_id": "EMH_LOCAL_USER_DEFAULT"})

    result = lifecycle.status(roots=roots)

    assert result["status"] == "RUNNING"
    assert result["pid"] == 4242
    assert result["endpoint"] == "http://127.0.0.1:8790/mcp"
    assert result["task_registered"] is True
    assert result["task_name"] == "EMH-MCP-Gateway"
    assert result["locator_matches"] is True
    assert result["instance_id"] == "EMH_LOCAL_USER_DEFAULT"


def test_fresh_user_absent_state_reports_not_installed(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: False)
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: None)
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": False, "matches": False, "instance_id": None})

    result = lifecycle.status(roots=roots)

    assert result["status"] == "NOT_INSTALLED"
    assert result["installed"] is False
    assert roots.runtime_root.exists() is False


def test_live_pid_and_listener_with_wrong_locator_is_degraded(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: True)
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: 4242)
    monkeypatch.setattr(lifecycle, "_listener_ready", lambda _port: True)
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": True, "matches": False, "instance_id": "OTHER"})

    result = lifecycle.status(roots=roots)

    assert result["status"] == "DEGRADED"
    assert result["locator_matches"] is False


def test_start_uses_registered_task_and_waits_for_listener(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    calls = []
    snapshots = iter((
        {"status": "INSTALLED_STOPPED"},
        {"status": "RUNNING"},
        {"status": "RUNNING", "pid": 7},
    ))
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: True)
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": False, "matches": False, "instance_id": None})
    monkeypatch.setattr(lifecycle, "_runtime_snapshot", lambda *_: next(snapshots))
    monkeypatch.setattr(
        lifecycle, "_schtasks",
        lambda args: calls.append(args) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        lifecycle, "_wait_for", lambda predicate, _timeout: predicate())

    result = lifecycle.start(roots=roots, wait_seconds=1)

    assert calls == [["/Run", "/TN", lifecycle.TASK_NAME]]
    assert result["status"] == "RUNNING"


def test_stop_requests_graceful_exit_without_task_end_or_process_kill(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    pids = iter((4242, None, None))
    listeners = iter((False, False))
    task_calls = []
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: next(pids))
    monkeypatch.setattr(lifecycle, "_listener_ready", lambda _port: next(listeners))
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: True)
    monkeypatch.setattr(
        lifecycle, "_wait_for", lambda predicate, _timeout: predicate())
    monkeypatch.setattr(
        lifecycle, "_schtasks",
        lambda args: task_calls.append(args) or SimpleNamespace(returncode=0))

    result = lifecycle.stop(roots=roots, wait_seconds=1)

    request = json.loads(lifecycle._stop_path(roots).read_text(encoding="utf-8"))
    assert request["request"] == "GRACEFUL_STOP"
    assert result["status"] == "INSTALLED_STOPPED"
    assert task_calls == []


def test_stop_timeout_fails_closed_without_forced_termination(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    task_calls = []
    monkeypatch.setattr(lifecycle, "_runtime_pid", lambda _roots: 4242)
    monkeypatch.setattr(lifecycle, "_listener_ready", lambda _port: True)
    monkeypatch.setattr(lifecycle, "_wait_for", lambda _predicate, _timeout: False)
    monkeypatch.setattr(
        lifecycle, "_schtasks",
        lambda args: task_calls.append(args) or SimpleNamespace(returncode=0))

    with pytest.raises(lifecycle.GatewayLifecycleError) as captured:
        lifecycle.stop(roots=roots, wait_seconds=0.01)

    assert captured.value.code == "GRACEFUL_STOP_TIMEOUT"
    assert task_calls == []


def test_uninstall_removes_only_carrier_state_and_preserves_product_data(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _write_state(roots)
    control = lifecycle._control_dir(roots)
    control.mkdir(parents=True)
    (control / "task-mcp-gateway.xml").write_text("task", encoding="utf-8")
    canonical = roots.data_root / "canonical-main" / "events.jsonl"
    credential = roots.config_root / "actor-credential-reference.json"
    canonical.parent.mkdir(parents=True)
    credential.parent.mkdir(parents=True)
    canonical.write_text("canonical", encoding="utf-8")
    credential.write_text("reference-only", encoding="utf-8")
    registered = {"value": True}

    monkeypatch.setattr(lifecycle, "stop", lambda **_kwargs: {})
    monkeypatch.setattr(lifecycle, "_remove_matching_locator", lambda _state: None)
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: registered["value"])
    monkeypatch.setattr(lifecycle, "_locator_snapshot", lambda *_: {
        "present": False, "matches": False, "instance_id": None})

    def fake_schtasks(arguments):
        if arguments[0] == "/Delete":
            registered["value"] = False
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lifecycle, "_schtasks", fake_schtasks)

    result = lifecycle.uninstall(roots=roots, wait_seconds=1)

    assert result["status"] == "NOT_INSTALLED"
    assert canonical.read_text(encoding="utf-8") == "canonical"
    assert credential.read_text(encoding="utf-8") == "reference-only"
    assert not lifecycle._state_path(roots).exists()
    assert not control.exists()


def test_uninstall_fails_closed_for_orphaned_task_without_state(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    monkeypatch.setattr(lifecycle, "_task_exists", lambda: True)

    with pytest.raises(lifecycle.GatewayLifecycleError) as captured:
        lifecycle.uninstall(roots=roots)

    assert captured.value.code == "LIFECYCLE_STATE_MISSING"


def test_runner_applies_release_roots_and_passes_bounded_stop_file(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    roots.runtime_root.mkdir(parents=True)
    captured = {}
    for name in roots.release_environment():
        # Register every process-wide root with pytest before the runner changes
        # it, so this in-process unit test cannot contaminate later test modules.
        monkeypatch.setenv(name, "TEST_PREVIOUS_VALUE")

    def fake_main(arguments):
        captured["arguments"] = arguments
        return 0

    monkeypatch.setattr(mcp_server, "main", fake_main)

    assert lifecycle.run(roots=roots, port=8123) == 0
    assert os.environ["EMH_INSTALL_ROOT"] == str(roots.install_root)
    assert os.environ["EMH_RUN_DIR"] == str(roots.runtime_root)
    assert captured["arguments"][-2:] == [
        "--delegation-mode", "CONFIRM_ON_HIGH_IMPACT"]
    stop_index = captured["arguments"].index("--stop-file")
    assert Path(captured["arguments"][stop_index + 1]).parent == roots.runtime_root


def test_uvicorn_stop_file_sets_should_exit_and_is_consumed(tmp_path, monkeypatch):
    stop_file = tmp_path / "run" / lifecycle.STOP_FILE
    stop_file.parent.mkdir()
    stop_file.write_text("request", encoding="utf-8")
    observed = {}

    class FakeConfig:
        def __init__(self, app, **kwargs):
            observed["config"] = (app, kwargs)

    class FakeServer:
        def __init__(self, _config):
            self.should_exit = False
            observed["server"] = self

        def run(self):
            deadline = time.monotonic() + 2
            while not self.should_exit and time.monotonic() < deadline:
                time.sleep(0.01)

    monkeypatch.setitem(
        sys.modules, "uvicorn",
        SimpleNamespace(Config=FakeConfig, Server=FakeServer))

    mcp_server._run_uvicorn(
        object(), host="127.0.0.1", port=8790, stop_file=stop_file)

    assert observed["server"].should_exit is True
    assert stop_file.exists() is False


def test_cli_exposes_closed_lifecycle_action_set():
    from emh import build_parser
    parser = build_parser()
    for action in ("install", "status", "start", "stop", "uninstall"):
        args = parser.parse_args([
            "gateway-lifecycle", action, "--state-root", r"C:\state"])
        assert args.gateway_lifecycle_action == action
