"""Gateway generation switch, request isolation, and bounded restore logs."""
import inspect

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime.mcp_server import (
    _restore_request_summary,
    build_mcp_server,
)
from ingestion.projection_restore import restore_enabled


CREDENTIAL = "fastpath-runtime-test-token-0001"


def _server(world, enabled, port):
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(world["canonical"]),
        run_dir_path=str(world["run_dir"]),
        readmodel_dir_path=str(world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
        host="127.0.0.1", port=port,
        projection_restore_enabled=enabled)
    gateway.actors.register("FASTPATH_TEST", credential=CREDENTIAL)
    gateway.bind_actor_project("FASTPATH_TEST", "project:sandbox-alpha")
    return mcp, gateway


def test_formal_runtime_switch_is_startup_bound_default_off(gateway_world):
    parameter = inspect.signature(build_mcp_server).parameters[
        "projection_restore_enabled"]
    assert parameter.default is False
    default, _gateway = _server(gateway_world, False, 8790)
    enabled, _gateway = _server(gateway_world, True, 8791)
    assert default._emh_projection_restore_enabled is False
    assert enabled._emh_projection_restore_enabled is True


def test_restore_summary_distinguishes_zero_fallback_direct_and_exception():
    zero = _restore_request_summary("GEN-1", False, [], "COMPLETE")
    assert zero["observation_status"] == "ZERO_RESTORE"
    assert zero["opens"] == zero["direct_restore_count"] == 0
    assert zero["checkpoint_id"] is None
    assert zero["canonical_revision"] is None
    assert zero["unavailable_fields"] == []

    fallback = _restore_request_summary("GEN-2", True, [{
        "path": "FULL_REPLAY", "fallback_reason": "PROJECTION_MISSING",
        "restore_ms": 1.0, "chain_scan_ms": 2.0,
        "tail_replay_ms": 3.0, "checkpoint_id": "CHK-TEST",
        "canonical_revision": "journal:" + "a" * 64,
    }], "COMPLETE")
    assert fallback["observation_status"] == "ALL_FALLBACK"
    assert fallback["full_replay_count"] == 1
    assert fallback["fallback_reasons"] == ["PROJECTION_MISSING"]

    failed = _restore_request_summary("GEN-3", True, [{
        "path": "FAIL_CLOSED", "fallback_reason": None,
        "restore_ms": 0.0, "chain_scan_ms": 1.0,
        "tail_replay_ms": 0.0, "checkpoint_id": None,
        "canonical_revision": None,
    }], "ERROR")
    assert failed["request_status"] == "ERROR"
    assert failed["fail_closed_count"] == 1
    assert failed["observation_status"] == "OBSERVED"

    incomplete = _restore_request_summary("GEN-4", True, [{
        "path": "FULL_REPLAY", "fallback_reason": None,
        "checkpoint_id": None, "canonical_revision": None,
    }], "COMPLETE")
    assert incomplete["restore_ms"] is None
    assert incomplete["chain_scan_ms"] is None
    assert incomplete["tail_ms"] is None
    assert incomplete["unavailable_fields"] == [
        "chain_scan_ms", "restore_ms", "tail_replay_ms"]


def test_concurrent_on_and_off_requests_do_not_leak_context(gateway_world):
    on_mcp, on_gateway = _server(gateway_world, True, 8790)
    off_mcp, off_gateway = _server(gateway_world, False, 8791)

    def observed_health(project_id):
        return {
            "status": "OK",
            "project": {"project_id": project_id},
            "result": {"request_restore_enabled": restore_enabled()},
        }

    on_gateway.health = observed_health
    off_gateway.health = observed_health
    results = {}

    async def call(name, app, port):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:%d" % port,
                headers={"Authorization": "Bearer " + CREDENTIAL}) as http:
            async with streamable_http_client(
                    "http://127.0.0.1:%d/mcp" % port,
                    http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        "emh_health", {"project_id": "project:sandbox-alpha"})
                    results[name] = result.structuredContent["result"][
                        "request_restore_enabled"]

    async def run():
        on_app = on_mcp.streamable_http_app()
        off_app = off_mcp.streamable_http_app()
        async with on_app.router.lifespan_context(on_app), \
                off_app.router.lifespan_context(off_app):
            async with anyio.create_task_group() as group:
                group.start_soon(call, "on", on_app, 8790)
                group.start_soon(call, "off", off_app, 8791)

    anyio.run(run)
    assert results == {"on": True, "off": False}
    assert restore_enabled() is False


def test_exception_path_resets_request_context(gateway_world, caplog):
    mcp, gateway = _server(gateway_world, True, 8790)

    def failed_health(_project_id):
        assert restore_enabled() is True
        raise RuntimeError("SYNTHETIC_REQUEST_FAILURE")

    gateway.health = failed_health
    app = mcp.streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers={"Authorization": "Bearer " + CREDENTIAL}) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool(
                            "emh_health",
                            {"project_id": "project:sandbox-alpha"})
                        assert result.isError is True

    with caplog.at_level("INFO", logger="emh.mcp"):
        anyio.run(run)
    assert restore_enabled() is False
    summaries = [record.message for record in caplog.records
                 if record.message.startswith("RESTORE_REQUEST_SUMMARY ")]
    assert summaries
    assert '"request_status":"TOOL_ERROR"' in summaries[-1]
