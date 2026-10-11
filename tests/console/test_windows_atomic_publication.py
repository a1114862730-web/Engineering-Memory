"""Same-temp replacement preserves append/checkpoint semantics under native I/O denial."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

from runtime import atomic_files, checkpoint, journal
from runtime.engine import JournalEngine
from runtime.ids import new_event_id
from tests.runtime.test_journal_engine import create_payload, make_memory
from tests.runtime.test_readmodel_windows_rename import open_reader


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native file sharing")


@pytest.mark.parametrize("writer", [journal._atomic_write, checkpoint._atomic_write])
def test_native_reader_same_fsynced_file_recovers(tmp_path, monkeypatch, writer):
    path = tmp_path / "pointer.json"
    path.write_bytes(b'old\n')
    kernel, handle = open_reader(path)
    denied = threading.Event()
    closed = threading.Event()
    original = os.replace
    failures = []
    calls = []

    def release():
        if denied.wait(5):
            kernel.CloseHandle(handle)
            closed.set()

    def replace(source, destination):
        calls.append((source, destination, Path(source).read_bytes(), os.stat(source).st_ino))
        try:
            return original(source, destination)
        except PermissionError as error:
            failures.append(error.winerror)
            denied.set()
            raise

    worker = threading.Thread(target=release)
    worker.start()
    monkeypatch.setattr(atomic_files.os, "replace", replace)
    try:
        writer(str(path), b'new\n')
        assert path.read_bytes() == b'new\n'
        assert failures and all(code == 5 for code in failures)
        assert len(calls) >= 2 and len(set(calls)) == 1
    finally:
        denied.set()
        worker.join(6)
        if not closed.is_set():
            kernel.CloseHandle(handle)
    assert not worker.is_alive()


@pytest.mark.parametrize("change", ["source-bytes", "destination-bytes", "destination-identity", "deadline"])
def test_repeat_refuses_drift_or_expired_deadline(tmp_path, monkeypatch, change):
    source, destination = tmp_path / "tmp", tmp_path / "head"
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    original = os.replace
    error = ctypes.WinError(5)
    calls = []
    clock = [0.0]

    def fail(*args):
        calls.append(args)
        raise error

    def mutate(_):
        if change == "source-bytes":
            saved = source.stat()
            source.write_bytes(b'bad')
            os.utime(source, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        elif change == "destination-bytes":
            saved = destination.stat()
            destination.write_bytes(b'bad')
            os.utime(destination, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        elif change == "destination-identity":
            original(destination, tmp_path / "old-head")
            destination.write_bytes(b'old')
        else:
            clock[0] = 2.0

    monkeypatch.setattr(atomic_files.os, "replace", fail)
    monkeypatch.setattr(atomic_files.time, "sleep", mutate)
    monkeypatch.setattr(atomic_files.time, "monotonic", lambda: clock[0])
    with pytest.raises(PermissionError) as caught:
        atomic_files.replace_synced_file(str(source), str(destination))
    assert caught.value is error
    assert len(calls) == 1
    assert source.exists() and destination.exists()


@pytest.mark.parametrize("code,expected_calls", [(5, 9), (32, 9), (33, 9), (87, 1)])
def test_persistent_native_refusal_has_finite_budget(tmp_path, monkeypatch, code, expected_calls):
    source, destination = tmp_path / "tmp", tmp_path / "head"
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    error = ctypes.WinError(code)
    calls = []

    def fail(*args):
        calls.append(args)
        raise error

    monkeypatch.setattr(atomic_files.os, "replace", fail)
    monkeypatch.setattr(atomic_files.time, "sleep", lambda _: None)
    with pytest.raises(OSError) as caught:
        atomic_files.replace_synced_file(str(source), str(destination))
    assert caught.value is error
    assert len(calls) == expected_calls
    assert source.read_bytes() == b'new' and destination.read_bytes() == b'old'


def test_replace_then_lost_error_never_repeats_effect(tmp_path, monkeypatch):
    source, destination = tmp_path / "tmp", tmp_path / "head"
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    original = os.replace
    calls = []

    def lost(*args):
        calls.append(args)
        original(*args)
        raise ctypes.WinError(5)

    monkeypatch.setattr(atomic_files.os, "replace", lost)
    monkeypatch.setattr(atomic_files.time, "sleep", lambda _: None)
    with pytest.raises(PermissionError):
        atomic_files.replace_synced_file(str(source), str(destination))
    assert len(calls) == 1
    assert not source.exists() and destination.read_bytes() == b'new'


def test_native_persistent_head_failure_keeps_durable_event_without_duplicate(tmp_path, monkeypatch):
    root = tmp_path / "canonical"
    engine = JournalEngine(str(root))
    engine.open()
    path = root / 'journal_head.json'
    before = path.read_bytes()
    kernel, handle = open_reader(path)
    event_id = new_event_id()
    monkeypatch.setattr(atomic_files.time, "sleep", lambda _: None)
    try:
        with pytest.raises(PermissionError):
            engine.append_event(event_id=event_id, event_type='ENTITY_CREATED', producer='INGESTOR',
                                payload=create_payload(make_memory()))
        assert path.read_bytes() == before
        lines = (root / 'events.jsonl').read_text().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])['event_id'] == event_id
        assert list(root.glob('journal_head.json.tmp-*'))
    finally:
        kernel.CloseHandle(handle)
        engine.close()
    raw = (root / 'events.jsonl').read_bytes()
    reader = JournalEngine(str(root))
    try:
        reader.open(read_only=True)
        assert reader.head['last_event_sequence'] == 1
        assert reader.head['last_event_id'] == event_id
        assert (root / 'events.jsonl').read_bytes() == raw
        assert path.read_bytes() == before
    finally:
        reader.close()


def test_native_head_contention_then_checkpoint_preserves_one_event(tmp_path, monkeypatch):
    root = tmp_path / 'canonical'
    engine = JournalEngine(str(root))
    engine.open()
    kernel, handle = open_reader(root / 'journal_head.json')
    original = os.replace
    denied = threading.Event()
    closed = threading.Event()
    errors = []

    def release():
        if denied.wait(5):
            kernel.CloseHandle(handle)
            closed.set()

    def replace(source, destination):
        try:
            return original(source, destination)
        except PermissionError as error:
            errors.append(error.winerror)
            denied.set()
            raise

    worker = threading.Thread(target=release)
    worker.start()
    monkeypatch.setattr(atomic_files.os, 'replace', replace)
    try:
        event = engine.append_event(event_id=new_event_id(), event_type='ENTITY_CREATED', producer='INGESTOR',
                                    payload=create_payload(make_memory()))
        checkpoint_value = engine.create_checkpoint()
        assert errors and all(code == 5 for code in errors)
        lines = (root / 'events.jsonl').read_text().splitlines()
        assert len(lines) == 1 and json.loads(lines[0]) == event
        assert checkpoint_value['event_count'] == 1
        assert checkpoint_value['last_event_digest'] == event['event_digest']
        assert engine.canonical_revision() == 'journal:' + checkpoint_value['checkpoint_digest']
    finally:
        denied.set()
        worker.join(6)
        if not closed.is_set():
            kernel.CloseHandle(handle)
        engine.close()
    raw = (root / 'events.jsonl').read_bytes()
    reader = JournalEngine(str(root))
    try:
        reader.open(read_only=True)
        assert reader.head['last_event_sequence'] == 1
        assert reader.canonical_revision() == 'journal:' + checkpoint_value['checkpoint_digest']
        assert hashlib.sha256((root / 'events.jsonl').read_bytes()).digest() == hashlib.sha256(raw).digest()
    finally:
        reader.close()
