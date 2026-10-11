"""Native control-reader contention never becomes authority or silent success."""
import errno
import io
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from console_runtime import installation as i

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native sharing")


def exclusive_reader(path):
    import win32file
    return win32file.CreateFile(str(path), 0x80000000, 0, None, 3, 0, None)


def test_native_refusal_reopens_same_path_after_own_handle_release(tmp_path, monkeypatch):
    path = tmp_path / "launch-intent.json"
    path.write_text('{"revision":1}', encoding="utf-8")
    handle = exclusive_reader(path)
    failures = []
    paths = []
    denied = threading.Event()
    closed = threading.Event()
    original = Path.open

    def observed(self, *args, **kwargs):
        if self == path and args == ('rb',):
            paths.append(self)
        try:
            return original(self, *args, **kwargs)
        except PermissionError as exc:
            failures.append(exc)
            denied.set()
            raise

    def release():
        if denied.wait(5):
            handle.Close()
            closed.set()

    worker = threading.Thread(target=release)
    worker.start()
    monkeypatch.setattr(Path, "open", observed)
    try:
        assert i.read_record(path) == {"revision": 1}
        assert failures and failures[0].errno == errno.EACCES
        assert 2 <= len(paths) <= 9 and set(paths) == {path}
    finally:
        denied.set()
        worker.join(6)
        if not closed.is_set():
            handle.Close()
    assert not worker.is_alive()
    assert path.read_bytes() == b'{"revision":1}'


def test_native_persistent_refusal_is_bounded_and_does_not_write(tmp_path):
    path = tmp_path / "launch-intent.json"
    path.write_bytes(b'{"revision":1}')
    handle = exclusive_reader(path)
    started = time.monotonic()
    try:
        with pytest.raises(PermissionError):
            i.read_record(path)
        assert time.monotonic() - started < 2
    finally:
        handle.Close()
    assert path.read_bytes() == b'{"revision":1}'


@pytest.mark.parametrize("code,attempts", [(5,9),(32,9),(33,9),(87,1),(1314,1),(None,9)])
def test_only_native_sharing_codes_or_windows_crt_eacces_repeat(tmp_path, monkeypatch, code, attempts):
    error = PermissionError(errno.EACCES, "synthetic native refusal")
    if code is not None:
        error.winerror = code
    calls = []
    def denied(self, mode):
        calls.append((self, mode))
        raise error
    monkeypatch.setattr(Path, "open", denied)
    monkeypatch.setattr(i.time, "sleep", lambda _: None)
    with pytest.raises(PermissionError) as caught:
        i.read_record(tmp_path / "selection.json")
    assert caught.value is error
    assert len(calls) == attempts and len(set(calls)) == 1


def test_deadline_preserves_first_error_without_another_open(tmp_path, monkeypatch):
    first = PermissionError(errno.EACCES, "first")
    clock = [0.]
    calls = []
    def denied(self, mode):
        calls.append(self)
        raise first
    monkeypatch.setattr(Path, "open", denied)
    monkeypatch.setattr(i.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(i.time, "sleep", lambda _: clock.__setitem__(0, 2.))
    with pytest.raises(PermissionError) as caught:
        i.read_record(tmp_path / "selection.json")
    assert caught.value is first
    assert len(calls) == 1


def test_other_platform_does_not_repeat_permission_error(tmp_path, monkeypatch):
    calls = []
    def denied(self, mode):
        calls.append(self)
        raise PermissionError(errno.EACCES, "other platform")
    monkeypatch.setattr(Path, "open", denied)
    monkeypatch.setattr(i, "os", SimpleNamespace(name="posix"))
    with pytest.raises(PermissionError):
        i.read_record(tmp_path / "selection.json")
    assert len(calls) == 1


def test_successful_open_read_error_is_not_retried(tmp_path, monkeypatch):
    calls = []
    class FailedRead(io.BytesIO):
        def read(self, count):
            raise PermissionError(errno.EACCES, "read after open")
    def opened(self, mode):
        calls.append(self)
        return FailedRead()
    monkeypatch.setattr(Path, "open", opened)
    with pytest.raises(PermissionError):
        i.read_record(tmp_path / "selection.json")
    assert len(calls) == 1


def test_retry_reads_fresh_image_but_keeps_json_and_capacity_guards(tmp_path, monkeypatch):
    path = tmp_path / "launch-intent.json"
    path.write_text('{"revision":1}', encoding="utf-8")
    original = Path.open
    calls = []
    def once(self, *args, **kwargs):
        if args == ('rb',):
            calls.append(self)
            if len(calls) == 1:
                raise PermissionError(errno.EACCES, "one native denial")
        return original(self, *args, **kwargs)
    def replace(_):
        staged = tmp_path / "new"
        staged.write_text('{"revision":2}', encoding="utf-8")
        os.replace(staged, path)
    monkeypatch.setattr(Path, "open", once)
    monkeypatch.setattr(i.time, "sleep", replace)
    assert i.read_record(path) == {"revision": 2}
    path.write_text('{"revision":1,"revision":2}', encoding="utf-8")
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_CORRUPT"):
        i.read_record(path)
    path.write_bytes(b' ' * (128 * 1024 + 1))
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_CORRUPT"):
        i.read_record(path)
    path.write_text(json.dumps({"padding":"x" * (128 * 1024)}), encoding="utf-8")
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_TOO_LARGE"):
        i.read_record(path)
    assert i.read_record(tmp_path / "missing.json") is None
