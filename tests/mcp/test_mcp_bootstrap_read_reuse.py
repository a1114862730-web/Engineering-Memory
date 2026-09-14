"""Authenticated transport, FIFO timing and cancellation cleanup regressions."""
import asyncio
import json
import threading
import time

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime.bootstrap import measure_request, timing_summary
from console_runtime.canonical import CanonicalSession, _REQUEST_READ
from console_runtime.mcp_server import build_mcp_server, _GatewayExecution
from ingestion.projection_restore import restore_mode
from tools.sqlite_restore_lab import freeze_seed, gateway_for


def test_real_mcp_requests_each_authenticate_and_open_once(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="emh.mcp")
    root = tmp_path / "seed"
    freeze_seed(root)
    mcp, gateway = build_mcp_server(canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"), readmodel_dir_path=str(root / "readmodel"),
        projection_restore_enabled=True)
    for actor in ("REUSE_A", "REUSE_B"):
        gateway.actors.register(actor, credential="isolated-reuse-test-" + actor)
        gateway.bind_actor_project(actor, "project:sandbox-alpha")
    responses, diagnostics = [], []
    async def run():
        app = mcp.streamable_http_app()
        async with app.router.lifespan_context(app):
            for actor, project in (("REUSE_A", "project:sandbox-alpha"),
                                   ("REUSE_B", "project:sandbox-alpha"),
                                   ("REUSE_A", "project:sandbox-beta"),
                                   ("REUSE_A", "project:sandbox-alpha")):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        headers={"Authorization": "Bearer isolated-reuse-test-" + actor}) as http:
                    async with streamable_http_client("http://127.0.0.1:8790/mcp", http_client=http) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            result = await session.call_tool("emh_bootstrap", {"project_id": project})
                            responses.append(result.structuredContent)
                            diagnostics.append(mcp._emh_runtime_diagnostics.snapshot()["fastpath"]["last_completed_request"])
    anyio.run(run)
    for index in (0, 1, 3):
        assert responses[index]["status"] == "ENGINEERING_CONTEXT_READY"
        assert responses[index]["actor"]["actor_id"] == ("REUSE_B" if index == 1 else "REUSE_A")
        assert responses[index]["project_resolution"]["project_id"] == "project:sandbox-alpha"
        assert diagnostics[index]["opens"] == 1
        assert diagnostics[index]["direct_restore_count"] == 1
        assert ("correlation_id=" + diagnostics[index]["correlation_id"]) in caplog.text
        timing = diagnostics[index]["request_timing"]
        assert timing["queue_wait_ms"] >= 0
        assert timing["service_ms"] >= timing["bootstrap_ms"]
        assert timing["serialization_ms"] == "NOT_MEASURED"
    assert responses[2]["status"] != "ENGINEERING_CONTEXT_READY"
    assert "isolated-reuse-test-" not in json.dumps(diagnostics)
    assert _REQUEST_READ.get() is None


def test_fifo_queue_and_started_cancellation_join_release_view(tmp_path):
    root = tmp_path / "seed"
    freeze_seed(root)
    gateway = gateway_for(root)
    entered, release = threading.Event(), threading.Event()
    views = []
    async def run():
        execution = _GatewayExecution()
        @execution.run()
        def work(block):
            with restore_mode(True), gateway.bootstrap_read_scope(
                    "project:sandbox-alpha", actor_id="REUSE_TEST") as view:
                views.append(view)
                with CanonicalSession(gateway.data_dir) as reader:
                    revision = reader.canonical_revision()
                if block:
                    entered.set()
                    assert release.wait(5)
                return revision
        with measure_request() as first:
            running = asyncio.create_task(work(True))
            while not entered.is_set():
                await asyncio.sleep(0.001)
            with measure_request() as second:
                queued = asyncio.create_task(work(False))
                await asyncio.sleep(0.03)
                running.cancel()
                await asyncio.sleep(0.01)
                assert not running.done()  # cancellation still joins active work
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await running
                assert await queued
            assert second["queue_wait_ms"] >= 20
            assert first["service_ms"] >= 30
            assert timing_summary(second)["serialization_ms"] == "NOT_MEASURED"
        assert await work(False)
    anyio.run(run)
    assert len(views) == 3 and len({id(view) for view in views}) == 3
    assert all(not view.active and view.session is None for view in views)
    assert _REQUEST_READ.get() is None
