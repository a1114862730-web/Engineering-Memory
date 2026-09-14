"""Real ASGI/socket composition and actual-work accounting, isolated fixtures only."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time

import httpx
import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import api, resident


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
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "runtime/private_runtime_manifest.json").read_text())
    names = {entry["path"] for entry in manifest["application_files"]}
    assert {"console/console_runtime/api.py", "console/console_runtime/resident.py",
            "console/console_runtime/windows_installation.py"} <= names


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
