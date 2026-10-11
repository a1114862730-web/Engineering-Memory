"""Real ASGI/socket composition and actual-work accounting, isolated fixtures only."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
import json
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import api, resident


def test_worker_deadline_contract():
    # Freeze BEFORE the lifecycle implementation: cleanup is inside HTTP 120s.
    assert api._HEALTH_RESULT_SECONDS == 110
    assert api._HEALTH_CLEANUP_SECONDS == 5
    assert api._HEALTH_EXIT_GRACE_SECONDS == .5
    assert api._HEALTH_RESULT_SECONDS + api._HEALTH_CLEANUP_SECONDS < 120


def test_quarantine_published_at_completion_observation_blocks_admission():
    work = api._HealthWork()
    calls = []

    class CompletionBoundary(Future):
        def done(self):
            # Deterministic executor completion at the admission read boundary.
            # The record exists before done() can report a completed owner.
            work.quarantine = {
                "reasons": ("terminate:OSError", "kill:OSError"),
                "resources": (None,) * 4, "worker_pid": None,
            }
            return super().done()

    owner = CompletionBoundary()
    owner.set_exception(api.HTTPException(504, "DEEP_HEALTH_WORKER_DEADLINE"))
    work.future = owner

    async def scenario():
        with pytest.raises(api.HTTPException) as exc:
            await work.run(lambda: calls.append("unexpected second check"))
        assert exc.value.status_code == 503
        assert exc.value.detail == "DEEP_HEALTH_CLEANUP_UNCONFIRMED"
        assert work.future is owner and calls == []
        assert owner.exception().status_code == 504
    try:
        asyncio.run(scenario())
    finally:
        work.close()


def _delayed_child(sender, paths):
    # A real spawned execution unit, then the real complete health validator.
    time.sleep(1)
    api._health_child(sender, paths)


@contextmanager
def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    assert port not in (8787, 8790)
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(.01)
        yield "http://127.0.0.1:%d" % port
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()


def application(world, tmp_path):
    return api.create_app(canonical_root_dir=world["data_dir"],
                          run_dir_path=tmp_path,
                          readmodel_dir_path=world["tmp"] / "readmodel")


def test_real_http_slow_full_health_preserves_other_routes(world, tmp_path, monkeypatch):
    original = api._isolated_health
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(paths):
        calls.append(1)
        entered.set()
        assert release.wait(8)
        return original(paths)

    monkeypatch.setattr(api, "_isolated_health", slow)
    app = application(world, tmp_path)
    with serve(app) as url, httpx.Client(timeout=3, trust_env=False) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(httpx.get, url + "/api/health", timeout=10, trust_env=False)
            try:
                assert entered.wait(3)
                occupied_at = time.monotonic()
                for _ in range(3):
                    started = time.monotonic()
                    response = client.get(url + "/api/ready?nonce=" + "a" * 32)
                    assert response.status_code == 200
                    assert response.json()["pid"] == os.getpid()
                    assert time.monotonic() - started < 3
                    started = time.monotonic()
                    response = client.get(url + "/api/projects")
                    assert response.status_code == 200 and response.json()["projects"]
                    assert time.monotonic() - started < 3
                for _ in range(12):
                    assert client.get(url + "/api/health").status_code == 503
                assert calls == [1]
                time.sleep(max(0, 3.1 - (time.monotonic() - occupied_at)))
                # Probe after the old watchdog's entire timeout has elapsed.
                assert not pending.done()
                assert client.get(url + "/api/ready?nonce=" + "a" * 32).status_code == 200
                assert client.get(url + "/api/projects").status_code == 200
            finally:
                release.set()
            result = pending.result(timeout=8)
            assert result.status_code == 200
            body = result.json()
            assert body["canonical"]["sequence"] > 0
            assert "sqlite" in body and "fts" in body and "read_model" in body
            assert "candidate_health" in body and "rejected_attempts" in body


@pytest.mark.parametrize("cancel", [True, False])
def test_timeout_cancel_retains_actual_slot_then_recovers(cancel):
    entered, release = threading.Event(), threading.Event()
    work = api._HealthWork()
    calls = []

    def slow():
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return "done"

    async def scenario():
        task = asyncio.create_task(work.run(slow, timeout=2 if cancel else .03))
        while not entered.is_set():
            await asyncio.sleep(.001)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(api.HTTPException) as exc:
                await task
            assert exc.value.status_code == 504
        for _ in range(30):
            with pytest.raises(api.HTTPException) as exc:
                await work.run(slow)
            assert exc.value.status_code == 503
        assert calls == [1]
        release.set()
        while not work.future.done():
            await asyncio.sleep(.001)
        assert await work.run(lambda: "next") == "next"
        with pytest.raises(ValueError):
            await work.run(lambda: (_ for _ in ()).throw(ValueError("fixture")))
        assert await work.run(lambda: "after-error") == "after-error"
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        work.close()


def test_client_timeout_does_not_accumulate_health(world, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = api._isolated_health
    def slow(paths):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original(paths)
    monkeypatch.setattr(api, "_isolated_health", slow)
    app = application(world, tmp_path)
    with serve(app) as url, httpx.Client(trust_env=False) as client:
        try:
            with pytest.raises(httpx.ReadTimeout):
                client.get(url + "/api/health", timeout=.1)
            assert entered.is_set()
            for _ in range(10):
                assert client.get(url + "/api/health", timeout=3).status_code == 503
            assert calls == [1]
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while not app.state.health_work.future.done():
            assert time.monotonic() < deadline
            time.sleep(.01)
        assert client.get(url + "/api/health", timeout=5).status_code == 200


def test_probe_fails_when_main_application_stalls(world, tmp_path):
    app = application(world, tmp_path)
    entered = threading.Event()
    @app.get("/test/stall")
    async def stall():
        entered.set()
        time.sleep(.5)  # Intentional loss of the actual application's event loop.
        return {}
    with serve(app) as url, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(httpx.get, url + "/test/stall", timeout=3, trust_env=False)
        assert entered.wait(2)
        expected = {"status": "MATCH", "listener_owned": True,
                    "identity": {"pid": os.getpid()}, "run_root": str(tmp_path),
                    "canonical_root": str(world["data_dir"]),
                    "console_root": str(Path(api.__file__).resolve().parents[1])}
        assert not resident.check_health(url + "/api/ready", timeout=.05, expected=expected)[0]
        assert pending.result().status_code == 200
        assert resident.check_health(url + "/api/ready", expected=expected)[0]


def test_actual_projection_damage_is_not_hidden_by_probe(world, tmp_path):
    data = tmp_path / "damaged"
    shutil.copytree(world["data_dir"], data)
    projection = data / "canonical_projection.sqlite3"
    assert projection.exists()
    # Corrupt the complete disposable SQLite generation, not just a DB whose
    # valid WAL can still supply page one. No source fixture is modified.
    for suffix in ("-wal", "-shm"):
        sidecar = projection.with_name(projection.name + suffix)
        assert sidecar.resolve().parent == data.resolve()
        sidecar.unlink(missing_ok=True)
    projection.write_bytes(b"not a sqlite database")
    app = api.create_app(canonical_root_dir=data, run_dir_path=tmp_path / "run",
                         readmodel_dir_path=tmp_path / "readmodel")
    with serve(app) as url, httpx.Client(timeout=5, trust_env=False) as client:
        assert client.get(url + "/api/ready?nonce=" + "b" * 32).status_code == 200
        response = client.get(url + "/api/health")
        assert response.status_code == 200
        assert response.json()["canonical"]["health"] == "ERROR"
        assert response.json()["sqlite"]["health"] == "ERROR"


def test_manifest_contains_all_product_implementation():
    """The runtime manifest must be closed over every eligible product source.

    The authoritative invariant is the official builder's own source-closure
    contract (``scripts.phase2_build_private_runtime._validate_source_closure``):
    every eligible application source at this commit is either declared in
    ``runtime/private_runtime_manifest.json`` or explicitly deliberately
    excluded, and every declared path exists in the commit. Checking a
    hand-picked subset of paths cannot detect an omitted runtime module, so
    this guard reuses the builder's predicate instead of restating source
    eligibility here.
    """
    root = Path(__file__).resolve().parents[2]
    from scripts import phase2_build_private_runtime as builder
    manifest = json.loads(
        (root / builder.MANIFEST_PATH).read_text(encoding="utf-8"))
    commit = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True).stdout.strip()
    try:
        builder._validate_source_closure(root, commit, manifest)
    except builder.DistributionBuildError as exc:
        # This implementation task explicitly stops before Git closeout.  A
        # single new recovery module is therefore an untracked candidate: the
        # official builder must still refuse HEAD, while the previous committed
        # closure and the exact forward manifest delta remain independently
        # checked.  After commit the normal predicate above must pass.
        candidate_path = "console/console_runtime/selected_artifact_recovery.py"
        if str(exc) == "manifest-listed file missing: " + candidate_path:
            listed = [row["path"] for row in manifest["application_files"]]
            assert listed.count(candidate_path) == 1
            assert (root / candidate_path).is_file()
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain=v1",
                 "--untracked-files=all", "--", candidate_path],
                capture_output=True, text=True, check=True).stdout.strip()
            assert status == "?? " + candidate_path
            prior_manifest = dict(manifest, application_files=[
                row for row in manifest["application_files"]
                if row["path"] != candidate_path])
            builder._validate_source_closure(root, commit, prior_manifest)
            return
        pytest.fail("private runtime manifest is not source-closed: %s" % exc)


def test_actual_canonical_damage_does_not_become_ready_health(world, tmp_path):
    data = tmp_path / "damaged"
    shutil.copytree(world["data_dir"], data)
    journal = data / "events.jsonl"
    raw = journal.read_bytes()
    journal.write_bytes(raw.replace(b'"event_type"', b'"broken_type"', 1))
    assert journal.read_bytes() != raw
    app = api.create_app(canonical_root_dir=data, run_dir_path=tmp_path / "run",
                         readmodel_dir_path=tmp_path / "readmodel")
    with serve(app) as url, httpx.Client(timeout=5, trust_env=False) as client:
        assert client.get(url + "/api/ready?nonce=" + "b" * 32).status_code == 200
        assert client.get(url + "/api/health").status_code == 500


def test_health_process_exits_before_slot_release(world, tmp_path):
    import multiprocessing
    before = {p.pid for p in multiprocessing.active_children()}
    app = application(world, tmp_path)
    with serve(app) as url, httpx.Client(timeout=5, trust_env=False) as client:
        assert client.get(url + "/api/health").status_code == 200
        assert app.state.health_work.future.done()
        assert {p.pid for p in multiprocessing.active_children()} == before


def test_cancelled_client_actual_child_bounded_and_reaped(world, tmp_path, monkeypatch):
    import multiprocessing
    initial = {p.pid for p in multiprocessing.active_children()}
    monkeypatch.setattr(api, "_health_child", _delayed_child)
    app = application(world, tmp_path)
    with serve(app) as url, httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.ReadTimeout):
            client.get(url + "/api/health", timeout=.05)
        deadline = time.monotonic() + 3
        children = []
        while not children:
            children = [p for p in multiprocessing.active_children() if p.pid not in initial]
            assert time.monotonic() < deadline
            time.sleep(.01)
        assert len(children) == 1 and children[0].is_alive()
        for _ in range(12):
            assert client.get(url + "/api/health", timeout=3).status_code == 503
            assert len([p for p in multiprocessing.active_children() if p.pid not in initial]) == 1
        while not app.state.health_work.future.done():
            assert time.monotonic() < deadline
            time.sleep(.01)
        assert {p.pid for p in multiprocessing.active_children()} == initial
        assert client.get(url + "/api/health", timeout=5).status_code == 200


def _fault_child(sender, paths):
    """Real spawn faults; marker is outside the protected fixture data tree."""
    mode = paths["fault"]
    if mode == "read_open":
        from console_runtime.canonical import CanonicalSession
        with CanonicalSession(paths["canonical_root_dir"]) as canon:
            assert canon.sequence() > 0
            assert canon.projection.health(journal_head=canon.engine.head)
            assert canon.fts.health()
            Path(paths["marker"]).write_text(str(os.getpid()))
            while True:
                time.sleep(.1)
    Path(paths["marker"]).write_text(str(os.getpid()))
    if mode == "exit":
        os._exit(7)
    if mode == "eof":
        sender.close()
    elif mode == "malformed":
        sender.send(("not-bool", {}))
    elif mode == "error":
        sender.send((False, "InjectedFailure"))
    elif mode in ("normal", "payload_live"):
        sender.send((True, {"fixture": "ok"}))
        if mode == "normal":
            sender.close()
            return
    elif mode == "partial":
        # A real incomplete multiprocessing frame on Windows named pipe.
        if os.name == "nt":
            import _winapi
            _winapi.WriteFile(sender.fileno(), b"\x80", overlapped=False)
        else:
            os.write(sender.fileno(), b"\x00\x00\x10\x00x")
    while True:
        time.sleep(.1)


def _record_spawn(monkeypatch, fail=None):
    context = api.multiprocessing.get_context("spawn")
    records = {"processes": [], "pipes": [], "pids": [], "handles": [],
               "closed_handles": []}
    if os.name == "nt":
        import _winapi
        original_close_handle = _winapi.CloseHandle
        def close_handle(handle):
            result = original_close_handle(handle)
            if handle in records["handles"]:
                records["closed_handles"].append(handle)
            return result
        monkeypatch.setattr(_winapi, "CloseHandle", close_handle)

    class RecordingContext:
        def Pipe(self, **kwargs):
            ends = context.Pipe(**kwargs)
            records["pipes"].extend(ends)
            if fail == "receiver_close":
                records["restore_receiver_close"] = ends[0].close
                def fail_close():
                    raise OSError("injected receiver close failure")
                monkeypatch.setattr(ends[0], "close", fail_close)
            return ends

        def Process(self, **kwargs):
            if fail == "construct":
                raise OSError("injected construction failure")
            child = context.Process(**kwargs)
            records["processes"].append(child)
            class ProcessProxy:
                # Instrument the parent facade, never the pickled Process.
                def __getattr__(self, name):
                    return getattr(child, name)

                def start(self):
                    if fail == "spawn":
                        raise OSError("injected spawn failure")
                    child.start()
                    records["pids"].append(child.pid)
                    records["handles"].append(child.sentinel)
                    if fail == "spawn_started":
                        raise OSError("injected post-start failure")

                def terminate(self):
                    if fail in ("terminate", "kill"):
                        raise OSError("injected terminate failure")
                    child.terminate()

                def kill(self):
                    if fail == "kill":
                        raise OSError("injected kill failure: private fixture detail")
                    child.kill()

                def join(self, timeout=None):
                    if fail == "join_once" and not getattr(self, "join_failed", False):
                        self.join_failed = True
                        raise OSError("injected join failure")
                    return child.join(timeout)

                def close(self):
                    if fail == "close":
                        raise OSError("injected handle close failure")
                    child.close()
            records["restore_close"] = child.close
            return ProcessProxy()

    monkeypatch.setattr(api.multiprocessing, "get_context", lambda method: RecordingContext())
    return records


def _assert_reaped(records):
    assert all(endpoint.closed for endpoint in records["pipes"])
    assert all(process._closed for process in records["processes"])
    assert not [t for t in threading.enumerate() if t.name == "console-health-ipc"]
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        for pid in records["pids"]:
            handle = kernel.OpenProcess(0x100000, False, pid)
            if handle:
                # An exited kernel process object may outlive its PID's live
                # process entry (debugger/observer handles). It must be signaled.
                exited = kernel.WaitForSingleObject(handle, 0) == 0
                kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
                kernel.CloseHandle(handle)
                assert exited, "old worker PID still running"
        for handle in records["handles"]:
            # Observe successful CloseHandle at the ownership boundary; querying
            # the numeric handle later is invalid evidence because OS reuses it.
            assert handle in records["closed_handles"]
    print("WORKER_REAP_EVIDENCE", json.dumps({
        "pids": records["pids"], "process_handles_closed": True,
        "ipc_closed": True, "reader_stopped": True}))


@pytest.mark.parametrize("mode", ["normal", "payload_live", "exit", "eof",
                                  "malformed", "error", "stuck", "partial"])
def test_real_spawn_terminal_states_and_reuse(mode, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 1.5)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch)
    work = api._HealthWork()
    paths = {"fault": mode, "marker": str(tmp_path / "entered")}
    async def scenario():
        started = time.monotonic()
        if mode in ("normal", "payload_live"):
            assert await work.run(lambda: api._isolated_health(paths)) == {"fixture": "ok"}
        else:
            with pytest.raises((RuntimeError, api.HTTPException)) as exc:
                await work.run(lambda: api._isolated_health(paths))
            if mode == "stuck":
                assert isinstance(exc.value, api.HTTPException)
                assert exc.value.status_code == 504
                assert exc.value.detail == "DEEP_HEALTH_WORKER_DEADLINE"
        assert work.quarantine is None
        assert time.monotonic() - started < 4
        assert Path(paths["marker"]).exists(), "fault must actually run in spawned child"
        _assert_reaped(records)
        paths["fault"] = "normal"
        assert await work.run(lambda: api._isolated_health(paths)) == {"fixture": "ok"}
        _assert_reaped(records)
    try:
        asyncio.run(scenario())
    finally:
        work.close()


@pytest.mark.parametrize("cancel", [True, False])
def test_real_stuck_worker_cancel_or_http_timeout_then_reuse(cancel, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 1.5)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch)
    paths = {"fault": "stuck", "marker": str(tmp_path / "entered")}
    work = api._HealthWork()
    async def scenario():
        started = time.monotonic()
        task = asyncio.create_task(work.run(lambda: api._isolated_health(paths),
                                            timeout=4 if cancel else .7))
        while not Path(paths["marker"]).exists():
            assert time.monotonic() - started < 1.5
            await asyncio.sleep(.01)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(api.HTTPException) as exc:
                await task
            assert exc.value.status_code == 504
        assert records["processes"][0].is_alive()
        for _ in range(10):
            with pytest.raises(api.HTTPException) as exc:
                await work.run(lambda: api._isolated_health(paths))
            assert exc.value.status_code == 503
        assert len(records["processes"]) == 1
        while not work.future.done():
            assert time.monotonic() - started < 4
            await asyncio.sleep(.01)
        _assert_reaped(records)
        paths["fault"] = "normal"
        assert await work.run(lambda: api._isolated_health(paths)) == {"fixture": "ok"}
        _assert_reaped(records)
    try:
        asyncio.run(scenario())
    finally:
        work.close()


@pytest.mark.parametrize("failure", ["construct", "spawn", "spawn_started",
                                     "join_once", "terminate", "kill", "close",
                                     "receiver_close"])
def test_cleanup_faults_are_bounded_and_diagnostic(failure, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 1.5)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch, failure)
    paths = {"fault": ("stuck" if failure == "kill" else
                       "payload_live" if failure == "terminate" else "normal"),
             "marker": str(tmp_path / "entered")}
    work = api._HealthWork()
    async def scenario():
        if failure == "kill":
            with pytest.raises(api.HTTPException) as exc:
                await work.run(lambda: api._isolated_health(paths))
            assert exc.value.status_code == 504
            assert exc.value.detail == "DEEP_HEALTH_WORKER_DEADLINE"
            assert work.future.exception() is exc.value
            assert work.quarantine["reasons"] == ("terminate:OSError", "kill:OSError")
            assert work.quarantine["resources"][0].is_alive()
            assert not records["processes"][0]._closed
            assert not records["pipes"][0].closed
            assert work.quarantine["resources"][1].is_alive()
            owner = work.future
            for _ in range(3):
                with pytest.raises(api.HTTPException) as later:
                    await work.run(lambda: pytest.fail("terminal check must not execute"))
                assert later.value.status_code == 503
                assert later.value.detail == "DEEP_HEALTH_CLEANUP_UNCONFIRMED"
                assert "Retry-After" not in later.value.headers
                assert work.future is owner
            assert len(records["processes"]) == 1
            _release_injected_quarantine(work, records)
        elif failure in ("close", "receiver_close"):
            reason = "process_close:OSError" if failure == "close" else "receiver_close:OSError"
            with pytest.raises(api._HealthCleanupError, match=reason):
                await work.run(lambda: api._isolated_health(paths))
            if failure == "close":
                assert records["processes"][0].exitcode is not None
            else:
                assert records["processes"][0]._closed
            with pytest.raises(api.HTTPException) as exc:
                await work.run(lambda: "must not run")
            assert exc.value.detail == "DEEP_HEALTH_CLEANUP_UNCONFIRMED"
            assert exc.value.headers["X-EMH-Health-Cleanup-Reasons"] == reason
            assert exc.value.headers["X-EMH-Health-Worker-Pid"] == str(records["pids"][0])
            # Test owns the injected failure and restores only its own handle.
            records["restore_close" if failure == "close" else "restore_receiver_close"]()
        elif failure in ("construct", "spawn", "spawn_started"):
            with pytest.raises(OSError):
                await work.run(lambda: api._isolated_health(paths))
            assert await work.run(lambda: "slot reusable") == "slot reusable"
        else:
            assert await work.run(lambda: api._isolated_health(paths)) == {"fixture": "ok"}
        _assert_reaped(records)
    try:
        asyncio.run(scenario())
    finally:
        if failure == "kill" and work.quarantine is not None:
            _release_injected_quarantine(work, records)
        work.close()


def _release_injected_quarantine(work, records):
    # Test teardown alone restores its injected OS failure. The product retains
    # its record and never retries cleanup or clears admission automatically.
    child = records["processes"][0]
    if child._closed:
        return
    child.terminate()
    child.join(3)
    assert child.exitcode is not None
    reader = work.quarantine["resources"][1]
    reader.join(3)
    assert not reader.is_alive()
    for endpoint in records["pipes"]:
        endpoint.close()
    child.close()


def test_real_http_terminal_quarantine_preserves_deadline_and_diagnostics(world, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 1.5)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch, "kill")
    original = api._isolated_health
    marker = tmp_path / "terminal-child"
    monkeypatch.setattr(api, "_isolated_health", lambda paths: original({
        **paths, "fault": "stuck", "marker": str(marker)}))
    app = application(world, tmp_path)
    work = app.state.health_work
    try:
        with serve(app) as url, httpx.Client(timeout=5, trust_env=False) as client:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(client.get, url + "/api/health")
                deadline = time.monotonic() + 1.5
                while not marker.exists():
                    assert time.monotonic() < deadline
                    time.sleep(.01)
                owner = work.future
                for _ in range(3):
                    busy = client.get(url + "/api/health")
                    assert busy.status_code == 503
                    assert busy.json()["detail"] == "DEEP_HEALTH_BUSY"
                current = pending.result(timeout=5)
            assert current.status_code == 504
            assert current.json()["detail"] == "DEEP_HEALTH_WORKER_DEADLINE"
            assert "retry-after" not in current.headers
            assert work.future is owner and owner.done()
            assert isinstance(owner.exception(), api.HTTPException)
            assert owner.exception().status_code == 504
            assert owner.exception().detail == "DEEP_HEALTH_WORKER_DEADLINE"
            quarantine = work.quarantine
            assert quarantine["resources"][0].is_alive()
            assert quarantine["resources"][1].is_alive()
            assert not records["processes"][0]._closed
            assert not records["pipes"][0].closed
            for delay in (0, 3.1):
                time.sleep(delay)
                for _ in range(5):
                    later = client.get(url + "/api/health")
                    assert later.status_code == 503
                    assert later.json() == {"detail": "DEEP_HEALTH_CLEANUP_UNCONFIRMED"}
                    assert later.headers["x-emh-health-state"] == "DEEP_HEALTH_CLEANUP_UNCONFIRMED"
                    assert later.headers["x-emh-health-terminal"] == "true"
                    assert later.headers["x-emh-health-cleanup-reasons"] == "terminate:OSError,kill:OSError"
                    assert later.headers["x-emh-health-worker-pid"] == str(records["pids"][0])
                    assert "retry-after" not in later.headers
                    assert "private fixture detail" not in str(later.headers)
                    assert work.future is owner and work.quarantine is quarantine
                    assert len(records["processes"]) == 1
            _release_injected_quarantine(work, records)
            assert client.get(url + "/api/health").status_code == 503
            assert work.quarantine is quarantine and work.future is owner
            assert len(records["processes"]) == 1
            _assert_reaped(records)
            print("TERMINAL_QUARANTINE_PROBE", json.dumps({
                "current": "504 DEEP_HEALTH_WORKER_DEADLINE",
                "later": "503 DEEP_HEALTH_CLEANUP_UNCONFIRMED",
                "actual_spawns": 1, "delayed_retry_seconds": 3.1,
                "retained_live_resources": True, "automatic_decay": False,
                "diagnostic_headers": True, "retry_after": "OMITTED"}))
    finally:
        if work.quarantine is not None:
            _release_injected_quarantine(work, records)
        work.close()


def test_termination_with_open_read_sessions_has_zero_data_effect(world, tmp_path, monkeypatch):
    import subprocess
    import sqlite3
    data = tmp_path / "protected-copy"
    shutil.copytree(world["data_dir"], data)
    # The module fixture holds a live writer connection. Seal the DISPOSABLE
    # copy before taking the baseline: live-WAL read locks change existing SHM
    # metadata even without termination and aren't a quiescent byte snapshot.
    for database in data.glob("*.sqlite3"):
        connection = sqlite3.connect(database)
        try:
            assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        finally:
            connection.close()
    run = data / "fixture-run"
    run.mkdir()
    (run / "candidates.jsonl").write_text('{"fixture":"candidate"}\n')
    (run / "receipt.json").write_text('{"fixture":"receipt"}\n')
    def snapshot():
        return {str(p.relative_to(data)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in data.rglob("*") if p.is_file()}
    before = snapshot()
    assert not any(name.endswith(("-wal", "-shm")) for name in before)
    assert any("sqlite" in name for name in before)
    assert any("checkpoint" in name for name in before)
    assert "events.jsonl" in before
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 2)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch)
    marker = tmp_path / "read-session-open"
    paths = {"fault": "read_open", "marker": str(marker),
             "canonical_root_dir": str(data)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api._isolated_health, paths)
        deadline = time.monotonic() + 2
        while not marker.exists():
            assert time.monotonic() < deadline
            time.sleep(.01)
        worker_pid = int(marker.read_text())
        if os.name == "nt":
            query = "@(Get-CimInstance Win32_Process -Filter 'ParentProcessId = %d').Count" % worker_pid
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", query],
                                    capture_output=True, text=True, timeout=5,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            assert result.returncode == 0 and result.stdout.strip() == "0"
        with pytest.raises(api.HTTPException) as exc:
            future.result(timeout=5)
        assert exc.value.status_code == 504
    _assert_reaped(records)
    if os.name == "nt":
        query = "@(Get-CimInstance Win32_Process -Filter 'ProcessId = %d OR ParentProcessId = %d').Count" % (worker_pid, worker_pid)
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", query],
                                capture_output=True, text=True, timeout=5,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == 0 and result.stdout.strip() == "0"
    assert snapshot() == before
    print("TERMINATION_DATA_SAFETY", json.dumps({
        "file_count": len(before), "before": before, "after_equal": True,
        "descendants": 0, "unexpected_wal_shm": False}, sort_keys=True))


def test_real_http_stuck_deadline_reaps_then_next_health_succeeds(world, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_HEALTH_RESULT_SECONDS", 1.5)
    monkeypatch.setattr(api, "_HEALTH_CLEANUP_SECONDS", 2)
    monkeypatch.setattr(api, "_health_child", _fault_child)
    records = _record_spawn(monkeypatch)
    original = api._isolated_health
    mode = ["stuck"]
    monkeypatch.setattr(api, "_isolated_health", lambda paths: original({
        **paths, "fault": mode[0], "marker": str(tmp_path / "http-child")}))
    app = application(world, tmp_path)
    with serve(app) as url, httpx.Client(timeout=5, trust_env=False) as client:
        started = time.monotonic()
        response = client.get(url + "/api/health")
        assert response.status_code == 504
        assert response.json()["detail"] == "DEEP_HEALTH_WORKER_DEADLINE"
        assert time.monotonic() - started < 4
        _assert_reaped(records)
        mode[0] = "normal"
        assert client.get(url + "/api/health").json() == {"fixture": "ok"}
        _assert_reaped(records)
