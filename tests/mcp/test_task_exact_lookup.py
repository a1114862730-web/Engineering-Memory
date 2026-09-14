"""Persisted Receipt identity must not depend on optional Goal membership."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import journal_snapshot
from console_runtime.gateway_contracts import sanitize_remote
from console_runtime.canonical import CanonicalSession
from console_runtime.receipt_schema import (
    RECEIPT_VERSION, ReceiptValidationError, normalize_receipt)
from runtime.readmodel_builder import ReadModelBuilder


PROJECT = "project:sandbox-alpha"
TASK = "TASK-EXACT-PERSISTED"


def _receipt(gateway, *, goal_id=None, task_id=TASK, fact="persisted task fact"):
    return {
        "receipt_version": RECEIPT_VERSION,
        "project_id": PROJECT,
        "goal_id": goal_id,
        "task_id": task_id,
        "actor": "WEB_CHATGPT",
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {
            "revision": gateway.project_context(PROJECT)["canonical_revision"],
            "starting_state": {},
        },
        "outcome": {"result": "PASS", "resulting_state": {"status": "RECORDED"}},
        "facts": [{"fact": fact}],
        "decisions": [], "friction": [], "verification": [],
        "unresolved": [], "next_actions": [], "constraints": [], "evidence": [],
        "git": {"before": None, "after": None},
    }


def _submit(gateway, **changes):
    receipt = _receipt(gateway, **changes)
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    assert result["candidate_status"] == "APPROVED", result
    return receipt, result


def _lookup(gateway, identifier, *, project_id=PROJECT):
    body = gateway.inspect(
        kind="exact_lookup", project_id=project_id, identifier=identifier)
    assert body["status"] == "OK", body
    return body["result"]


def _protected_bytes(world):
    canonical = world["canonical"]
    ingestion = canonical / "ingestion"
    return {
        "journal": journal_snapshot(canonical),
        "ingestion": {
            str(path.relative_to(ingestion)): path.read_bytes()
            for path in ingestion.rglob("*") if path.is_file()
        },
        "candidates": Path(world["gateway"].goal_ledger.candidates_path).read_bytes(),
    }


@pytest.mark.parametrize("goal_id", ["GOAL-EXACT-PERSISTED", None])
def test_persisted_task_receipt_and_candidate_have_same_identity(
        gateway_world, goal_id):
    gateway = gateway_world["gateway"]
    receipt, submitted = _submit(gateway, goal_id=goal_id)
    before = _protected_bytes(gateway_world)
    task = _lookup(gateway, TASK)
    direct = _lookup(gateway, submitted["receipt_id"])
    candidate = _lookup(gateway, submitted["candidate_id"])

    assert task["match_status"] == "FOUND", {
        "task_lookup": task["match_status"],
        "receipt_lookup": direct["match_status"],
        "persisted_receipt_id": submitted["receipt_id"],
        "goal_id": goal_id,
    }
    for found in (task, direct, candidate):
        assert found["match_status"] == "FOUND"
        target = found["target"]
        assert target["receipt_id"] == submitted["receipt_id"]
        assert target["candidate_id"] == submitted["candidate_id"]
        assert target["task_id"] == sanitize_remote({"task_id": TASK})["task_id"]
        assert target["goal_id"] == goal_id
        assert target["candidate_status"] == "APPROVED"
        assert target["executor"] == {
            "actor": receipt["actor"], "actor_role": receipt["actor_role"]}
        assert target["receipt_type"] == receipt["receipt_type"]
        assert target["outcome"] == receipt["outcome"]
        assert target["canonical_refs"]["canonical_revision"] == submitted[
            "canonical_revision"]
    bound = gateway.inspect(
        kind="receipt_candidate", project_id=PROJECT,
        identifier=submitted["receipt_id"])["result"]
    assert bound["receipt_id"] == submitted["receipt_id"]
    assert bound["candidate_id"] == submitted["candidate_id"]
    assert _protected_bytes(gateway_world) == before
    if goal_id is None:
        assert list(gateway.goal_ledger.iter_events()) == []
        assert gateway.goal_ledger.projection_inputs(PROJECT) == []


def test_null_goal_task_survives_rebuild_and_fresh_process(gateway_world):
    gateway = gateway_world["gateway"]
    _, submitted = _submit(gateway)
    before = _protected_bytes(gateway_world)
    expected = _lookup(gateway, TASK)
    assert expected["match_status"] == "FOUND"

    assert gateway.goal_ledger.rebuild() == []
    with CanonicalSession(str(gateway_world["canonical"])) as canonical:
        ReadModelBuilder(
            canonical.projection,
            output_dir=str(gateway_world["readmodel_dir"])).build(commit=True)
    assert _lookup(gateway, TASK) == expected
    assert _protected_bytes(gateway_world) == before

    workspace = Path(__file__).resolve().parents[2]
    script = """
import json, sys
from pathlib import Path
workspace = Path(sys.argv[1])
sys.path[:0] = [str(workspace), str(workspace / 'console')]
from console_runtime.orchestrator import OrchestratorGateway
gateway = OrchestratorGateway(
    canonical_root_dir=sys.argv[2], run_dir_path=sys.argv[3],
    readmodel_dir_path=sys.argv[4])
print(json.dumps([gateway.inspect(kind='exact_lookup',
    project_id=sys.argv[5], identifier=value)
    for value in sys.argv[6:]]))
"""
    fresh = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(workspace),
         str(gateway_world["canonical"]), str(gateway_world["run_dir"]),
         str(gateway_world["readmodel_dir"]), PROJECT, TASK,
         submitted["receipt_id"], submitted["candidate_id"]],
        capture_output=True, text=True, timeout=60, check=True)
    results = json.loads(fresh.stdout)
    assert len(results) == 3
    assert results[0]["result"] == expected
    for body in results:
        assert body["status"] == "OK"
        assert body["result"]["match_status"] == "FOUND"
        target = body["result"]["target"]
        assert target["receipt_id"] == submitted["receipt_id"]
        assert target["candidate_id"] == submitted["candidate_id"]
        assert target["candidate_status"] == "APPROVED"
    assert _protected_bytes(gateway_world) == before
    assert list(gateway.goal_ledger.iter_events()) == []


def test_goal_only_receipt_has_no_fabricated_task_and_double_null_is_rejected(
        gateway_world):
    gateway = gateway_world["gateway"]
    _, submitted = _submit(gateway, goal_id="GOAL-ONLY", task_id=None)
    before = _protected_bytes(gateway_world)
    target = _lookup(gateway, submitted["receipt_id"])["target"]
    assert target["receipt_id"] == submitted["receipt_id"]
    assert target["task_id"] is None
    assert _lookup(gateway, TASK)["match_status"] == "NOT_FOUND"
    invalid = _receipt(gateway, goal_id=None, task_id=None)
    with pytest.raises(ReceiptValidationError) as error:
        normalize_receipt(invalid)
    assert error.value.code == "TASK_IDENTITY_REQUIRED"
    rejected = gateway.submit_engineering_receipt(invalid, transport="CLI")
    assert "TASK_IDENTITY_REQUIRED" in json.dumps(rejected)
    assert _protected_bytes(gateway_world) == before


def test_receipt_identity_does_not_consult_goal_projection(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    _, submitted = _submit(gateway)
    before = _protected_bytes(gateway_world)

    def forbidden_projection(*args, **kwargs):
        raise AssertionError("Receipt identity must not consult Goal events")

    monkeypatch.setattr(gateway.goal_ledger, "projection_inputs", forbidden_projection)
    for identifier in (TASK, submitted["receipt_id"], submitted["candidate_id"]):
        assert _lookup(gateway, identifier)["match_status"] == "FOUND"
    assert _lookup(gateway, TASK[:-1])["match_status"] == "NOT_FOUND"
    assert _protected_bytes(gateway_world) == before


def test_same_task_in_goal_and_null_goal_receipts_is_ambiguous(gateway_world):
    gateway = gateway_world["gateway"]
    _, first = _submit(gateway, goal_id="GOAL-EXACT-PERSISTED")
    _, second = _submit(gateway, fact="another persisted task fact")
    before = _protected_bytes(gateway_world)
    task = _lookup(gateway, TASK)
    assert task["match_status"] == "AMBIGUOUS"
    assert set(task["related_locators"]) == {
        "receipt:" + first["receipt_id"], "receipt:" + second["receipt_id"]}
    for submitted in (first, second):
        direct = _lookup(gateway, submitted["receipt_id"])
        assert direct["match_status"] == "FOUND"
        assert direct["target"]["candidate_id"] == submitted["candidate_id"]
    assert _protected_bytes(gateway_world) == before


def test_null_goal_identity_is_scoped_to_its_project(gateway_world):
    gateway = gateway_world["gateway"]
    _, submitted = _submit(gateway)
    before = _protected_bytes(gateway_world)
    for identifier in (TASK, submitted["receipt_id"], submitted["candidate_id"]):
        # The public gateway rejects the fixture's closed project before lookup.
        # Exercise the identity reader directly to test its own project filter.
        other = gateway._exact_lookup("project:sandbox-beta", identifier)
        assert other["match_status"] == "NOT_FOUND"
    assert _protected_bytes(gateway_world) == before


@pytest.mark.parametrize("mismatch", ["receipt_id", "project_id", "ingestion_id"])
def test_unverified_candidate_binding_cannot_fabricate_task(
        gateway_world, monkeypatch, mismatch):
    gateway = gateway_world["gateway"]
    _, submitted = _submit(gateway)
    before = _protected_bytes(gateway_world)
    candidate = gateway.write_loop.store.get(submitted["candidate_id"])
    candidate = json.loads(json.dumps(candidate))
    if mismatch == "receipt_id":
        candidate["intake_source"]["fetch"]["report_id"] = "EFR-" + "0" * 32
    elif mismatch == "project_id":
        candidate["project_id"] = "project:sandbox-beta"
    else:
        candidate["intake_source"]["fetch"].pop("ingestion_id")
    monkeypatch.setattr(gateway.goal_ledger, "_load_candidates",
                        lambda path: {candidate["candidate_id"]: candidate})
    assert gateway.goal_ledger.receipt_inputs() == []
    assert _lookup(gateway, TASK)["match_status"] == "NOT_FOUND"
    assert _protected_bytes(gateway_world) == before
