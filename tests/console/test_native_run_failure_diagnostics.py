import json
from contextlib import nullcontext
from types import SimpleNamespace

from console_runtime import installation


def test_native_run_failure_records_bounded_reason(tmp_path, monkeypatch, capsys):
    (tmp_path / "runtime-owner").mkdir()
    monkeypatch.setattr(installation.windows, "path_guard", lambda _path: nullcontext())

    def refuse(*_args):
        raise installation.InstallationError("TEST_REASON")

    monkeypatch.setattr(installation, "run_selected", refuse)
    assert installation.main(["run", "--control-root", str(tmp_path),
                              "--selection-id", "synthetic"]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "TEST_REASON"
    files = list((tmp_path / "runtime-owner").glob("startup-failure-*.json"))
    assert len(files) == 1
    event = json.loads(files[0].read_text(encoding="utf-8"))
    assert event["reason_code"] == "TEST_REASON"
    assert event["error_type"] == "InstallationError"
    assert event["pid"] > 0
    assert event["frames"][-1]["function"] == "refuse"
    assert set(event) == {"schema", "occurred_at", "pid", "reason_code",
                          "error_type", "frames"}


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
