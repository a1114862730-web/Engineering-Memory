"""Native read/replace boundaries, with only owned files and held handles."""
import errno
import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from console_runtime import installation as i
from console_runtime import windows_installation as w


@pytest.mark.parametrize('raw', [b'{ "b":2, "a":1 }\r\n', b'{', b'\xff', b'', b'x' * (128 * 1024)],
                         ids=['exact-format', 'malformed-json', 'non-utf8', 'empty', 'capacity-edge'])
def test_raw_metadata_digest_binds_bytes_without_json_reserialization(tmp_path, raw):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(raw)
    assert i.lifecycle_record_digest(path) == hashlib.sha256(raw).hexdigest()
    if raw == b'{ "b":2, "a":1 }\r\n':
        assert i.read_lifecycle_record(path) == {'b': 2, 'a': 1}
        assert i.lifecycle_record_digest(path) != hashlib.sha256(b'{"a":1,"b":2}\n').hexdigest()
    else:
        with pytest.raises(i.InstallationError, match='CONTROL_RECORD_CORRUPT'):
            i.read_lifecycle_record(path)


def test_raw_metadata_digest_missing_is_from_open_not_is_file(tmp_path, monkeypatch):
    path = tmp_path / 'absent' / i.RUNTIME_RECORD_V2
    original = Path.is_file
    def no_precheck(value):
        if value == path: pytest.fail('metadata is_file-then-open race returned')
        return original(value)
    monkeypatch.setattr(Path, 'is_file', no_precheck)
    assert i.lifecycle_record_digest(path) is None
    assert not path.parent.exists()


def test_raw_metadata_digest_keeps_closed_names_alias_and_capacity(tmp_path):
    control = tmp_path / i.RECORD
    control.write_bytes(b'{"revision":1}')
    alias = tmp_path / i.LAUNCH_INTENT
    os.link(control, alias)
    for path in (control, alias, tmp_path / 'card.json'):
        with pytest.raises(i.InstallationError, match='LIFECYCLE_METADATA_PATH_INVALID'):
            i.lifecycle_record_digest(path)
    large = tmp_path / i.RUNTIME_RECORD_V2
    large.write_bytes(b'x' * (128 * 1024 + 1))
    with pytest.raises(i.InstallationError, match='CONTROL_RECORD_TOO_LARGE'):
        i.lifecycle_record_digest(large)
    assert control.read_bytes() == b'{"revision":1}'


def test_raw_metadata_digest_propagates_read_error_and_closes(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    closed = []
    class FailedRead:
        def __enter__(self): return self
        def __exit__(self, *_): closed.append(True)
        def read(self, count): raise OSError('synthetic metadata read error')
    monkeypatch.setattr(i, '_open_record_for_read', lambda *a, **k: FailedRead())
    with pytest.raises(OSError, match='synthetic metadata read error'):
        i.lifecycle_record_digest(path)
    assert closed == [True]


@pytest.mark.skipif(os.name != 'nt', reason='real cooperative raw hash reader')
@pytest.mark.parametrize('name', [i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT])
def test_raw_digest_retains_old_object_across_native_publication(tmp_path, monkeypatch, record_property, name):
    path = tmp_path / name
    raw = b'{ "revision":0, "format":"original" }\r\n'
    path.write_bytes(raw)
    entered, release = threading.Event(), threading.Event()
    original = w.open_lifecycle_metadata
    values, errors, descriptors = [], [], []
    class Held:
        def __init__(self, handle): self.handle = handle; descriptors.append(handle.fileno())
        def __enter__(self): return self
        def __exit__(self, *_): self.handle.close()
        def read(self, count):
            entered.set()
            if not release.wait(10): raise RuntimeError('RAW_HASH_BARRIER_NOT_RELEASED')
            return self.handle.read(count)
    monkeypatch.setattr(w, 'open_lifecycle_metadata', lambda p: Held(original(p)))
    def reader():
        try: values.append(i.lifecycle_record_digest(path))
        except BaseException as exc: errors.append(type(exc).__name__)
    worker = threading.Thread(target=reader)
    worker.start()
    try:
        assert entered.wait(10)
        i.atomic_record(path, {'revision': 1})
        new_raw = path.read_bytes()
    finally:
        release.set(); worker.join(12)
    assert not worker.is_alive() and not errors
    assert values == [hashlib.sha256(raw).hexdigest()]
    assert i.lifecycle_record_digest(path) == hashlib.sha256(new_raw).hexdigest()
    for fd in descriptors:
        with pytest.raises(OSError): os.fstat(fd)
    record_property('raw_snapshot', {'name': name, 'old_raw_sha256': values[0],
        'new_raw_sha256': hashlib.sha256(new_raw).hexdigest(), 'native_publication_while_held': True,
        'reader_and_publisher_substituted': False, 'substitutions': ['read scheduling barrier only']})


@pytest.mark.skipif(os.name != 'nt', reason='real status/raw-hash/native publication overlap')
@pytest.mark.parametrize('name', [i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT])
def test_status_raw_hash_reader_allows_publish_and_refuses_changed_view(tmp_path, monkeypatch, record_property, name):
    from console_runtime import committed_upgrade as u
    import test_committed_v2_upgrade as upgrade_tests
    from test_setup_first_write import forward_runtime, _full_readback
    from tests.console.test_local_upgrade_path import prepare_local_runtime
    monkeypatch.setattr(upgrade_tests, 'prepare_normal_runtime', prepare_local_runtime)
    fixture = forward_runtime.__wrapped__(tmp_path, monkeypatch, SimpleNamespace(param='normal-upgrade'))
    f = next(fixture)
    release = threading.Event(); worker = None
    try:
        manager, roots, gateway = f['world']; card, receipt = f['normal_card']
        assert u.resume(manager, card)['status'] == 'ADMISSION_OPEN'
        _full_readback(roots, gateway, gateway.receipts.submit(receipt, transport='CLI'))
        assert u.finalize(manager, card)['status'] == 'UPGRADE_FINALIZED'
        path = manager.root / name
        value = i.read_lifecycle_record(path)
        assert value is not None
        path.write_bytes(path.read_bytes() + b' ')
        old_raw = path.read_bytes()
        assert manager.production_generation_status()['status'] == 'CONVERGED'
        watched = [manager.root / i.RECORD, roots.candidate_store_path,
                   *[roots.canonical_root / n for n in ('events.jsonl', 'journal_head.json', 'checkpoint_head.json')]]
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in watched}
        entered = threading.Event(); results, errors, hashes = [], [], []
        real_open = w.open_lifecycle_metadata; real_digest = i.lifecycle_record_digest
        class Held:
            def __init__(self, handle): self.handle = handle
            def __enter__(self): return self
            def __exit__(self, *_): self.handle.close()
            def read(self, count):
                entered.set()
                if not release.wait(10): raise RuntimeError('STATUS_RAW_BARRIER_NOT_RELEASED')
                return self.handle.read(count)
        def opened(target):
            handle = real_open(target)
            if Path(target) == path and threading.current_thread().name == 'status-raw-overlap' and not entered.is_set():
                return Held(handle)
            return handle
        def traced(target):
            digest = real_digest(target)
            if Path(target) == path and threading.current_thread().name == 'status-raw-overlap': hashes.append(digest)
            return digest
        monkeypatch.setattr(w, 'open_lifecycle_metadata', opened)
        monkeypatch.setattr(i, 'lifecycle_record_digest', traced)
        def reader():
            try: results.append(manager.production_generation_status())
            except BaseException as exc: errors.append(type(exc).__name__)
        worker = threading.Thread(target=reader, name='status-raw-overlap')
        worker.start()
        try:
            assert entered.wait(10)
            i.atomic_record(path, value)
            new_raw = path.read_bytes()
        finally:
            release.set(); worker.join(12)
        assert not worker.is_alive() and not errors
        assert hashes == [hashlib.sha256(old_raw).hexdigest(), hashlib.sha256(new_raw).hexdigest()]
        assert hashes[0] != hashes[1]
        assert results[0]['status'] == 'NOT_READY'
        assert 'GENERATION_OBSERVATION_CHANGED' in results[0]['blockers']
        assert before == {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in watched}
        assert manager.production_generation_status()['status'] == 'CONVERGED'
        record_property('status_raw_overlap', {'name': name, 'raw_sha256_before_after': hashes,
            'actual_status': results[0], 'native_publication_while_status_reader_held': True,
            'business_and_control_unchanged': True, 'fresh_observation_converged': True,
            'real': ['status', 'raw digest', 'cooperative reader', 'native publisher', 'control/Receipt pipeline'],
            'substitutions': ['existing isolated Scheduler/process/artifact fixture', 'read scheduling barrier only']})
    finally:
        release.set()
        if worker is not None: worker.join(12)
        try: next(fixture)
        except StopIteration: pass


@pytest.mark.skipif(os.name != 'nt', reason='real Windows metadata sharing')
@pytest.mark.parametrize('name', sorted(i._LIFECYCLE_METADATA_NAMES))
def test_cooperative_handle_retains_old_snapshot_while_publication_completes(tmp_path, name):
    path = tmp_path / name
    i.atomic_record(path, {'revision': 1, 'payload': 'old'})
    with w.open_lifecycle_metadata(path) as old:
        old_identity = os.fstat(old.fileno()).st_ino
        i.atomic_record(path, {'revision': 2, 'payload': 'new'})
        assert os.stat(path).st_ino != old_identity
        assert json.load(old) == {'revision': 1, 'payload': 'old'}
        assert i.read_lifecycle_record(path) == {'revision': 2, 'payload': 'new'}
    with pytest.raises(ValueError):
        old.fileno()


@pytest.mark.skipif(os.name != 'nt', reason='real Windows metadata barrier')
def test_product_reader_parses_one_open_snapshot_across_atomic_replacement(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    i.atomic_record(path, {'revision': 1})
    opened, release = threading.Event(), threading.Event()
    original = w.open_lifecycle_metadata
    observed, failures, descriptors = [], [], []

    class Held:
        def __init__(self, handle):
            self.handle = handle
            descriptors.append(handle.fileno())
        def __enter__(self): return self
        def __exit__(self, *_): self.handle.close()
        def read(self, count):
            opened.set()
            if not release.wait(5): raise RuntimeError('OWNED_BARRIER_NOT_RELEASED')
            return self.handle.read(count)

    monkeypatch.setattr(w, 'open_lifecycle_metadata', lambda p: Held(original(p)))
    def reader():
        try: observed.append(i.read_lifecycle_record(path))
        except BaseException as exc: failures.append(exc)
    worker = threading.Thread(target=reader)
    worker.start()
    try:
        assert opened.wait(5)
        i.atomic_record(path, {'revision': 2})
        assert path.read_bytes() == b'{"revision":2}\n'
    finally:
        release.set()
        worker.join(6)
    assert not worker.is_alive() and not failures and observed == [{'revision': 1}]
    assert i.read_lifecycle_record(path) == {'revision': 2}
    for fd in descriptors:
        with pytest.raises(OSError): os.fstat(fd)


@pytest.mark.skipif(os.name != 'nt', reason='real incompatible Windows reader')
def test_incompatible_reader_preserves_original_publication_failure(tmp_path):
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    i.atomic_record(path, {'revision': 1})
    before = path.read_bytes()
    handle = win32file.CreateFile(str(path), 0x80000000, 1, None, 3, 0, None)
    try:
        with pytest.raises(w.MetadataPublicationError) as caught:
            i.atomic_record(path, {'revision': 2})
        assert caught.value.winerror in (5, 32, 33)
        assert caught.value.effect == 'NO_EFFECT_PROVEN'
        assert path.read_bytes() == before
    finally:
        handle.Close()
    # Distinct synthetic observation after our own handle closes; no business replay.
    i.atomic_record(path, {'revision': 3})
    assert i.read_lifecycle_record(path) == {'revision': 3}


@pytest.mark.skipif(os.name != 'nt', reason='real read-only Windows handle')
def test_snapshot_handle_is_read_only(tmp_path):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    with w.open_lifecycle_metadata(path) as handle:
        with pytest.raises(OSError): os.write(handle.fileno(), b'x')
    assert path.read_bytes() == b'{"revision":1}'


def test_missing_does_not_initialize_and_unknown_name_is_not_metadata(tmp_path):
    path = tmp_path / 'absent' / i.LAUNCH_INTENT
    assert i.read_lifecycle_record(path) is None
    assert not path.parent.exists()
    for name in (i.RECORD, 'LAUNCH-INTENT.JSON', 'SELECT~1.JSO', 'card.json'):
        with pytest.raises(i.InstallationError, match='LIFECYCLE_METADATA_PATH_INVALID'):
            i.read_lifecycle_record(tmp_path / name)
    assert list(tmp_path.iterdir()) == []


def test_metadata_spelling_cannot_redirect_control_alias(tmp_path):
    control = tmp_path / i.RECORD
    control.write_bytes(b'{"revision":1}')
    alias = tmp_path / i.LAUNCH_INTENT
    os.link(control, alias)
    with pytest.raises(i.InstallationError, match='LIFECYCLE_METADATA_PATH_INVALID'):
        i.read_lifecycle_record(alias)
    assert i.read_record(control) == {'revision': 1}
    with pytest.raises(i.InstallationError, match='CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED'):
        i.atomic_record(alias, {'revision': 2})
    assert control.read_bytes() == b'{"revision":1}'


@pytest.mark.parametrize('raw,reason', [
    (b'{', 'CONTROL_RECORD_CORRUPT'),
    (b'{"x":1,"x":2}', 'CONTROL_RECORD_CORRUPT'),
    (b'[]', 'CONTROL_RECORD_CORRUPT'),
    (b'\xff', 'CONTROL_RECORD_CORRUPT'),
    (json.dumps({'x': 'x' * (128 * 1024)}).encode(), 'CONTROL_RECORD_TOO_LARGE'),
    (b' ' * (i.MAX_CONTROL_RECORD_BYTES + 1), 'CONTROL_RECORD_TOO_LARGE')],
    ids=['malformed', 'duplicate', 'non-object', 'invalid-utf8', 'metadata-capacity', 'absolute-capacity'])
def test_parser_guards_and_handle_closure(tmp_path, monkeypatch, raw, reason):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(raw)
    descriptors = []
    original = i._open_record_for_read
    def opened(*args, **kwargs):
        handle = original(*args, **kwargs)
        descriptors.append(handle.fileno())
        return handle
    monkeypatch.setattr(i, '_open_record_for_read', opened)
    with pytest.raises(i.InstallationError, match=reason): i.read_lifecycle_record(path)
    assert path.read_bytes() == raw and len(descriptors) == 1
    with pytest.raises(OSError): os.fstat(descriptors[0])


@pytest.mark.skipif(os.name != 'nt', reason='Windows open failure mapping')
def test_permanent_access_denial_is_bounded_error_not_empty_success(tmp_path, monkeypatch):
    import pywintypes
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    calls = []
    def denied(*args):
        calls.append(args)
        raise pywintypes.error(5, 'CreateFile', 'synthetic permanent access denial')
    monkeypatch.setattr(win32file, 'CreateFile', denied)
    monkeypatch.setattr(i.time, 'sleep', lambda _: None)
    with pytest.raises(PermissionError) as caught: i.read_lifecycle_record(path)
    assert caught.value.winerror == 5 and len(calls) == 9
    assert path.read_bytes() == b'{"revision":1}'


@pytest.mark.skipif(os.name != 'nt', reason='real exclusive reader')
def test_permanently_incompatible_open_stays_error_and_closes_owned_handle(tmp_path):
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    handle = win32file.CreateFile(str(path), 0x80000000, 0, None, 3, 0, None)
    try:
        with pytest.raises(PermissionError): i.read_lifecycle_record(path)
    finally:
        handle.Close()
    assert i.read_lifecycle_record(path) == {'revision': 1}


@pytest.mark.skipif(os.name != 'nt', reason='native descriptor ownership')
def test_stream_construction_failure_closes_transferred_native_handle(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{}')
    descriptors = []
    def fail(fd, mode):
        descriptors.append(fd)
        raise OSError('synthetic stream construction failure')
    monkeypatch.setattr(w.os, 'fdopen', fail)
    with pytest.raises(OSError, match='synthetic stream'): w.open_lifecycle_metadata(path)
    with pytest.raises(OSError): os.fstat(descriptors[0])


def test_non_windows_keeps_original_binary_open_and_single_snapshot(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    monkeypatch.setattr(i, 'os', SimpleNamespace(**dict(vars(os), name='posix')))
    monkeypatch.setattr(w, 'open_lifecycle_metadata', lambda _: pytest.fail('native helper reached'))
    assert i.read_lifecycle_record(path) == {'revision': 1}


def test_control_reader_does_not_use_metadata_helper(tmp_path, monkeypatch):
    path = tmp_path / i.RECORD
    path.write_bytes(b'{"revision":1}')
    monkeypatch.setattr(w, 'open_lifecycle_metadata', lambda _: pytest.fail('control misrouted'))
    assert i.read_record(path) == {'revision': 1}
    with pytest.raises(i.InstallationError, match='CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED'):
        i.atomic_record(path, {'revision': 2})


@pytest.mark.skipif(os.name != 'nt', reason='native metadata publication')
@pytest.mark.parametrize('code', [5, 50, 87])
def test_native_refusal_is_one_attempt_no_fallback_and_owned_temp_cleanup(tmp_path, monkeypatch, code):
    import ctypes
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    calls = []
    def reject(handle, destination):
        calls.append(destination)
        raise ctypes.WinError(code)
    monkeypatch.setattr(w, '_metadata_posix_rename', reject)
    with pytest.raises(w.MetadataPublicationError) as caught:
        i.atomic_record(path, {'revision': 2})
    assert calls == [path]
    assert caught.value.winerror == code and caught.value.effect == 'NO_EFFECT_PROVEN'
    assert caught.value.cleanup == 'OWNED_TEMP_DELETE_ON_CLOSE'
    assert path.read_bytes() == b'{"revision":1}'
    assert list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.skipif(os.name != 'nt', reason='native metadata readonly refusal')
def test_readonly_target_is_not_overridden(tmp_path):
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    win32file.SetFileAttributes(str(path), 1)
    try:
        with pytest.raises(w.MetadataPublicationError) as caught:
            i.atomic_record(path, {'revision': 2})
        assert caught.value.winerror == 5 and caught.value.effect == 'NO_EFFECT_PROVEN'
        assert path.read_bytes() == b'{"revision":1}'
        assert win32file.GetFileAttributes(str(path)) & 1
    finally:
        win32file.SetFileAttributes(str(path), 0x80)


@pytest.mark.skipif(os.name != 'nt', reason='native metadata held source identity')
def test_prepared_temp_cannot_be_replaced_and_is_same_object_published(tmp_path, monkeypatch):
    import pywintypes
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    original = w._metadata_posix_rename
    seen = []
    def publish(handle, destination):
        temp, = tmp_path.glob('.*.tmp')
        identity = w._metadata_file_identity(handle)
        assert w._metadata_identity_at(temp) == identity
        with pytest.raises(pywintypes.error) as caught:
            win32file.MoveFileEx(str(temp), str(tmp_path / 'foreign-name'), 1)
        assert caught.value.winerror in (5, 32)
        original(handle, destination)
        assert w._metadata_identity_at(destination) == identity
        seen.append(identity)
    monkeypatch.setattr(w, '_metadata_posix_rename', publish)
    i.atomic_record(path, {'revision': 2})
    assert len(seen) == 1 and w._metadata_identity_at(path) == seen[0]


@pytest.mark.skipif(os.name != 'nt', reason='native metadata loss classification')
@pytest.mark.parametrize('loss', ['after-native-before-reply', 'post-rename-flush'])
def test_published_effect_is_retained_on_lost_reply_or_flush_error(tmp_path, monkeypatch, loss):
    import win32file
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    original = w._metadata_posix_rename
    calls = []
    def publish(handle, destination):
        calls.append(destination)
        original(handle, destination)
        if loss == 'after-native-before-reply': raise RuntimeError('synthetic lost native reply')
    monkeypatch.setattr(w, '_metadata_posix_rename', publish)
    flush = win32file.FlushFileBuffers
    flush_calls = []
    def observed(handle):
        flush_calls.append(int(handle))
        if loss == 'post-rename-flush' and len(flush_calls) == 2:
            raise OSError('synthetic post-rename flush error')
        return flush(handle)
    monkeypatch.setattr(win32file, 'FlushFileBuffers', observed)
    with pytest.raises(w.MetadataPublicationError) as caught:
        i.atomic_record(path, {'revision': 2})
    assert caught.value.effect == 'KNOWN_COMMITTED' and caught.value.data_flushed
    assert calls == [path] and i.read_lifecycle_record(path) == {'revision': 2}
    assert list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.skipif(os.name != 'nt', reason='native metadata uncertain temp')
def test_unprovable_temp_identity_is_retained_without_unlink(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    original = w._metadata_identity_at
    def changed(candidate):
        if Path(candidate).name.startswith('.'): return ('unproven',)
        return original(candidate)
    monkeypatch.setattr(w, '_metadata_identity_at', changed)
    monkeypatch.setattr(w, '_metadata_posix_rename', lambda *_: pytest.fail('rename after changed preparation'))
    with pytest.raises(w.MetadataPublicationError) as caught:
        i.atomic_record(path, {'revision': 2})
    assert caught.value.effect == 'UNKNOWN'
    assert path.read_bytes() == b'{"revision":1}'
    temp, = tmp_path.glob('.*.tmp')
    assert temp.read_bytes() == b'{"revision":2}\n'


@pytest.mark.skipif(os.name != 'nt', reason='native metadata deadline')
def test_expired_publication_deadline_has_no_effect_or_native_retry(tmp_path, monkeypatch):
    import time
    path = tmp_path / i.LAUNCH_INTENT
    path.write_bytes(b'{"revision":1}')
    monkeypatch.setattr(w, '_metadata_posix_rename', lambda *_: pytest.fail('expired rename'))
    with pytest.raises(w.MetadataPublicationError) as caught:
        i.atomic_record(path, {'revision': 2}, deadline=time.monotonic()-1)
    assert caught.value.effect == 'NO_EFFECT_PROVEN'
    assert path.read_bytes() == b'{"revision":1}' and list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.skipif(os.name != 'nt', reason='native metadata concurrency')
def test_two_cooperating_writers_publish_whole_objects_once_without_cas_claim(tmp_path, monkeypatch):
    path = tmp_path / i.LAUNCH_INTENT
    i.atomic_record(path, {'writer': 0, 'padding': 'x'*4096})
    barrier = threading.Barrier(2)
    original = w._metadata_posix_rename
    calls, successes, errors = [], [], []
    def together(handle, destination):
        calls.append(threading.get_ident())
        barrier.wait(5)
        original(handle, destination)
    monkeypatch.setattr(w, '_metadata_posix_rename', together)
    def writer(number):
        try:
            i.atomic_record(path, {'writer': number, 'padding': str(number)*4096})
            successes.append(number)
        except w.MetadataPublicationError as exc:
            errors.append(exc)
    workers = [threading.Thread(target=writer,args=(n,)) for n in (1,2)]
    for worker in workers: worker.start()
    for worker in workers: worker.join(6)
    assert not any(v.is_alive() for v in workers)
    assert len(calls) == len(set(calls)) == 2 and successes
    assert all(v.effect == 'NO_EFFECT_PROVEN' for v in errors)
    final = i.read_lifecycle_record(path)
    assert final['writer'] in successes and final['padding'] == str(final['writer'])*4096
    assert list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.skipif(os.name != 'nt', reason='native metadata crash readback')
@pytest.mark.parametrize('point,exit_code,expected', [('before',91,1),('after',92,2)])
def test_native_process_exit_before_or_after_publication_is_read_back_fresh(tmp_path, record_property, point, exit_code, expected):
    import ctypes
    from ctypes import wintypes
    import subprocess
    import sys
    path = tmp_path / i.LAUNCH_INTENT
    i.atomic_record(path, {'revision': 1})
    code = '''import os,sys,json
from pathlib import Path
from console_runtime import installation as i,windows_installation as w
path=Path(sys.argv[2]);mode=sys.argv[1]
if mode=='inspect': print(json.dumps(i.read_lifecycle_record(path)));sys.exit(0)
original=w._metadata_posix_rename
def crash(handle,destination):
 if mode=='before':os._exit(91)
 original(handle,destination)
 os._exit(92)
w._metadata_posix_rename=crash
i.atomic_record(path,{'revision':2})
'''
    kernel = ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.GetProcessTimes.argtypes=[wintypes.HANDLE,*([ctypes.POINTER(wintypes.FILETIME)]*4)]
    kernel.GetProcessTimes.restype=wintypes.BOOL
    with subprocess.Popen([sys.executable,'-B','-c',code,point,str(path)],stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
        times=[wintypes.FILETIME() for _ in range(4)]
        assert kernel.GetProcessTimes(int(child._handle),*[ctypes.byref(v) for v in times])
        birth=(times[0].dwHighDateTime<<32)|times[0].dwLowDateTime
        stdout,stderr=child.communicate(timeout=15)
        assert child.returncode==exit_code and not stderr
        record_property('native_child',{'pid':child.pid,'creation_filetime':birth,'exit':child.returncode,'handle_retained_until_wait':True})
    fresh=subprocess.run([sys.executable,'-B','-c',code,'inspect',str(path)],capture_output=True,timeout=15)
    assert fresh.returncode==0 and not fresh.stderr
    assert json.loads(fresh.stdout)=={'revision':expected}
    temps=list(tmp_path.glob('.*.tmp'))
    assert len(temps)==(1 if point=='before' else 0)
    record_property('effect',{'crash_point':point,'classification':'NO_EFFECT_PROVEN' if point=='before' else 'KNOWN_COMMITTED','fresh_process_read':{'revision':expected},'power_loss_proven':False})


@pytest.mark.skipif(os.name != 'nt', reason='native metadata directory pin')
def test_physical_parent_is_pinned_during_native_publication(tmp_path, monkeypatch):
    import pywintypes
    import win32file
    root=tmp_path/'world';root.mkdir()
    path=root/i.LAUNCH_INTENT
    original=w._metadata_posix_rename
    def observed(handle,destination):
        with pytest.raises(pywintypes.error) as caught:
            win32file.MoveFileEx(str(root),str(tmp_path/'moved-world'),1)
        assert caught.value.winerror in (5,32)
        original(handle,destination)
    monkeypatch.setattr(w,'_metadata_posix_rename',observed)
    i.atomic_record(path,{'revision':1})
    assert i.read_lifecycle_record(path)=={'revision':1}


@pytest.mark.skipif(os.name != 'nt', reason='owned native junction refusal')
def test_reparse_parent_is_refused_without_target_or_permission_changes(tmp_path):
    import subprocess
    target=tmp_path/'real';target.mkdir()
    link=tmp_path/'alias'
    result=subprocess.run(['cmd','/d','/c','mklink','/J',str(link),str(target)],capture_output=True,timeout=5)
    assert result.returncode==0
    assert link.lstat().st_file_attributes & 0x400
    with pytest.raises(w.MetadataPublicationError) as caught:
        i.atomic_record(link/i.LAUNCH_INTENT,{'revision':1})
    assert caught.value.effect=='NO_EFFECT_PROVEN'
    assert list(target.iterdir())==[]
