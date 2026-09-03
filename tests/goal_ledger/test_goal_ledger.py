import json
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from ingestion.adapters.agent_report import AgentReportAdapter  # noqa: E402
from ingestion.receipt import save_envelope  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from console_runtime.goal_ledger import (  # noqa: E402
    GOAL_LEDGER_VERSION,
    GoalLedgerStore,
    GoalLedgerValidationError,
    calculate_event_digest,
    validate_event,
)
from console_runtime.goal_projection import GoalTreeProjection  # noqa: E402
from console_runtime.receipt_schema import (  # noqa: E402
    ReceiptValidationError,
    normalize_receipt,
)
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402
from console_runtime.receipt_gateway import ReceiptGateway  # noqa: E402
from readmodel_fixture_world import build_world  # noqa: E402


def _receipt(*, goal_id="GOAL-LEDGER-TEST", goal_node=None,
             outcome="PASS", receipt_type="ENGINEERING_EXECUTION"):
    value = {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": "project:engineering-memory",
        "goal_id": goal_id,
        "task_id": "TASK-LEDGER-TEST",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": receipt_type,
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": outcome, "resulting_state": {}},
        "git": {"before": None, "after": None},
        "facts": [],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": [],
        "constraints": [],
        "evidence": [],
    }
    if goal_node is not None:
        value["extensions"] = {"goal_node": goal_node}
    return normalize_receipt(value)[0]


def _goal_node(root_goal_id, parent_goal_id, relation_type):
    return {
        "version": "EMH_GOAL_NODE_V1",
        "root_goal_id": root_goal_id,
        "parent_goal_id": parent_goal_id,
        "relation_type": relation_type,
    }


def _candidate(receipt, *, status="READY_FOR_REVIEW"):
    candidate = {
        "candidate_id": "CAND-LEDGER-TEST",
        "project_id": receipt["project_id"],
        "status": status,
        "created_at": "2026-08-24T01:00:00.000Z",
        "prepared_at": "2026-08-24T01:00:01.000Z",
        "review_packet_digest": "a" * 64,
        "intake_source": {
            "source_store": "INGESTION_ENVELOPE_STORE",
            "fetch": {
                "ingestion_id": "ING-LEDGER-TEST",
                "report_id": receipt["receipt_id"],
            },
        },
    }
    if status == "APPROVED":
        candidate["approved_at"] = "2026-08-24T01:00:02.000Z"
        candidate["canonical_refs"] = {
            "canonical_revision": "journal:" + "b" * 64}
    if status == "REJECTED":
        candidate["rejected_at"] = "2026-08-24T01:00:02.000Z"
    return candidate


def _save_receipt_envelope(canonical_root, receipt, candidate):
    raw = canonical_json(receipt).encode("utf-8")
    result = AgentReportAdapter().read_source(
        raw, agent_name="CODEX",
        report_id=receipt["receipt_id"],
        source_revision=receipt["receipt_id"],
        requested_room_id="ROOM-LEDGER-TEST",
        source_filename=receipt["receipt_id"] + ".json")
    envelope = result.to_envelope()
    envelope["source_revision"] = result.source_revision
    candidate["intake_source"]["fetch"]["ingestion_id"] = envelope["ingestion_id"]
    save_envelope(str(canonical_root / "ingestion"), envelope)


def test_event_creation_digest_and_all_phase_b_event_types(tmp_path):
    receipt = _receipt()
    store = GoalLedgerStore(tmp_path / "run", tmp_path / "canonical")

    ready = _candidate(receipt)
    accepted_event = store.emit(
        "RECEIPT_ACCEPTED", candidate=ready, receipt=receipt)
    ready_event = store.emit(
        "CANDIDATE_READY", candidate=ready, receipt=receipt)
    approved_event = store.emit(
        "CANDIDATE_APPROVED", candidate=_candidate(receipt, status="APPROVED"),
        receipt=receipt)
    rejected_event = store.emit(
        "CANDIDATE_REJECTED", candidate=_candidate(receipt, status="REJECTED"),
        receipt=receipt)

    assert accepted_event["goal_ledger_version"] == GOAL_LEDGER_VERSION
    assert accepted_event["digest"] == calculate_event_digest(accepted_event)
    assert set(accepted_event) == {
        "goal_ledger_version", "event_id", "goal_id", "project_id",
        "event_type", "timestamp", "digest", "receipt_ref"}
    assert {row["event_type"] for row in store.iter_events()} == {
        "RECEIPT_ACCEPTED", "CANDIDATE_READY", "CANDIDATE_APPROVED",
        "CANDIDATE_REJECTED"}
    assert ready_event["receipt_ref"].startswith("receipt:EFR-")
    assert approved_event["canonical_revision"].startswith("journal:")
    assert "canonical_revision" not in rejected_event


def test_closed_fields_reject_status_and_phase_b_does_not_emit_handoff(tmp_path):
    with pytest.raises(GoalLedgerValidationError):
        validate_event({"status": "ACTIVE"})

    receipt = _receipt()
    store = GoalLedgerStore(tmp_path / "run", tmp_path / "canonical")
    with pytest.raises(GoalLedgerValidationError):
        store.emit(
            "HANDOFF_CONTINUATION",
            candidate=_candidate(receipt), receipt=receipt)


def test_same_receipt_event_is_idempotent(tmp_path):
    receipt = _receipt()
    candidate = _candidate(receipt)
    store = GoalLedgerStore(tmp_path / "run", tmp_path / "canonical")

    first = store.emit(
        "RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt)
    second = store.emit(
        "RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt)

    assert first == second
    lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_unresolvable_or_mismatched_goal_chain_writes_nothing(tmp_path):
    receipt = _receipt()
    candidate = _candidate(receipt)
    candidate["intake_source"]["fetch"]["report_id"] = "EFR-" + "0" * 32
    store = GoalLedgerStore(tmp_path / "run", tmp_path / "canonical")

    assert store.emit(
        "RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt) is None
    assert not store.path.exists()


def test_atomic_rebuild_is_semantically_identical(tmp_path):
    receipt = _receipt()
    candidate = _candidate(receipt)
    canonical_root = tmp_path / "canonical"
    run_root = tmp_path / "run"
    run_root.mkdir()
    _save_receipt_envelope(canonical_root, receipt, candidate)
    candidates_path = run_root / "candidates.jsonl"
    candidates_path.write_text(
        canonical_json(candidate) + "\n", encoding="utf-8", newline="")
    store = GoalLedgerStore(run_root, canonical_root)
    store.emit("RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt)
    store.emit("CANDIDATE_READY", candidate=candidate, receipt=receipt)
    before = list(store.iter_events())

    store.path.unlink()
    rebuilt = store.rebuild()

    assert rebuilt == before
    assert list(store.iter_events()) == before
    assert not list(run_root.glob(".goal-ledger.jsonl.*.tmp"))


def test_rebuild_preserves_historical_receipt_for_failed_candidate(tmp_path):
    receipt = _receipt()
    candidate = _candidate(receipt, status="FAILED")
    candidate["commit_report"] = {
        "status": "DOWNSTREAM_PROJECTION_FAILED",
        "journal_effects": {
            "events_appended": 2,
            "sequence_delta": 2,
            "checkpoint_created": True,
        },
    }
    canonical_root = tmp_path / "canonical"
    run_root = tmp_path / "run"
    run_root.mkdir()
    _save_receipt_envelope(canonical_root, receipt, candidate)
    (run_root / "candidates.jsonl").write_text(
        canonical_json(candidate) + "\n", encoding="utf-8", newline="")
    store = GoalLedgerStore(run_root, canonical_root)
    historical = store.emit(
        "RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt)

    first = store.rebuild()
    second = store.rebuild()

    assert first == second == [historical]
    assert [row["event_type"] for row in first] == ["RECEIPT_ACCEPTED"]
    assert all("candidate_ref" not in row for row in first)
    assert candidate["prepared_at"]
    assert candidate["review_packet_digest"]
    assert candidate["status"] == "FAILED"


def test_ledger_write_has_no_candidate_canonical_or_approval_effect(tmp_path):
    receipt = _receipt()
    candidate = _candidate(receipt)
    run_root = tmp_path / "run"
    canonical_root = tmp_path / "canonical"
    run_root.mkdir()
    canonical_root.mkdir()
    candidate_path = run_root / "candidates.jsonl"
    canonical_path = canonical_root / "journal.jsonl"
    candidate_path.write_text(
        canonical_json(candidate) + "\n", encoding="utf-8", newline="")
    canonical_path.write_bytes(b"canonical-sentinel\n")
    candidate_before = candidate_path.read_bytes()
    canonical_before = canonical_path.read_bytes()

    store = GoalLedgerStore(run_root, canonical_root)
    store.emit("CANDIDATE_READY", candidate=candidate, receipt=receipt)

    assert candidate_path.read_bytes() == candidate_before
    assert canonical_path.read_bytes() == canonical_before
    stored_candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    assert stored_candidate["status"] == "READY_FOR_REVIEW"
    assert "approved_at" not in stored_candidate


def test_manual_receipt_projection_points_emit_without_canonical_write(
        tmp_path):
    canonical_root = tmp_path / "canonical"
    world = build_world(canonical_root)
    world["eng"].close()
    world["proj"].close()
    fts = Fts5DiscoveryIndex(str(canonical_root))
    fts.rebuild()
    fts.close()
    run_root = tmp_path / "run"
    readmodel_root = tmp_path / "readmodel"
    run_root.mkdir()
    readmodel_root.mkdir()
    gateway = OrchestratorGateway(
        canonical_root_dir=str(canonical_root), run_dir_path=str(run_root),
        readmodel_dir_path=str(readmodel_root),
        delegation_mode="MANUAL")
    revision = gateway.project_context("project:sandbox-alpha")[
        "canonical_revision"]
    receipt = dict(_receipt())
    receipt.pop("receipt_id")
    receipt["project_id"] = "project:sandbox-alpha"
    receipt["baseline"] = {
        "revision": revision, "starting_state": {"status": "OPEN"}}
    receipt = normalize_receipt(receipt)[0]
    journal_path = canonical_root / "events.jsonl"
    canonical_before = journal_path.read_bytes()

    first = gateway.submit_engineering_receipt(receipt)
    replay = gateway.submit_engineering_receipt(receipt)
    rejected = gateway.memory_work(
        action="reject", request={
            "project_id": "project:sandbox-alpha",
            "candidate_id": first["candidate_id"],
            "reason": "test reviewer rejection",
        })

    assert first["candidate_status"] == "READY_FOR_REVIEW"
    assert replay["idempotent_replay"] is True
    assert rejected["status"] == "REJECTED"
    assert [row["event_type"] for row in gateway.goal_ledger.iter_events()] == [
        "RECEIPT_ACCEPTED", "CANDIDATE_READY", "CANDIDATE_REJECTED"]
    assert journal_path.read_bytes() == canonical_before


def test_ledger_failure_returns_warning_and_requests_atomic_rebuild(tmp_path):
    calls = []

    class FailingLedger:
        def emit(self, *args, **kwargs):
            raise OSError("ledger unavailable")

        def rebuild(self, **kwargs):
            calls.append(kwargs)
            return []

    gateway = ReceiptGateway.__new__(ReceiptGateway)
    gateway.goal_ledger = FailingLedger()
    gateway.data_dir = str(tmp_path / "canonical")

    warnings = gateway._emit_goal_ledger({}, {}, ("RECEIPT_ACCEPTED",))

    assert len(warnings) == 1
    assert "atomic rebuild completed (OSError)" in warnings[0]
    assert calls == [{"canonical_root_dir": gateway.data_dir}]


def test_goal_node_receipt_validation_and_historical_compatibility():
    historical = _receipt()
    assert "goal_node" not in historical["extensions"]

    root = _receipt(
        goal_id="GOAL-TREE-ROOT",
        goal_node=_goal_node("GOAL-TREE-ROOT", None, "ROOT"))
    assert root["extensions"]["goal_node"] == _goal_node(
        "GOAL-TREE-ROOT", None, "ROOT")


@pytest.mark.parametrize("goal_id,goal_node", [
    ("GOAL-TREE-ROOT", _goal_node("GOAL-OTHER", None, "ROOT")),
    ("GOAL-TREE-ROOT", _goal_node(
        "GOAL-TREE-ROOT", "GOAL-PARENT", "ROOT")),
    ("GOAL-TREE-CHILD", _goal_node(
        "GOAL-TREE-ROOT", "GOAL-TREE-CHILD", "FIX")),
    ("not-a-goal", _goal_node("GOAL-TREE-ROOT", "GOAL-PARENT", "FIX")),
    ("GOAL-TREE-CHILD", _goal_node(
        "GOAL-TREE-ROOT", "GOAL-PARENT", "TRIGGERED_BY")),
])
def test_invalid_goal_node_receipt_is_rejected(goal_id, goal_node):
    with pytest.raises(ReceiptValidationError) as exc:
        _receipt(goal_id=goal_id, goal_node=goal_node)
    assert exc.value.code == "INVALID_GOAL_NODE"


def test_goal_node_extra_field_is_rejected():
    goal_node = _goal_node("GOAL-TREE-ROOT", None, "ROOT")
    goal_node["unexpected"] = True
    with pytest.raises(ReceiptValidationError) as exc:
        _receipt(goal_id="GOAL-TREE-ROOT", goal_node=goal_node)
    assert exc.value.code == "INVALID_GOAL_NODE"


def test_structured_goal_tree_survives_atomic_ledger_rebuild(tmp_path):
    receipt = _receipt(
        goal_id="GOAL-TREE-ROOT",
        goal_node=_goal_node("GOAL-TREE-ROOT", None, "ROOT"))
    candidate = _candidate(receipt)
    candidate["candidate_id"] = "CAND-TREE-ROOT"
    canonical_root = tmp_path / "canonical"
    run_root = tmp_path / "run"
    run_root.mkdir()
    _save_receipt_envelope(canonical_root, receipt, candidate)
    candidates_path = run_root / "candidates.jsonl"
    candidates_path.write_text(
        canonical_json(candidate) + "\n", encoding="utf-8", newline="")
    store = GoalLedgerStore(run_root, canonical_root)
    store.emit("RECEIPT_ACCEPTED", candidate=candidate, receipt=receipt)
    store.emit("CANDIDATE_READY", candidate=candidate, receipt=receipt)
    before = GoalTreeProjection(store).goal_history(
        receipt["project_id"], receipt["goal_id"])

    store.path.unlink()
    store.rebuild()
    after = GoalTreeProjection(store).goal_history(
        receipt["project_id"], receipt["goal_id"])

    assert after == before
    assert after["status"] == "OK"


def test_direct_candidate_without_receipt_has_no_structural_projection(tmp_path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    direct = {
        "candidate_id": "CAND-DIRECT-REPORT",
        "project_id": "project:engineering-memory",
        "status": "READY_FOR_REVIEW",
        "created_at": "2026-08-26T00:00:00.000Z",
        "claim": "GOAL-NAME-MUST-NOT-BECOME-STRUCTURE",
    }
    (run_root / "candidates.jsonl").write_text(
        canonical_json(direct) + "\n", encoding="utf-8", newline="")
    projection = GoalTreeProjection(GoalLedgerStore(
        run_root, tmp_path / "canonical"))

    result = projection.goal_evidence(
        "project:engineering-memory", "GOAL-NAME-MUST-NOT-BECOME-STRUCTURE")

    assert result["status"] == "NOT_FOUND"
