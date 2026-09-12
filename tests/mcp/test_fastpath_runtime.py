"""Gateway generation switch, request isolation, and bounded restore logs."""
import inspect
import json
import sqlite3

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime.mcp_server import (
    McpRuntimeDiagnostics,
    _restore_request_summary,
    build_mcp_server,
)
from console_runtime.orchestrator import OrchestratorGateway
from ingestion.projection_restore import restore_enabled
from runtime.engine import JournalEngine
from runtime.ids import new_event_id
from tools.sqlite_restore_lab import freeze_seed


CREDENTIAL = "fastpath-runtime-test-token-0001"
CHECKPOINT = "CHK-" + "0" * 26
REVISION = "journal:" + "a" * 64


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


def test_concurrent_on_and_off_requests_do_not_leak_context(gateway_world, monkeypatch):
    on_mcp, on_gateway = _server(gateway_world, True, 8790)
    off_mcp, off_gateway = _server(gateway_world, False, 8791)

    def observed_health(self, project_id):
        return {
            "status": "OK",
            "project": {"project_id": project_id},
            "result": {"request_restore_enabled": restore_enabled()},
        }

    monkeypatch.setattr(OrchestratorGateway, "health", observed_health)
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


def test_exception_path_resets_request_context(gateway_world, caplog, monkeypatch):
    mcp, gateway = _server(gateway_world, True, 8790)

    def failed_health(self, _project_id):
        assert restore_enabled() is True
        raise RuntimeError("SYNTHETIC_REQUEST_FAILURE")

    monkeypatch.setattr(OrchestratorGateway, "health", failed_health)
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
    diagnostics = mcp._emh_runtime_diagnostics.snapshot()["fastpath"]
    assert diagnostics["completed_request_count"] == 1
    assert diagnostics["last_completed_request"]["request_status"] == "TOOL_ERROR"


def _restore(path="DIRECT_RESTORE", **changes):
    return {
        "path": path, "fallback_reason": None,
        "restore_ms": 1.25, "chain_scan_ms": 2.5, "tail_replay_ms": 3.75,
        "checkpoint_id": CHECKPOINT, "canonical_revision": REVISION,
        **changes,
    }


def _complete(diagnostics, restores, status="COMPLETE"):
    summary = _restore_request_summary(
        diagnostics.gateway_runtime_id, True, restores, status)
    diagnostics.observe_restore_completion("emh_health", summary)
    return diagnostics.snapshot()["fastpath"]


def test_generation_local_aggregation_tracks_every_path_and_missing_measurement():
    diagnostics = McpRuntimeDiagnostics(True)
    initial = diagnostics.snapshot()["fastpath"]
    assert initial["observation_status"] == "NO_COMPLETED_REQUESTS"
    assert initial["completed_request_count"] == 0
    assert initial["last_completed_request"] is None
    assert set(initial["timing"].values()) == {None}
    state = _complete(diagnostics, [])
    assert state["observation_status"] == "ZERO_RESTORE"
    state = _complete(diagnostics, [
        _restore(), _restore("RESTORE_PLUS_TAIL"),
        _restore("FULL_REPLAY", fallback_reason="PROJECTION_MISSING"),
        _restore("FAIL_CLOSED"),
    ], "TOOL_ERROR")
    assert state["completed_request_count"] == 2
    assert state["opens"] == 4
    assert state["path_counts"] == {
        "DIRECT_RESTORE": 1, "RESTORE_PLUS_TAIL": 1, "FULL_REPLAY": 1}
    assert state["fail_closed_count"] == 1
    assert state["fallback"] == {
        "count": 1, "reasons": {"PROJECTION_MISSING": 1}}
    assert state["timing"] == {
        "restore_ms": 5, "chain_scan_ms": 10, "tail_ms": 15}
    assert state["canonical_revision"] == REVISION
    assert state["checkpoint_id"] == CHECKPOINT
    assert state["diagnostic_only"] is True
    assert state["canonical_fact"] is False
    assert state["generation_bound"] is True
    assert state["current_health_request_not_included_until_completed"] is True
    incomplete = _restore()
    del incomplete["chain_scan_ms"]
    state = _complete(diagnostics, [incomplete])
    assert state["timing"]["chain_scan_ms"] is None
    assert "chain_scan_ms" in state["last_completed_request"]["unavailable_fields"]
    state = _complete(diagnostics, [_restore()])
    assert state["timing"]["chain_scan_ms"] is None


def test_disabled_full_replay_is_not_reported_as_fallback():
    summary = _restore_request_summary(
        "GEN-OFF", False, [_restore("FULL_REPLAY")], "COMPLETE")
    assert summary["observation_status"] == "OBSERVED"
    assert summary["fallback_count"] == 0
    assert summary["full_replay_count"] == 1


def test_reason_accumulation_is_closed_bounded_and_payload_free():
    diagnostics = McpRuntimeDiagnostics(True)
    for index in range(1000):
        state = _complete(diagnostics, [_restore(
            "FULL_REPLAY", fallback_reason="UNBOUNDED_SECRET_%d" % index)])
    assert state["fallback"] == {
        "count": 1000, "reasons": {"OTHER_RESTORE_REASON": 1000}}
    assert state["observation_status"] == "ALL_FALLBACK"
    serialized = json.dumps(state, allow_nan=False)
    assert "UNBOUNDED_SECRET" not in serialized
    assert len(serialized) < 5000
    # Snapshot mutation cannot alter the in-memory generation.
    state["path_counts"]["FULL_REPLAY"] = -1
    assert diagnostics.snapshot()["fastpath"]["path_counts"]["FULL_REPLAY"] == 1000


def test_untrusted_restore_diagnostics_cannot_expose_paths_or_nonfinite_timing():
    raw = r"C:\private\secret-token-value"
    summary = _restore_request_summary("GEN-SAFE", True, [_restore(
        raw, fallback_reason=raw, checkpoint_id=raw, canonical_revision=raw,
        restore_ms=float("nan"), chain_scan_ms=float("inf"), tail_replay_ms=-1,
        identity={"raw_path": raw}, secret=raw)], "COMPLETE")
    assert raw not in json.dumps(summary, allow_nan=False)
    assert summary["checkpoint_id"] is summary["canonical_revision"] is None
    assert summary["unknown_path_count"] == 1
    assert summary["fallback_reasons"] == ["OTHER_RESTORE_REASON"]
    assert summary["restore_ms"] is summary["chain_scan_ms"] is summary["tail_ms"] is None
    assert summary["unavailable_fields"] == [
        "chain_scan_ms", "restore_ms", "tail_replay_ms"]


def test_revision_changes_and_final_unknown_open_do_not_reuse_old_identity():
    diagnostics = McpRuntimeDiagnostics(True)
    _complete(diagnostics, [_restore()])
    new_checkpoint = "CHK-" + "1" * 26
    new_revision = "journal:" + "b" * 64
    state = _complete(diagnostics, [_restore(
        "RESTORE_PLUS_TAIL", checkpoint_id=new_checkpoint,
        canonical_revision=new_revision)])
    assert state["checkpoint_id"] == new_checkpoint
    assert state["canonical_revision"] == new_revision
    state = _complete(diagnostics, [
        _restore(), _restore("FAIL_CLOSED", checkpoint_id=None,
                             canonical_revision=None)], "ERROR")
    assert state["checkpoint_id"] is state["canonical_revision"] is None
    assert state["last_completed_request"]["request_status"] == "ERROR"


def test_restart_discards_history_and_foreign_generation_observation():
    previous = McpRuntimeDiagnostics(True)
    _complete(previous, [_restore()])
    restarted = McpRuntimeDiagnostics(False)
    restarted.observe_restore_completion("emh_health", _restore_request_summary(
        previous.gateway_runtime_id, True, [_restore()], "COMPLETE"))
    state = restarted.snapshot()["fastpath"]
    assert state["runtime_generation"] != previous.gateway_runtime_id
    assert state["configured_enabled"] is False
    assert state["completed_request_count"] == 0
    assert state["observation_status"] == "NO_COMPLETED_REQUESTS"


def _call_health(mcp, count=1):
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
                        results = []
                        for _ in range(count):
                            results.append(await session.call_tool(
                                "emh_health", {"project_id": "project:sandbox-alpha"}))
                        return results

    return anyio.run(run)


def _real_world(tmp_path):
    root = tmp_path / "runtime-world"
    freeze_seed(root)
    return {"canonical": root / "canonical", "run_dir": root / "run",
            "readmodel_dir": root / "readmodel"}


def test_real_health_observes_only_previously_completed_requests(tmp_path):
    world = _real_world(tmp_path)
    mcp, _gateway = _server(world, True, 8790)
    first, second = [item.structuredContent for item in _call_health(mcp, 2)]
    first_diag = first["result"]["mcp_runtime"]["fastpath"]
    second_diag = second["result"]["mcp_runtime"]["fastpath"]
    assert first_diag["completed_request_count"] == 0
    assert first_diag["last_completed_request"] is None
    assert second_diag["completed_request_count"] == 1
    assert second_diag["last_completed_request"]["tool_name"] == "emh_health"
    assert second_diag["last_completed_request"]["completed_request_number"] == 1
    assert second_diag["path_counts"]["DIRECT_RESTORE"] > 0
    assert second_diag["canonical_revision"] == first["canonical_revision"]
    final = mcp._emh_runtime_diagnostics.snapshot()["fastpath"]
    assert final["completed_request_count"] == 2
    assert final["path_counts"]["DIRECT_RESTORE"] > second_diag["path_counts"]["DIRECT_RESTORE"]
    assert CREDENTIAL not in json.dumps(final)
    assert str(world["canonical"]) not in json.dumps(final)


@pytest.mark.parametrize("case", ["tail", "fallback", "fail_closed"])
def test_real_runtime_paths_are_observed_after_completion(tmp_path, case):
    world = _real_world(tmp_path)
    mcp, _gateway = _server(world, True, 8790)
    if case == "tail":
        engine = JournalEngine(str(world["canonical"]))
        engine.open()
        try:
            key = next(key for key in sorted(engine.state.entity_ids())
                       if engine.state.get(key)[0] == "MEMORY")
            engine.append_event(new_event_id(), "ENTITY_LIFECYCLE_UPDATED", {
                "entity_type": "MEMORY", "entity_id": key,
                "changes": {"last_verified_at": "2026-09-08T00:00:00Z"}}, "INGESTOR")
            checkpoint = engine.create_checkpoint()
        finally:
            engine.close()
    elif case == "fallback":
        (world["canonical"] / "canonical_projection.sqlite3").unlink()
    else:
        with sqlite3.connect(world["canonical"] / "canonical_projection.sqlite3") as conn:
            conn.execute("UPDATE projection_metadata SET last_applied_sequence=last_applied_sequence+1")
    _call_health(mcp)
    state = mcp._emh_runtime_diagnostics.snapshot()["fastpath"]
    assert state["completed_request_count"] == 1
    if case == "tail":
        assert state["path_counts"]["RESTORE_PLUS_TAIL"] > 0
        assert state["canonical_revision"] == "journal:" + checkpoint["checkpoint_digest"]
        assert state["checkpoint_id"] == checkpoint["checkpoint_id"]
    elif case == "fallback":
        assert state["path_counts"]["FULL_REPLAY"] > 0
        assert state["fallback"]["reasons"]["PROJECTION_MISSING"] > 0
    else:
        assert state["fail_closed_count"] > 0
        assert state["path_counts"]["DIRECT_RESTORE"] == 0


def test_exact_lookup_description_exposes_existing_raw_identity_contract(gateway_world):
    mcp, _gateway = _server(gateway_world, True, 8790)
    tool = next(tool for tool in mcp._tool_manager.list_tools()
                if tool.name == "emh_inspect")
    assert "raw Receipt ID (EFR-...)" in tool.description
    assert "Candidate ID (CAND-...)" in tool.description
    assert "Goal ID (GOAL-...)" in tool.description
    assert "provenance references, not exact_lookup inputs" in tool.description
    health = next(tool for tool in mcp._tool_manager.list_tools()
                  if tool.name == "emh_health")
    assert set(health.parameters["properties"]) == {"project_id"}
