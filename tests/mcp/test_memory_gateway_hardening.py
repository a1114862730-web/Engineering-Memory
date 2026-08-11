import json

import pytest

from conftest import journal_snapshot
from console_runtime.canonical import CanonicalSession
from console_runtime.policy import PolicyEngine
from ingestion.pipeline import IngestionPipeline
from readmodel_fixture_world import make_room
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid


def _add_second_active_project(gateway_world):
    room_id = "ROOM-" + ulid()
    room = make_room(
        room_id, "PROJECT", "Sandbox Gamma", "ACTIVE",
        project_id="project:sandbox-gamma", default_detail_search=True)
    engine = JournalEngine(str(gateway_world["canonical"]))
    engine.open()
    try:
        event = engine.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED",
            payload={"entity_type": "ROOM", "entity_id": room_id,
                     "entity": room},
            producer="AGENT", actor="pytest",
            occurred_at=room["created_at"])
        checkpoint = engine.create_checkpoint()
    finally:
        engine.close()
    pipeline = IngestionPipeline(
        str(gateway_world["canonical"]),
        root=str(gateway_world["canonical"] / "ingestion"),
        readmodel_dir=str(gateway_world["readmodel_dir"]))
    pipeline._run_downstream([event], checkpoint)
    return room_id


def _seed_candidate(store, *, project_id, room_id, claim="trusted candidate",
                    verification_status="VERIFIED"):
    return store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id=project_id, room_id=room_id,
        claim=claim, claim_domain="RUNTIME",
        evidence={
            "source_type": "AGENT_REPORT",
            "source_ref": "agent-report://local/seed",
            "source_revision": "seed-v1",
            "content_hash": "a" * 64,
            "observation_time": "2026-08-11T00:00:00Z",
        },
        normalize_params={
            "claim_text": claim,
            "memory_type": "FACT",
            "confidence": "HIGH",
            "claim_domain": "RUNTIME",
            "verification_status": verification_status,
        })


@pytest.mark.parametrize("action,fields", [
    ("inspect", {}),
    ("revise", {"claim": "cross-project mutation"}),
    ("attach_evidence", {"evidence_text": "cross-project evidence"}),
    ("reject", {"reason": "cross-project reject"}),
    ("prepare", {}),
    ("approve", {"confirm": True}),
])
def test_candidate_id_is_bound_before_every_action_in_multi_active_world(
        gateway_world, monkeypatch, action, fields):
    gateway = gateway_world["gateway"]
    gamma_room = _add_second_active_project(gateway_world)
    candidate = _seed_candidate(
        gateway.write_loop.store,
        project_id="project:sandbox-gamma", room_id=gamma_room)
    before_candidate = gateway.write_loop.store.get(candidate["candidate_id"])
    before_canonical = journal_snapshot(gateway_world["canonical"])
    called = {"apply": False}

    def forbidden(*_args, **_kwargs):
        called["apply"] = True
        raise AssertionError("cross-project action reached mutable primitive")

    monkeypatch.setattr(gateway, "_apply_candidate_action", forbidden)
    body = gateway.memory_work(
        action=action,
        request={
            "candidate_id": candidate["candidate_id"],
            "project_id": "project:sandbox-alpha",
            **fields,
        })
    assert body["status"] == "INVALID_REQUEST"
    assert body["result"]["error_code"] == "CANDIDATE_NOT_FOUND"
    assert called["apply"] is False
    assert gateway.write_loop.store.get(candidate["candidate_id"]) \
        == before_candidate
    assert journal_snapshot(gateway_world["canonical"]) == before_canonical


def test_sensitive_metadata_is_rejected_before_any_durable_work(gateway_world):
    gateway = gateway_world["gateway"]
    ids = gateway_world["world"]["ids"]
    candidate = _seed_candidate(
        gateway.write_loop.store,
        project_id="project:sandbox-alpha", room_id=ids["active_room"])
    secret = "sk-abcdefghijklmnop123456"
    local_path = r"C:\Users\Administrator\private\approval.txt"
    candidate_count = len(gateway.write_loop.store.all())
    operation_count = len(gateway.relations.all())
    canonical_before = journal_snapshot(gateway_world["canonical"])

    calls = [
        ("create", {
            "project_id": "project:sandbox-alpha",
            "candidate_type": "EXPLICIT_REMEMBER",
            "claim": "metadata rejection candidate",
            "claim_domain": "RUNTIME",
            "evidence_text": "safe evidence",
            "source_revision": secret,
        }),
        ("create", {
            "project_id": "project:sandbox-alpha",
            "candidate_type": "EXPLICIT_REMEMBER",
            "claim": "filename rejection candidate",
            "claim_domain": "RUNTIME",
            "evidence_text": "safe evidence",
            "source_filename": local_path,
        }),
        ("reject", {
            "project_id": "project:sandbox-alpha",
            "candidate_id": candidate["candidate_id"],
            "reason": secret,
        }),
        ("approve", {
            "project_id": "project:sandbox-alpha",
            "candidate_id": candidate["candidate_id"],
            "approval_note": local_path,
        }),
    ]
    for action, request in calls:
        body = gateway.memory_work(action=action, request=request)
        assert body["status"] == "INVALID_REQUEST"
        assert body["result"]["error_code"] == "SENSITIVE_METADATA"

    relation = gateway.relation_work(
        action="prepare", request={
            "project_id": "project:sandbox-alpha",
            "from_entity_id": ids["mem_c"],
            "to_entity_id": ids["mem_x"],
            "relation_type": "RELATES_TO",
            "provenance_refs": [ids["prov_a"]],
            "valid_from": secret,
        })
    assert relation["status"] == "INVALID_REQUEST"
    assert relation["result"]["error_code"] == "SENSITIVE_METADATA"
    assert len(gateway.write_loop.store.all()) == candidate_count
    assert len(gateway.relations.all()) == operation_count
    assert journal_snapshot(gateway_world["canonical"]) == canonical_before

    durable = b"".join(
        path.read_bytes() for root in (
            gateway_world["run_dir"], gateway_world["canonical"])
        for path in root.rglob("*") if path.is_file())
    assert secret.encode() not in durable
    assert local_path.encode() not in durable


def test_delegated_existing_verified_candidate_is_reachable_and_audit_recovers(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    gateway.policy = PolicyEngine("DELEGATED")
    created = gateway.write_loop.intake_agent_report(
        b"Trusted local runtime receipt confirms the bounded delegated path.",
        agent_name="LOCAL_TEST_HARNESS", report_id="delegated-verified",
        candidate_type="RUNTIME_OBSERVATION",
        claim="trusted local verified routine observation",
        claim_domain="RUNTIME", project_id="project:sandbox-alpha",
        source_revision="local-receipt-v1", sensitivity_hint="INTERNAL",
        confidence="HIGH", verification_status="VERIFIED")
    prepared = gateway.write_loop.prepare(created["candidate_id"])
    assert prepared["status"] == "READY_FOR_REVIEW"

    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        before = {
            "revision": canon.canonical_revision(),
            "sequence": canon.sequence(),
            "state_digest": canon.state_digest(),
        }

    def fail_primary_outcome(**_kwargs):
        raise OSError("injected primary audit outcome failure")

    monkeypatch.setattr(gateway.audit, "outcome", fail_primary_outcome)
    body = gateway.memory_work(
        action="approve",
        request={"candidate_id": created["candidate_id"]})
    assert body["status"] == "APPROVED"
    assert body["policy"]["decision"] == "ALLOW"
    assert body["policy"]["confirmation_used"] is False
    assert body["audit_receipt"]["phase"] == "OUTCOME_CONTINUATION"
    assert body["audit_receipt"]["audit_pending"] is False
    assert any("continuation recorded" in item for item in body["warnings"])

    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        after = {
            "revision": canon.canonical_revision(),
            "sequence": canon.sequence(),
            "state_digest": canon.state_digest(),
        }
    assert after["sequence"] == before["sequence"] + 2
    rows = [json.loads(line) for line in (
        gateway_world["run_dir"] / "gateway-audit" / "receipts.jsonl"
    ).read_text(encoding="utf-8").splitlines()]
    attempt_id = body["audit_receipt"]["attempt_audit_id"]
    intent = next(row for row in rows if row["audit_id"] == attempt_id)
    continuation = next(
        row for row in rows
        if (row.get("metadata") or {}).get("attempt_audit_id") == attempt_id)
    assert intent["metadata"]["audit_phase"] == "INTENT"
    assert intent["canonical_before"] == before
    assert continuation["metadata"]["audit_phase"] \
        == "OUTCOME_CONTINUATION"
    assert continuation["canonical_before"] == before
    assert continuation["canonical_after"] == after
    assert continuation["result"]["status"] == "APPROVED"


def test_audit_double_failure_returns_durable_intent_and_pending_true(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    gateway.policy = PolicyEngine("DELEGATED")
    created = gateway.write_loop.intake_agent_report(
        b"A second trusted local receipt exercises pending audit recovery.",
        agent_name="LOCAL_TEST_HARNESS", report_id="audit-pending-verified",
        candidate_type="RUNTIME_OBSERVATION",
        claim="trusted routine write with pending audit outcome",
        claim_domain="RUNTIME", project_id="project:sandbox-alpha",
        source_revision="local-receipt-v2", sensitivity_hint="INTERNAL",
        verification_status="VERIFIED")
    assert gateway.write_loop.prepare(created["candidate_id"])["status"] \
        == "READY_FOR_REVIEW"
    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        sequence_before = canon.sequence()

    def fail_append(**_kwargs):
        raise OSError("injected audit persistence outage")

    monkeypatch.setattr(gateway.audit, "outcome", fail_append)
    monkeypatch.setattr(gateway.audit, "continuation", fail_append)
    body = gateway.memory_work(
        action="approve", request={"candidate_id": created["candidate_id"]})
    assert body["status"] == "APPROVED"
    receipt = body["audit_receipt"]
    assert receipt["phase"] == "INTENT"
    assert receipt["audit_pending"] is True
    assert receipt["outcome_status"] == "APPROVED"
    assert receipt["canonical_before"]["sequence"] == sequence_before
    assert receipt["canonical_after"]["sequence"] == sequence_before + 2
    assert any("Audit outcome append is pending" in warning
               for warning in body["warnings"])
    durable_rows = [json.loads(line) for line in (
        gateway_world["run_dir"] / "gateway-audit" / "receipts.jsonl"
    ).read_text(encoding="utf-8").splitlines()]
    durable_intent = next(
        row for row in durable_rows if row["audit_id"] == receipt["audit_id"])
    assert durable_intent["metadata"]["audit_phase"] == "INTENT"
    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        assert canon.sequence() == sequence_before + 2
