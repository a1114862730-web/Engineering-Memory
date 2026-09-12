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
