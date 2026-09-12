"""Windows background Git children must not allocate visible consoles."""

from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime import projects, receipt_gateway, receipt_producer  # noqa: E402
from console_runtime.distribution import (  # noqa: E402
    DistributionMode, DistributionRoots, resolve_carrier,
)
from ingestion.adapters import git_file  # noqa: E402


EXPECTED_BACKGROUND_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HEAD = "a" * 40


def _capturing_run(calls, *, returncode=0, stdout="", stderr=""):
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, returncode, stdout, stderr)

    return run


def _assert_background_flags(calls):
    assert len(calls) == 1
    assert calls[0][1]["creationflags"] == EXPECTED_BACKGROUND_FLAGS


def test_project_worktree_git_probe_is_background_safe(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(projects.subprocess, "run", _capturing_run(
        calls, stdout=str(tmp_path)))

    assert projects._git(tmp_path, "rev-parse", "--show-toplevel") == str(
        tmp_path)
    _assert_background_flags(calls)


def test_background_flag_preserves_git_failure_diagnostics(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(projects.subprocess, "run", _capturing_run(
        calls, returncode=7, stderr="mechanical failure"))

    with pytest.raises(projects.ProjectResolutionError,
                       match="GIT_WORKTREE_PROBE_FAILED"):
        projects._git(tmp_path, "rev-parse", "HEAD")
    _assert_background_flags(calls)


def test_receipt_input_compiler_git_probe_is_background_safe(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(receipt_producer.subprocess, "run", _capturing_run(
        calls, stdout=HEAD + "\n"))

    assert receipt_producer.ReceiptInputCompiler._git(
        tmp_path, "rev-parse", "HEAD") == HEAD + "\n"
    _assert_background_flags(calls)


def test_legacy_receipt_producer_git_probe_is_background_safe(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(receipt_producer.subprocess, "run", _capturing_run(
        calls, stdout=HEAD + "\n"))

    producer = receipt_producer.ReceiptProducer(tmp_path)
    assert producer._git("rev-parse", "HEAD") == HEAD + "\n"
    _assert_background_flags(calls)


def test_receipt_gateway_git_verification_is_background_safe(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(receipt_gateway, "validate_project_worktree", lambda *a,
                        **k: {"root": Path(tmp_path)})
    monkeypatch.setattr(receipt_gateway.subprocess, "run", _capturing_run(
        calls, stdout=HEAD + "\n"))
    gateway = SimpleNamespace(config_root=tmp_path)
    receipt = {"git": {"before": None, "after": {"head": HEAD}}}

    result = receipt_gateway.ReceiptGateway._verify_git(
        gateway, receipt, "project:test")

    assert result == {"status": "VERIFIED", "machine_checked": True,
                      "head": HEAD}
    _assert_background_flags(calls)


def test_git_file_adapter_child_is_background_safe(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(git_file.subprocess, "run", _capturing_run(
        calls, stdout=b""))

    result = git_file.GitFileAdapter()._git(tmp_path, "rev-parse", "HEAD")

    assert result.returncode == 0
    _assert_background_flags(calls)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher contract")
def test_stdio_connector_carrier_uses_pythonw_with_stdio_pipes(tmp_path):
    repository = Path(__file__).resolve().parents[2]
    roots = DistributionRoots.resolve(
        install_root=repository, resource_root=repository,
        data_root=tmp_path / "data", runtime_root=tmp_path / "runtime",
        config_root=tmp_path / "config")
    spec = resolve_carrier(
        "STDIO_CONNECTOR", roots=roots, interpreter=sys.executable,
        mode=DistributionMode.SOURCE_DEVELOPMENT)
    environment = dict(spec.environment)
    environment.update({key: value for key, value in __import__(
        "os").environ.items() if key not in environment})
    completed = subprocess.run(
        [*spec.command(), "--help"], input="", text=True,
        capture_output=True, cwd=tmp_path, env=environment, timeout=30)

    assert spec.executable.name.casefold() == "pythonw.exe"
    assert completed.returncode == 0
    assert "--profile-id" in completed.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher contract")
def test_pythonw_stdio_has_no_console_from_console_and_gui_like_parents():
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    child = (
        "import ctypes,sys; data=sys.stdin.buffer.readline(); "
        "sys.stdout.write('%d:%s' % "
        "(ctypes.windll.kernel32.GetConsoleWindow(),data.decode().strip())); "
        "sys.stdout.flush()")
    console = subprocess.run(
        [str(pythonw), "-c", child], input="CONSOLE\n", text=True,
        capture_output=True, timeout=30)
    gui_parent = (
        "import ctypes,subprocess,sys; "
        "p=subprocess.run([sys.argv[1],'-c',sys.argv[2]],"
        "input='GUI\\n',text=True,capture_output=True,timeout=20); "
        "sys.stdout.write('%d|%d|%s' % "
        "(ctypes.windll.kernel32.GetConsoleWindow(),p.returncode,p.stdout)); "
        "sys.stdout.flush()")
    gui = subprocess.run(
        [str(pythonw), "-c", gui_parent, str(pythonw), child],
        text=True, capture_output=True, timeout=30)

    assert console.returncode == 0
    assert console.stdout == "0:CONSOLE"
    assert gui.returncode == 0
    assert gui.stdout == "0|0|0:GUI"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher contract")
@pytest.mark.parametrize("forbidden", [
    "--url", "--host", "--endpoint", "--actor", "--project",
    "--credential-target",
])
def test_stdio_connector_runtime_rejects_caller_authority_overrides(
        tmp_path, forbidden):
    repository = Path(__file__).resolve().parents[2]
    roots = DistributionRoots.resolve(
        install_root=repository, resource_root=repository,
        data_root=tmp_path / "data", runtime_root=tmp_path / "runtime",
        config_root=tmp_path / "config")
    spec = resolve_carrier(
        "STDIO_CONNECTOR", roots=roots, interpreter=sys.executable,
        mode=DistributionMode.SOURCE_DEVELOPMENT)
    environment = __import__("os").environ.copy()
    environment.update(spec.environment)
    completed = subprocess.run(
        [*spec.command(), "--profile-id", "synthetic", forbidden, "value"],
        text=True, capture_output=True, cwd=tmp_path, env=environment,
        timeout=30)
    assert completed.returncode == 2
    assert "unrecognized arguments" in completed.stderr
