import hashlib
from pathlib import Path

import pytest

from console_runtime.candidate_store import CandidateStore
from console_runtime.heal_candidate import (
    RECONCILIATION_REQUIRED,
    heal_prepared_candidates,
)
from ingestion.receipt import write_receipt
from runtime.checkpoint import CheckpointStore


def _prepared(store, ingestion_id, candidates=None):
    candidate = store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id="project:sandbox-alpha",
        room_id="ROOM-01KZZZZZZZZZZZZZZZZZZZZZZZ",
        claim="prepared crash recovery candidate",
        claim_domain="RUNTIME",
        evidence={"content_hash": "a" * 64},
        created_at="2026-08-01T00:00:00Z")
    return store.update(
        candidate["candidate_id"],
        expected_candidate_digest=candidate["candidate_digest"],
        status="PREPARED",
        envelope={"ingestion_id": ingestion_id},
        prepare_report={
            "ingestion_id": ingestion_id,
            "candidates": list(candidates or []),
        },
        review_packet_digest="b" * 64,
        prepared_at="2026-08-01T00:01:00Z")


def _receipt(root, ingestion_id, status, **extra):
    payload = {
        "ingestion_id": ingestion_id,
        "status": status,
        "journal": {"events_appended": 0, "event_ids": []},
        "audit": {"attempted_at": "2026-08-01T00:02:00Z"},
    }
    payload.update(extra)
    write_receipt(str(root), ingestion_id, payload)


def _canonical_snapshot(data_dir):
    root = Path(data_dir)
    journal = root / "events.jsonl"
    payload = journal.read_bytes()
    return {
        "journal_sha256": hashlib.sha256(payload).hexdigest(),
        "journal_bytes": len(payload),
        "checkpoint_head": (root / "checkpoint_head.json").read_bytes(),
    }


def test_healer_recovers_all_prepared_outcomes_without_canonical_write(
        world, tmp_path):
    store = CandidateStore(tmp_path / "run" / "candidates.jsonl")
    ingestion_root = tmp_path / "ingestion-root"
    checkpoint = CheckpointStore(str(world["data_dir"])).load(read_only=True)
    committed_entities = [
        {"entity_type": "PROVENANCE", "entity_id": world["ids"]["prov_a"]},
        {"entity_type": "MEMORY", "entity_id": world["ids"]["mem_a"]},
    ]
    committed = _prepared(store, "ING-HEAL-COMMITTED", committed_entities)
    ready = _prepared(store, "ING-HEAL-NOT-COMMITTED")
    partial = _prepared(store, "ING-HEAL-PARTIAL")

    _receipt(
        ingestion_root, "ING-HEAL-COMMITTED", "COMMITTED_CHECKPOINTED",
        journal={"events_appended": 2, "event_ids": ["EV-A", "EV-B"]},
        checkpoint={
            "checkpoint_id": checkpoint["checkpoint_id"],
            "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
        },
        candidates=committed_entities,
        approval={"approved_at": "2026-08-01T00:02:00Z"})
    _receipt(ingestion_root, "ING-HEAL-NOT-COMMITTED", "NOT_COMMITTED")
    _receipt(
        ingestion_root, "ING-HEAL-PARTIAL", "PARTIALLY_COMMITTED",
        journal={"events_appended": 1, "event_ids": ["EV-A"]})

    before = _canonical_snapshot(world["data_dir"])
    result = heal_prepared_candidates(
        store=store, canonical_root_dir=world["data_dir"],
        ingestion_root=ingestion_root)
    after = _canonical_snapshot(world["data_dir"])

    assert before == after
    assert result["scanned"] == 3
    assert result["restored_approved"] == 1
    assert result["returned_ready_for_review"] == 1
    assert result["reconciliation_required"] == 1
    assert store.get(committed["candidate_id"])["status"] == "APPROVED"
    assert store.get(ready["candidate_id"])["status"] == "READY_FOR_REVIEW"
    failed = store.get(partial["candidate_id"])
    assert failed["status"] == "FAILED"
    assert failed["errors"][0].startswith(RECONCILIATION_REQUIRED)

    second = heal_prepared_candidates(
        store=store, canonical_root_dir=world["data_dir"],
        ingestion_root=ingestion_root)
    assert second == {
        "scanned": 0,
        "restored_approved": 0,
        "returned_ready_for_review": 0,
        "reconciliation_required": 0,
        "results": [],
    }
    assert _canonical_snapshot(world["data_dir"]) == before


@pytest.mark.parametrize("status", [
    "COMMITTED_UNCHECKPOINTED", "DOWNSTREAM_PROJECTION_FAILED",
])
def test_partial_ingestion_variants_require_reconciliation(
        world, tmp_path, status):
    store = CandidateStore(tmp_path / "run" / "candidates.jsonl")
    ingestion_root = tmp_path / "ingestion-root"
    candidate = _prepared(store, "ING-HEAL-" + status)
    _receipt(ingestion_root, "ING-HEAL-" + status, status)

    result = heal_prepared_candidates(
        store=store, canonical_root_dir=world["data_dir"],
        ingestion_root=ingestion_root)

    assert result["reconciliation_required"] == 1
    stored = store.get(candidate["candidate_id"])
    assert stored["status"] == "FAILED"
    assert RECONCILIATION_REQUIRED in stored["errors"][0]
