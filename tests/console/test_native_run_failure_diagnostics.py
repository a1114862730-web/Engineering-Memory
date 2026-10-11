import json
from contextlib import nullcontext
from types import SimpleNamespace
import pytest

from console_runtime import installation
from console_runtime import native_startup_diagnostics as diagnostics


def test_module_entry_delegates_to_canonical_writer_and_scope(monkeypatch):
    import runpy
    import warnings
    calls = []
    def package_main():
        from console_runtime import installation as imported
        calls.append(imported)
        assert imported.WriteIntent is installation.WriteIntent
        return 71
    monkeypatch.setattr(installation, 'main', package_main)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)
        with pytest.raises(SystemExit) as exc:
            runpy.run_module('console_runtime.installation', run_name='__main__')
    assert exc.value.code == 71 and calls == [installation]


def test_fixed_writer_intent_refusal_is_safe_diagnostic_vocabulary():
    exc = installation.InstallationError('WRITE_INTENT_UNKNOWN')
    assert diagnostics.exception_fact(exc)['reason_code'] == 'WRITE_INTENT_UNKNOWN'
    assert diagnostics.exception_fact(installation.InstallationError('WRITE_INTENT_UNKNOWN_PRIVATE_VALUE'))['reason_code'] == 'UNKNOWN'


@pytest.fixture(autouse=True)
def bound_diagnostic(tmp_path, monkeypatch):
    # Synthetic protected-identity adapter; real binding is tested separately.
    monkeypatch.setattr(diagnostics, "binding", lambda args: (tmp_path / "runtime-owner", {
        "creation_time": "123456", "selection_id": "a" * 32, "task_identity": "b" * 64,
        "task_instance": "UNKNOWN", "operation_id": "c" * 32, "control_revision": 33,
        "run_id": "d" * 32}))


def test_native_run_failure_records_bounded_reason(tmp_path, monkeypatch, capsys):
    (tmp_path / "runtime-owner").mkdir()
    monkeypatch.setattr(installation.windows, "path_guard", lambda _path: nullcontext())

    def refuse(*_args):
        raise installation.InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")

    monkeypatch.setattr(installation, "run_selected", refuse)
    assert installation.main(["run", "--control-root", str(tmp_path),
                              "--selection-id", "synthetic"]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "RUNTIME_NOT_SELECTED_OR_FENCED"
    files = list((tmp_path / "runtime-owner").glob("startup-failure-*.json"))
    assert len(files) == 1
    event = json.loads(files[0].read_text(encoding="utf-8"))
    assert event["reason_code"] == "RUNTIME_NOT_SELECTED_OR_FENCED"
    assert event["error_type"] == "InstallationError"
    assert event["pid"] > 0
    assert event["frames"][-1]["file"] == "EXTERNAL"
    assert event["creation_time"] == "123456"
    assert event["operation_id"] == "c" * 32
    assert event["task_instance"] == "UNKNOWN"
    assert event["cleanup_outcome"] == "UNKNOWN"


def test_native_run_failure_excludes_exception_message_and_log_failure_is_secondary(
        tmp_path, monkeypatch, capsys):
    (tmp_path / "runtime-owner").mkdir()
    monkeypatch.setattr(installation.windows, "path_guard", lambda _path: nullcontext())

    def refuse(*_args):
        raise RuntimeError("PRIVATE_MARKER_NEVER_LOG")

    monkeypatch.setattr(installation, "run_selected", refuse)
    argv = ["run", "--control-root", str(tmp_path), "--selection-id", "synthetic"]
    assert installation.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "PLATFORM_OR_IO_FAILURE"
    event = next((tmp_path / "runtime-owner").glob("startup-failure-*.json"))
    assert "PRIVATE_MARKER_NEVER_LOG" not in event.read_text(encoding="utf-8")

    def unavailable(_path):
        raise OSError("diagnostic path unavailable")

    monkeypatch.setattr(installation.windows, "path_guard", unavailable)
    assert installation.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "PLATFORM_OR_IO_FAILURE"
    assert len(list((tmp_path / "runtime-owner").glob("startup-failure-*.json"))) == 1


def test_count_size_and_no_overwrite(tmp_path, monkeypatch):
    directory = tmp_path / "runtime-owner"
    directory.mkdir()
    monkeypatch.setattr(installation.windows, "path_guard", lambda _: nullcontext())
    args = SimpleNamespace(action="run")
    exc = installation.InstallationError("PRIVATE_UPPERCASE_SECRET")
    for _ in range(40):
        diagnostics.record(args, exc, {"reason_code": exc.code})
    files = list(directory.glob("startup-failure-*.json"))
    assert len(files) == diagnostics.SLOTS == 32
    before = {f.name: f.read_bytes() for f in files}
    assert all(len(raw) <= diagnostics.MAX_BYTES and b"PRIVATE_UPPERCASE_SECRET" not in raw for raw in before.values())
    diagnostics.record(args, exc, {"reason_code": "PLATFORM_OR_IO_FAILURE"})
    assert before == {f.name: f.read_bytes() for f in files}


def test_unbound_destination_has_no_effect(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "binding", lambda _: None)
    diagnostics.record(SimpleNamespace(action="run"), RuntimeError("SECRET"), {})
    assert not list(tmp_path.rglob("startup-failure-*.json"))


def test_prior_exception_is_separate_and_sanitized(tmp_path, monkeypatch):
    (tmp_path / "runtime-owner").mkdir()
    monkeypatch.setattr(installation.windows, "path_guard", lambda _: nullcontext())
    try:
        try:
            raise ValueError("FIRST_SECRET")
        except ValueError:
            raise OSError("CLEANUP_SECRET")
    except OSError as exc:
        diagnostics.record(SimpleNamespace(action="run"), exc, {"reason_code": "PLATFORM_OR_IO_FAILURE"})
    raw = next((tmp_path / "runtime-owner").glob("startup-failure-*.json")).read_bytes()
    event = json.loads(raw)
    assert b"SECRET" not in raw
    assert event["error_type"] == "OSError"
    assert event["prior_exception"]["error_type"] == "ValueError"
