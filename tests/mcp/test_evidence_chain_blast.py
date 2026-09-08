"""Receipt-to-fresh-recovery attacks; every write stays in a synthetic Store."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime.bootstrap import restore_engineering_context
from console_runtime.canonical import CanonicalSession
from console_runtime.mcp_server import build_mcp_server
from ingestion.projection_restore import measure_restore, restore_mode
from tools.sqlite_restore_lab import freeze_seed, gateway_for, receipt_for


PROJECT = "project:sandbox-alpha"
GOAL = "GOAL-RESTORE-LAB"


def _receipt(index, *, goal=GOAL, navigation=True):
    receipt = receipt_for("CHAIN-BLAST-%02d" % index)
    receipt["goal_id"] = goal
    receipt["extensions"] = {"observation": {
        "observed_at": "2026-09-08T01:%02d:00Z" % index,
        "target": "isolated-chain-fixture", "target_revision": None}}
    if navigation:
        receipt["receipt_type"] = "MAINLINE_NAVIGATION"
        receipt["outcome"]["resulting_state"] = {
            "active_goal": goal, "lane_state": "ACTIONABLE",
            "current_phase": "CHAIN_PHASE_%02d" % index,
            "latest_decision": "Use bounded existing architecture %02d" % index,
            "next_action": "CHAIN_NEXT_%02d" % index, "blockers": [],
        }
    else:
        receipt["receipt_type"] = "RUNTIME_OBSERVATION"
    receipt["facts"] = [{"fact": "QuasarFastpathEvidence chain observation %02d" % index}]
    return receipt


def _submit(gateway, index, **kwargs):
    result = gateway.submit_engineering_receipt(_receipt(index, **kwargs), transport="CLI")
    assert result["canonical_effect"] == "CANONICAL_COMMITTED", result
    assert result["candidate_status"] == "APPROVED", result
    assert result["approved_by"] == "EMH_MACHINE_CONTRACT"
    return result


def _recover(root, *, fast):
    with restore_mode(fast), measure_restore() as observations:
        body = restore_engineering_context(gateway_for(root), PROJECT)
    return body, observations


def _assert_surfaces(root, result, index, *, fast):
    gateway = gateway_for(root)
    with restore_mode(fast):
        bootstrap = restore_engineering_context(gateway, PROJECT)
        assert bootstrap["status"] == "ENGINEERING_CONTEXT_READY", bootstrap
        navigation = bootstrap["current_context"]["projection"]
        assert navigation["next_action"]["value"] == "CHAIN_NEXT_%02d" % index
        assert navigation["next_action"]["source"]["receipt_id"] == result["receipt_id"]
        revision = bootstrap["canonical_revision"]
        assert revision == result["canonical_revision"]
        bodies = [gateway.project_context(PROJECT), gateway.health(PROJECT),
                  gateway.inspect(kind="projection", project_id=PROJECT),
                  gateway.recall(query="QuasarFastpathEvidence", project_id=PROJECT,
                                 intent="EVIDENCE", budget=24000),
                  gateway.inspect(kind="exact_lookup", identifier=result["receipt_id"],
                                  project_id=PROJECT),
                  gateway.inspect(kind="exact_lookup", identifier="CHAIN-BLAST-%02d" % index,
                                  project_id=PROJECT),
                  gateway.inspect(kind="goal_evidence", identifier=GOAL, project_id=PROJECT)]
        assert {body["canonical_revision"] for body in bodies} == {revision}
        assert all(body["status"] == "OK" for body in bodies), bodies
        assert bodies[1]["result"]["sqlite"] == "CURRENT_AT_CHECKPOINT"
        assert bodies[1]["result"]["fts"] == "CURRENT_AT_PROJECTION"
        assert bodies[1]["result"]["read_model"]["canonical_revision"] == revision
        for exact in bodies[4:6]:
            assert exact["result"]["match_status"] == "FOUND"
            assert exact["result"]["target"]["receipt_id"] == result["receipt_id"]
            assert exact["result"]["target"]["goal_id"] == GOAL
        with CanonicalSession(str(root / "canonical")) as canon:
            assert canon.canonical_revision() == revision
            assert canon.projection.metadata()["source_canonical_revision"] == revision
            assert canon.fts.metadata()["source_canonical_revision"] == revision
        handoff = result["handoff_snapshot"]
        saved = gateway.inspect(kind="handoff_snapshots", project_id=PROJECT,
                                identifier=handoff["snapshot_id"])["result"]
        assert saved["current_revision_ref"] == revision
        assert saved["receipt_ref"] == "receipt:" + result["receipt_id"]
        assert saved["authority"] == "NAVIGATION_ONLY"
        assert saved["canonical_source"] is False
        assert saved["current_projection_source"] is False
    return bootstrap


@pytest.mark.parametrize("fast", [False, True])
def test_receipt_commit_publication_and_immediate_fresh_recovery(tmp_path, fast):
    root = tmp_path / "chain"
    freeze_seed(root)
    gateway = gateway_for(root)
    with restore_mode(fast):
        first = _submit(gateway, 1)
    _assert_surfaces(root, first, 1, fast=fast)
    with restore_mode(fast):
        _submit(gateway, 2, navigation=False)
        second = _submit(gateway, 3)
    current = _assert_surfaces(root, second, 3, fast=fast)
    assert first["canonical_revision"] != second["canonical_revision"]
    assert current["current_context"]["projection"]["active_goal"]["value"] == GOAL
    recovered, observations = _recover(root, fast=fast)
    assert recovered["current_context"]["projection"] == current["current_context"]["projection"]
    assert observations
    assert {item["path"] for item in observations} == {
        "DIRECT_RESTORE" if fast else "FULL_REPLAY"}
    # Reusing a Task identity never invents an implicit latest winner.
    duplicate_task = _receipt(4)
    duplicate_task["task_id"] = "CHAIN-BLAST-03"
    replay = gateway.submit_engineering_receipt(duplicate_task, transport="CLI")
    assert replay["canonical_effect"] == "CANONICAL_COMMITTED"
    exact = gateway.inspect(kind="exact_lookup", identifier="CHAIN-BLAST-03", project_id=PROJECT)
    assert exact["result"]["match_status"] == "AMBIGUOUS"


@pytest.mark.parametrize("field,malformed", [
    ("lane_state", []), ("lane_state", {}),
    ("active_goal", []), ("active_goal", {}), ("active_goal", " "),
])
def test_parallel_goal_and_malformed_navigation_cannot_break_recovery(tmp_path, field, malformed):
    root = tmp_path / "lanes"
    freeze_seed(root)
    gateway = gateway_for(root)
    first = _submit(gateway, 1)
    receipt = _receipt(2, goal="GOAL-PARALLEL-CHAIN")
    receipt["receipt_type"] = "CONSTRUCTION"
    other = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert other["canonical_effect"] == "CANONICAL_COMMITTED"
    invalid = _receipt(3, goal="GOAL-MALFORMED-CHAIN")
    invalid["outcome"]["resulting_state"][field] = malformed
    accepted = gateway.submit_engineering_receipt(invalid, transport="CLI")
    assert accepted["canonical_effect"] == "CANONICAL_COMMITTED"
    body, _ = _recover(root, fast=True)
    assert body["status"] == "ENGINEERING_CONTEXT_READY", body
    projection = body["current_context"]["projection"]
    assert projection["active_goal"]["value"] == GOAL
    assert projection["next_action"]["source"]["receipt_id"] == first["receipt_id"]
    assert {lane["goal_id"] for lane in projection["parallel_lanes"]} == {"GOAL-PARALLEL-CHAIN"}


def _sqlite_backup(source, destination):
    with sqlite3.connect(source) as src, sqlite3.connect(destination) as dst:
        src.backup(dst)


@pytest.mark.parametrize("writer_fast", [False, True])
def test_stale_checkpoint_tail_and_fresh_process_rebuild(tmp_path, writer_fast):
    root = tmp_path / "stale"
    freeze_seed(root)
    gateway = gateway_for(root)
    with restore_mode(writer_fast):
        _submit(gateway, 1)
    database = root / "canonical" / "canonical_projection.sqlite3"
    backup = tmp_path / "old_projection.sqlite3"
    _sqlite_backup(database, backup)
    with restore_mode(writer_fast):
        result = _submit(gateway, 2)
    _sqlite_backup(backup, database)
    # A correct Canonical tail alone does not make stale published views ready.
    body, observations = _recover(root, fast=True)
    assert body["status"] == "ENGINEERING_CONTEXT_NOT_READY", body
    if writer_fast:
        assert {item["path"] for item in observations} == {"RESTORE_PLUS_TAIL"}
    else:
        assert {item["path"] for item in observations} == {"FULL_REPLAY"}
        assert {item["fallback_reason"] for item in observations} == {
            "JOURNAL_STATE_COMMITMENT_MISSING"}
    assert all(item["canonical_revision"] == result["canonical_revision"]
               for item in observations)
    assert body["current_context"]["projection"]["next_action"]["value"] is None
    # A separate interpreter rebuilds the existing projections from Full Replay.
    worker = r'''
import json, sys
from pathlib import Path
from tools.sqlite_restore_lab import gateway_for, prepare_world
from console_runtime.bootstrap import restore_engineering_context
from runtime.engine import JournalEngine
from runtime.sqlite_projection import SQLiteProjection
from ingestion.projection_restore import restore_mode
root = Path(sys.argv[1])
engine = JournalEngine(str(root / "canonical"))
engine.open(read_only=True)
projection = SQLiteProjection(str(root / "canonical"))
try:
    projection.rebuild(engine.journal.events, engine.checkpoints.latest)
finally:
    projection.close()
    engine.close()
prepare_world(root)
with restore_mode(True):
    body = restore_engineering_context(gateway_for(root), "project:sandbox-alpha")
print(json.dumps({"status": body["status"], "revision": body["canonical_revision"],
                  "next_action": body["current_context"]["projection"]["next_action"]["value"]}))
'''
    completed = subprocess.run([sys.executable, "-c", worker, str(root)],
                               cwd=Path(__file__).resolve().parents[2],
                               capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stderr
    summary = json.loads(completed.stdout.strip().splitlines()[-1])
    assert summary == {"status": "ENGINEERING_CONTEXT_READY",
                       "revision": result["canonical_revision"], "next_action": "CHAIN_NEXT_02"}
    _assert_surfaces(root, result, 2, fast=True)


def test_semantic_discovery_to_exact_identity_and_locator_contract(tmp_path):
    root = tmp_path / "discovery"
    freeze_seed(root)
    gateway = gateway_for(root)
    submitted = _submit(gateway, 1)
    body = gateway.recall(query="QuasarFastpathEvidence", project_id=PROJECT,
                          intent="EVIDENCE", budget=24000)
    hits = [row for rows in body["result"]["included"].values() for row in rows
            if (row.get("fts") or {}).get("query_source") == "user_query"]
    assert hits
    discovered_tasks = [line.split("=", 1)[1] for hit in hits
                        for line in hit.get("claim", "").splitlines()
                        if line.startswith("task_id=")]
    assert "CHAIN-BLAST-01" in discovered_tasks
    exact = gateway.inspect(kind="exact_lookup", identifier=discovered_tasks[0], project_id=PROJECT)
    target = exact["result"]["target"]
    assert target["receipt_id"] == submitted["receipt_id"]
    copied_locator = gateway.inspect(kind="exact_lookup", identifier=target["locator"], project_id=PROJECT)
    assert copied_locator["result"]["match_status"] == "NOT_FOUND"
    assert copied_locator["result"]["identity_type"] == "TASK"
    recovered = gateway.inspect(kind="exact_lookup", identifier=target["receipt_id"], project_id=PROJECT)
    assert recovered["result"]["match_status"] == "FOUND"


def test_mcp_wire_submit_then_bootstrap_then_completed_health(tmp_path):
    root = tmp_path / "wire"
    freeze_seed(root)
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(root / "canonical"), run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"), projection_restore_enabled=True)
    credential = "synthetic-chain-blast-test-credential-01"
    gateway.actors.register("CHAIN_TEST", credential=credential)
    gateway.bind_actor_project("CHAIN_TEST", PROJECT)
    app = mcp.streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790",
                    headers={"Authorization": "Bearer " + credential}) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        submitted = await session.call_tool(
                            "emh_submit_engineering_receipt", {"receipt": _receipt(1)})
                        assert not submitted.isError
                        write = submitted.structuredContent
                        assert write["canonical_effect"] == "CANONICAL_COMMITTED", write
                        restored = await session.call_tool("emh_bootstrap", {"project_id": PROJECT})
                        assert not restored.isError
                        body = restored.structuredContent
                        assert body["status"] == "ENGINEERING_CONTEXT_READY", body
                        assert body["canonical_revision"] == write["canonical_revision"]
                        assert body["current_context"]["projection"]["next_action"]["value"] == "CHAIN_NEXT_01"
                        health = await session.call_tool("emh_health", {"project_id": PROJECT})
                        diagnostic = health.structuredContent["result"]["mcp_runtime"]["fastpath"]
                        assert diagnostic["completed_request_count"] == 2
                        assert diagnostic["last_completed_request"]["tool_name"] == "emh_bootstrap"
                        assert diagnostic["canonical_revision"] == write["canonical_revision"]
                        assert diagnostic["path_counts"]["DIRECT_RESTORE"] > 0
                        assert diagnostic["diagnostic_only"] is True
                        assert diagnostic["canonical_fact"] is False

    anyio.run(run)
