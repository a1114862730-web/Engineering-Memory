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


@pytest.mark.parametrize("layout", ["legacy", "split_setup"])
def test_qi18_lifecycle_passes_explicit_control_root_separately_from_stop_identity(
        tmp_path, monkeypatch, layout):
    roots = _roots(tmp_path)
    if layout == "legacy":
        roots = DistributionRoots.resolve(install_root=roots.install_root,
            resource_root=roots.resource_root, data_root=roots.data_root,
            runtime_root=roots.runtime_root, config_root=roots.runtime_root)
    for name in roots.release_environment():
        monkeypatch.setenv(name, "QI18_PREVIOUS_ROUTING_VALUE")
    control = tmp_path / "qualified-control"
    stop = {"control_root": str(tmp_path / "untrusted-stop-only")}
    seen = {}
    monkeypatch.setattr(mcp_server, "main", lambda args, **kw: seen.update(kw) or 0)
    assert lifecycle.run(roots=roots, storage_layout=layout,
        control_root=control, stop_identity=stop) == 0
    assert seen["installation_control_root"] == control
    assert seen["stop_identity"] is stop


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


















def test_runner_applies_release_roots_and_passes_bounded_stop_file(
        tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    roots.runtime_root.mkdir(parents=True)
    captured = {}
    for name in roots.release_environment():
        # Register every process-wide root with pytest before the runner changes
        # it, so this in-process unit test cannot contaminate later test modules.
        monkeypatch.setenv(name, "TEST_PREVIOUS_VALUE")

    def fake_main(arguments, **kwargs):
        captured["arguments"] = arguments
        captured["root_routes"] = kwargs.get("root_routes")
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

@pytest.mark.parametrize("action", ["status", "start", "stop", "uninstall"])
def test_preselection_api_cannot_claim_or_mutate_an_unbound_owner(tmp_path, monkeypatch, action):
    from console_runtime import installation
    class Unselected:
        def read(self):
            return None
    monkeypatch.setattr(installation, "Installation", Unselected)
    with pytest.raises(lifecycle.GatewayLifecycleError, match="INSTALLATION_SELECTION_REQUIRED"):
        getattr(lifecycle, action)(roots=_roots(tmp_path))


def test_install_requires_external_artifact_anchor_before_any_mutation(tmp_path):
    roots = _roots(tmp_path)
    with pytest.raises(lifecycle.GatewayLifecycleError) as caught:
        lifecycle.install(roots=roots, interpreter=roots.install_root / "python.exe")
    assert caught.value.code == "EXTERNAL_ARTIFACT_ANCHOR_REQUIRED"
    assert not roots.runtime_root.exists()


def test_corrupt_old_lifecycle_state_is_not_absent(tmp_path):
    roots = _roots(tmp_path)
    roots.runtime_root.mkdir(parents=True)
    lifecycle._state_path(roots).write_text("{", encoding="utf-8")
    with pytest.raises(lifecycle.GatewayLifecycleError) as caught:
        lifecycle._read_state(roots)
    assert caught.value.code == "LIFECYCLE_STATE_CORRUPT"
