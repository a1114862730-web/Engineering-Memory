"""Real Gateway concurrency gates; every Receipt uses an isolated Canonical root."""
from contextlib import contextmanager
import asyncio
import inspect
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time

import anyio
import httpx
from mcp.shared._httpx_utils import MCP_DEFAULT_TIMEOUT, MCP_DEFAULT_SSE_READ_TIMEOUT
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolRequest

from console_runtime import mcp_server
from console_runtime.canonical import CanonicalSession
from console_runtime.orchestrator import OrchestratorGateway
from ingestion.pipeline import IngestionPipeline
from tools.sqlite_restore_lab import freeze_seed, receipt_for


PROJECT = "project:sandbox-alpha"
CREDENTIAL = "synthetic-responsiveness-credential"


@contextmanager
def gateway_server(tmp_path, *, serving=None):
    root = tmp_path / "isolated"
    freeze_seed(root)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    mcp, gateway = mcp_server.build_mcp_server(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
        projection_restore_enabled=True, port=port)
    gateway.actors.register("WEB_CHATGPT", credential=CREDENTIAL)
    gateway.bind_actor_project("WEB_CHATGPT", PROJECT)
    app = mcp.streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(
        app, log_config=None, log_level="critical", access_log=False))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    if serving is not None:
        serving.append((server, thread))
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.started
        yield "http://127.0.0.1:%d/mcp" % port, gateway, mcp, root
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
    assert not thread.is_alive(), "Gateway shutdown left an active serving thread"


async def call(endpoint, name, arguments, *, credential=CREDENTIAL, prime_tools=False):
    async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + credential},
            trust_env=False,
            timeout=httpx.Timeout(MCP_DEFAULT_TIMEOUT,
                                  read=MCP_DEFAULT_SSE_READ_TIMEOUT)) as http:
        async with streamable_http_client(endpoint, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                if prime_tools:
                    await session.list_tools()
                return await session.call_tool(name, arguments)


async def wait_until(predicate, seconds=10):
    with anyio.fail_after(seconds):
        while not predicate():
            await anyio.sleep(.005)


@pytest.mark.parametrize("observation", ["emh_actor_context", "emh_health"])
def test_long_real_write_serves_observation_before_writer_finishes(
        tmp_path, monkeypatch, observation):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    hold_active = threading.Event()
    facts = {}
    original_open = IngestionPipeline._open_write_engine
    method_name = "actor_context" if observation == "emh_actor_context" else "health"
    original_observe = getattr(OrchestratorGateway, method_name)

    def held_open(pipeline):
        engine, metrics = original_open(pipeline)
        facts["writer_lock_held"] = engine._writer_lock.held
        facts["blocking_chain"] = [
            {"file": str(Path(frame.filename).name),
             "function": frame.function, "line": frame.lineno}
            for frame in inspect.stack()
            if any(part in frame.filename for part in (
                "mcp", "receipt", "write_loop", "pipeline"))]
        entered.set()
        hold_active.set()
        facts["synchronous_work_thread"] = threading.get_ident()
        start = time.monotonic()
        release.wait(4)
        hold_active.clear()
        facts["held_ms"] = round((time.monotonic() - start) * 1000)
        return engine, metrics

    def observed(gateway, *args, **kwargs):
        facts["observer_handler_entered_before_A_finished"] = not finished.is_set()
        facts["observer_entered_during_synchronous_hold"] = hold_active.is_set()
        return original_observe(gateway, *args, **kwargs)

    monkeypatch.setattr(IngestionPipeline, "_open_write_engine", held_open)
    monkeypatch.setattr(OrchestratorGateway, method_name, observed)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        prefix = (root / "canonical" / "events.jsonl").read_bytes()
        dispatch = _mcp._mcp_server.request_handlers[CallToolRequest]

        async def record_dispatch(req):
            if req.params.name == "emh_submit_engineering_receipt":
                facts["event_loop_thread"] = threading.get_ident()
                start = time.monotonic()
                asyncio.get_running_loop().call_later(.05, lambda: facts.update(
                    event_loop_callback_ms=round((time.monotonic() - start) * 1000)))
            return await dispatch(req)

        _mcp._mcp_server.request_handlers[CallToolRequest] = record_dispatch

        async def scenario():
            results = {}

            async def write():
                try:
                    results["write"] = await call(
                        endpoint, "emh_submit_engineering_receipt",
                        {"receipt": receipt_for("RESPONSIVENESS-A")})
                finally:
                    finished.set()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(write)
                await wait_until(entered.is_set)
                facts["request_B_started"] = True
                start = time.monotonic()
                try:
                    result = await call(endpoint, observation, {} if
                        observation == "emh_actor_context" else {"project_id": PROJECT})
                    facts["observation_ms"] = round((time.monotonic() - start) * 1000)
                    facts["served_while_A_running"] = not finished.is_set()
                    assert not result.isError
                    assert result.structuredContent["status"] == "OK"
                finally:
                    release.set()
            return results["write"].structuredContent

        body = anyio.run(scenario)
        print(json.dumps({"observation": observation, **facts}, sort_keys=True))
        assert body["canonical_effect"] == "CANONICAL_COMMITTED", body
        assert body["approved_by"] == "EMH_MACHINE_CONTRACT"
        assert (root / "canonical" / "events.jsonl").read_bytes().startswith(prefix)
        assert facts["writer_lock_held"]
        assert facts["observer_handler_entered_before_A_finished"]
        assert facts["observer_entered_during_synchronous_hold"]
        assert facts["served_while_A_running"]
        assert facts["observation_ms"] < 2000
        with CanonicalSession(str(root / "canonical")) as canon:
            assert canon.canonical_revision() == body["canonical_revision"]


def test_concurrent_receipts_keep_fifo_commit_order_and_authority(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    order, active = [], []
    original = mcp_server.submit_receipt_input
    original_init = mcp_server._GatewayExecution.__init__
    executions = []

    def capture_execution(execution):
        original_init(execution)
        executions.append(execution)

    def submit(gateway, receipt, **kwargs):
        assert not active, "engineering calls overlapped"
        active.append(receipt["task_id"])
        order.append(receipt["task_id"])
        try:
            if len(order) == 1:
                entered.set()
                assert release.wait(10)
            return original(gateway, receipt, **kwargs)
        finally:
            active.pop()

    monkeypatch.setattr(mcp_server._GatewayExecution, "__init__", capture_execution)
    monkeypatch.setattr(mcp_server, "submit_receipt_input", submit)
    with gateway_server(tmp_path) as (endpoint, gateway, mcp, root):
        prefix = (root / "canonical" / "events.jsonl").read_bytes()

        async def scenario():
            results = {}

            async def write(index):
                results[index] = (await call(endpoint, "emh_submit_engineering_receipt",
                    {"receipt": receipt_for("ORDER-%d" % index)})).structuredContent

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(write, 0)
                await wait_until(entered.is_set)
                for index in range(1, 4):
                    tasks.start_soon(write, index)
                    await wait_until(lambda: executions[0].work.statistics().tasks_waiting == index)
                assert order == ["ORDER-0"]
                release.set()
            return results

        results = anyio.run(scenario)
        assert order == ["ORDER-%d" % i for i in range(4)]
        assert len({r["canonical_revision"] for r in results.values()}) == 4
        for result in results.values():
            assert result["canonical_effect"] == "CANONICAL_COMMITTED"
            assert result["approved_by"] == "EMH_MACHINE_CONTRACT"
        journal = (root / "canonical" / "events.jsonl").read_bytes()
        assert journal.startswith(prefix)
        # The durable append order agrees with admission order, not just completion order.
        positions = [journal.index(("task_id=ORDER-%d" % i).encode(), len(prefix))
                     for i in range(4)]
        assert positions == sorted(positions)
        assert executions[0].work.statistics().borrowed_tokens == 0


def test_worker_failure_reaches_client_and_next_receipt_can_commit(tmp_path, monkeypatch):
    original = mcp_server.submit_receipt_input

    def submit(gateway, receipt, **kwargs):
        if receipt["task_id"] == "FAIL-BEFORE-WRITE":
            raise RuntimeError("synthetic worker failure")
        return original(gateway, receipt, **kwargs)

    monkeypatch.setattr(mcp_server, "submit_receipt_input", submit)
    with gateway_server(tmp_path) as (endpoint, gateway, mcp, root):
        before = (root / "canonical" / "events.jsonl").read_bytes()

        async def scenario():
            failed = await call(endpoint, "emh_submit_engineering_receipt",
                                {"receipt": receipt_for("FAIL-BEFORE-WRITE")})
            assert failed.isError
            assert (root / "canonical" / "events.jsonl").read_bytes() == before
            good = await call(endpoint, "emh_submit_engineering_receipt",
                              {"receipt": receipt_for("AFTER-FAILURE")})
            assert good.structuredContent["canonical_effect"] == "CANONICAL_COMMITTED"

        anyio.run(scenario)


def test_cancellation_joins_active_work_removes_queued_work_and_preserves_context():
    from contextvars import ContextVar

    actor = ContextVar("synthetic_actor", default=None)

    async def scenario():
        execution = mcp_server._GatewayExecution()
        entered, release, finished = (threading.Event() for _ in range(3))
        calls, scopes = [], {}

        @execution.run()
        def write(name):
            calls.append((name, actor.get()))
            if name == "active":
                entered.set()
                assert release.wait(10)
                finished.set()
            return name

        async def invoke(name):
            token = actor.set(name + "-actor")
            try:
                with anyio.CancelScope() as scope:
                    scopes[name] = scope
                    await write(name)
            finally:
                actor.reset(token)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(invoke, "active")
            await wait_until(entered.is_set)
            tasks.start_soon(invoke, "queued")
            await wait_until(lambda: execution.work.statistics().tasks_waiting == 1)
            scopes["active"].cancel()
            scopes["queued"].cancel()
            await wait_until(lambda: execution.work.statistics().tasks_waiting == 0)
            assert execution.work.statistics().borrowed_tokens == 1
            assert not finished.is_set()
            release.set()
        assert finished.is_set()
        assert calls == [("active", "active-actor")]
        assert execution.work.statistics().borrowed_tokens == 0
        assert await write("after") == "after"
        assert calls[-1] == ("after", None)

    anyio.run(scenario)


def test_observation_gateway_is_read_only_and_checks_identity_binding(tmp_path, monkeypatch):
    original = OrchestratorGateway.health

    def health(gateway, project_id):
        assert gateway.read_only
        with pytest.raises(mcp_server.GatewayError) as error:
            _ = gateway.write_loop
        assert error.value.code == "READ_ONLY_GATEWAY"
        return original(gateway, project_id)

    monkeypatch.setattr(OrchestratorGateway, "health", health)
    with gateway_server(tmp_path) as (endpoint, gateway, mcp, root):
        gateway.actors.register("UNBOUND_TEST", credential="synthetic-unbound")
        async def scenario():
            bad = await call(endpoint, "emh_actor_context", {}, credential="invalid-synthetic")
            assert bad.structuredContent["status"] == "ACTOR_CREDENTIAL_INVALID"
            denied = await call(endpoint, "emh_health", {"project_id": PROJECT},
                                credential="synthetic-unbound")
            assert denied.structuredContent["status"] == "ACTOR_NOT_BOUND"
            good = await call(endpoint, "emh_health", {"project_id": PROJECT})
            assert good.structuredContent["status"] == "OK"
        anyio.run(scenario)


def test_direct_asyncio_cancellation_does_not_release_live_worker_slot():
    async def scenario():
        execution = mcp_server._GatewayExecution()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @execution.run()
        def write(name):
            calls.append(name)
            if name == "active":
                entered.set()
                assert release.wait(10)

        first = asyncio.create_task(write("active"))
        await wait_until(entered.is_set)
        first.cancel()
        second = asyncio.create_task(write("second"))
        await wait_until(lambda: execution.work.statistics().tasks_waiting == 1)
        assert not first.done()
        assert calls == ["active"]
        first.cancel()  # Repeated cancellation must not abandon the worker either.
        await anyio.sleep(.02)
        assert not first.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert calls == ["active", "second"]
        assert execution.work.statistics().borrowed_tokens == 0
    anyio.run(scenario)


def test_graceful_shutdown_drains_real_receipt_and_releases_writer(tmp_path, monkeypatch):
    from runtime.engine import JournalEngine

    entered, release = threading.Event(), threading.Event()
    original = IngestionPipeline._open_write_engine
    serving = []

    def held_open(pipeline):
        engine, metrics = original(pipeline)
        entered.set()
        if not release.wait(10):
            engine.close()
            raise AssertionError("shutdown test did not release writer")
        return engine, metrics

    monkeypatch.setattr(IngestionPipeline, "_open_write_engine", held_open)
    with gateway_server(tmp_path, serving=serving) as (endpoint, gateway, mcp, root):
        async def scenario():
            results = []

            async def write():
                results.append(await call(endpoint, "emh_submit_engineering_receipt",
                    {"receipt": receipt_for("SHUTDOWN-DRAIN")}, prime_tools=True))

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(write)
                await wait_until(entered.is_set)
                server, thread = serving[0]
                server.should_exit = True
                await anyio.sleep(.2)
                assert thread.is_alive()
                assert not results
                release.set()
            assert results[0].structuredContent["canonical_effect"] == "CANONICAL_COMMITTED"
        anyio.run(scenario)
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    engine.close()


def test_composed_original_stdio_connector_during_long_receipt(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = IngestionPipeline._open_write_engine

    def held_open(pipeline):
        engine, metrics = original(pipeline)
        entered.set()
        if not release.wait(12):
            engine.close()
            raise AssertionError("Connector did not finish during held write")
        return engine, metrics

    monkeypatch.setattr(IngestionPipeline, "_open_write_engine", held_open)
    with gateway_server(tmp_path) as (endpoint, gateway, mcp, root):
        # Load the baseline Connector unchanged. Only its external profile/credential
        # lookup is replaced by synthetic inputs; no user credential store is accessed.
        workspace = Path(__file__).resolve().parents[2]
        script = "\n".join([
            "import sys",
            "sys.path[:0] = " + repr([str(workspace), str(workspace / "console")]),
            "from console_runtime import stdio_connector as c",
            "from console_runtime.local_connector_profiles import LocalConnectorProfile",
            "profile = LocalConnectorProfile(version='EMH_LOCAL_CONNECTOR_PROFILE_V1',"
            "profile_id='synthetic',expected_instance_id='EMH_LOCAL_USER_DEFAULT',"
            "expected_actor_id='WEB_CHATGPT',expected_project_id=" + repr(PROJECT) + ")",
            "c.load_gateway_proxy = lambda _: c.GatewayProxy(endpoint=" + repr(endpoint)
            + ",credential=" + repr(CREDENTIAL) + ",profile=profile)",
            "raise SystemExit(c.main(['--profile-id','synthetic']))",
        ])
        parameters = StdioServerParameters(
            command=sys.executable, args=["-I", "-B", "-c", script],
            env={"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})

        async def scenario():
            results = {}

            async def write():
                results["write"] = await call(endpoint, "emh_submit_engineering_receipt",
                    {"receipt": receipt_for("COMPOSED-CONNECTOR")})

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(write)
                await wait_until(entered.is_set)
                try:
                    with anyio.fail_after(10):
                        async with stdio_client(parameters) as streams:
                            async with ClientSession(*streams) as session:
                                await session.initialize()
                                assert len((await session.list_tools()).tools) == 12
                                for name, args in (("emh_actor_context", {}),
                                        ("emh_health", {"project_id": PROJECT})):
                                    result = await session.call_tool(name, args)
                                    assert not result.isError
                                    assert result.structuredContent["status"] == "OK"
                                    assert "write" not in results
                finally:
                    release.set()
            assert results["write"].structuredContent["canonical_effect"] == "CANONICAL_COMMITTED"

        anyio.run(scenario)
