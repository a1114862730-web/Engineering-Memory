"""Native Windows reader contention must not become a false write rejection."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import threading

import pytest

from runtime import readmodel_builder as module
from runtime.readmodel_builder import ReadModelBuilder
from runtime.sqlite_projection import SQLiteProjection


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native file sharing")


def builder_at(tmp_path):
    return ReadModelBuilder(SQLiteProjection(str(tmp_path / "canonical")),
                            output_dir=str(tmp_path / "generated"))


def files(sequence):
    return {"manifest.json": json.dumps({"sequence": sequence}),
            "rooms/example.json": json.dumps({"value": sequence})}


def open_reader(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


@pytest.mark.parametrize("phase", ["retire", "publish"])
def test_native_reader_releases_and_same_publication_recovers(tmp_path, monkeypatch, phase):
    builder = builder_at(tmp_path)
    builder._commit(files(1))
    final = Path(builder.output_dir)
    original = os.rename
    denied = threading.Event()
    closed = threading.Event()
    holder = []
    failures = []

    def release():
        if denied.wait(5):
            kernel, handle = holder[0]
            if not kernel.CloseHandle(handle):
                failures.append(ctypes.get_last_error())
            closed.set()

    def rename(source, destination):
        is_target = (Path(source) == final if phase == "retire"
                     else ".tmp-" in Path(source).name)
        if is_target and not holder:
            holder.append(open_reader(Path(source) / "manifest.json"))
        try:
            return original(source, destination)
        except PermissionError as exc:
            failures.append(exc.winerror)
            denied.set()
            raise

    worker = threading.Thread(target=release)
    worker.start()
    monkeypatch.setattr(module.os, "rename", rename)
    try:
        builder._commit(files(2))
        assert closed.wait(2)
        assert failures and all(code == 5 for code in failures)
        assert json.loads((final / "manifest.json").read_text()) == {"sequence": 2}
        assert json.loads((final / "rooms/example.json").read_text()) == {"value": 2}
    finally:
        denied.set()
        worker.join(6)
        if holder and not closed.is_set():
            holder[0][0].CloseHandle(holder[0][1])
    assert not worker.is_alive()


def test_native_persistent_reader_fails_bounded_and_preserves_old(tmp_path, monkeypatch):
    builder = builder_at(tmp_path)
    builder._commit(files(1))
    final = Path(builder.output_dir)
    kernel, handle = open_reader(final / "manifest.json")
    original = os.rename
    attempts = []

    def rename(source, destination):
        attempts.append((source, destination))
        return original(source, destination)

    monkeypatch.setattr(module.os, "rename", rename)
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    try:
        with pytest.raises(PermissionError) as caught:
            builder._commit(files(2))
        assert caught.value.winerror == 5
        assert len(attempts) == 9
        assert json.loads((final / "manifest.json").read_text()) == {"sequence": 1}
        assert json.loads((final / "rooms/example.json").read_text()) == {"value": 1}
        assert not list(tmp_path.glob("generated.tmp-*"))
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.parametrize("code", [None, 87])
def test_unqualified_error_is_not_retried(tmp_path, monkeypatch, code):
    source = tmp_path / "source"
    source.mkdir()
    error = PermissionError(13, "permanent denial")
    if code is not None:
        error.winerror = code
    calls = []

    def fail(*args):
        calls.append(args)
        raise error

    monkeypatch.setattr(module.os, "rename", fail)
    with pytest.raises(PermissionError) as caught:
        ReadModelBuilder._rename_directory(str(source), str(tmp_path / "destination"))
    assert caught.value is error
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["source", "destination", "deadline"])
def test_recovery_stops_on_identity_drift_or_deadline(tmp_path, monkeypatch, change):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    original = os.rename
    error = ctypes.WinError(5)
    calls = []
    clock = [0.0]

    def fail(*args):
        calls.append(args)
        raise error

    def change_state(_):
        if change == "source":
            original(source, tmp_path / "old-source")
            source.mkdir()
        elif change == "destination":
            destination.mkdir()
        else:
            clock[0] = 2.0

    monkeypatch.setattr(module.os, "rename", fail)
    monkeypatch.setattr(module.time, "sleep", change_state)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    with pytest.raises(PermissionError) as caught:
        ReadModelBuilder._rename_directory(str(source), str(destination))
    assert caught.value is error
    assert len(calls) == 1
    assert source.is_dir()


def test_failed_publish_restores_previous_generation(tmp_path, monkeypatch):
    builder = builder_at(tmp_path)
    builder._commit(files(1))
    original = os.rename
    failure = OSError(22, "publish failed")

    def rename(source, destination):
        if ".tmp-" in Path(source).name:
            raise failure
        return original(source, destination)

    monkeypatch.setattr(module.os, "rename", rename)
    with pytest.raises(OSError) as caught:
        builder._commit(files(2))
    assert caught.value is failure
    final = Path(builder.output_dir)
    assert json.loads((final / "manifest.json").read_text()) == {"sequence": 1}
    assert json.loads((final / "rooms/example.json").read_text()) == {"value": 1}
    assert not list(tmp_path.glob("generated.tmp-*"))
