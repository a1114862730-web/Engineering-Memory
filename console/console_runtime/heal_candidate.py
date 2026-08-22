"""Recover crash-stranded PREPARED candidates from durable runtime facts.

The healer is intentionally limited to the non-canonical CandidateStore.  It
reads ingestion receipts and checkpoint records, then repairs only operational
candidate state.  It never calls WriteLoop, IngestionPipeline, JournalEngine,
or any canonical commit/retry API.
"""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from ingestion.receipt import load_receipt
from ingestion.registry import (
    STATUS_COMMITTED_CHECKPOINTED,
    STATUS_COMMITTED_UNCHECKPOINTED,
    STATUS_DOWNSTREAM_PROJECTION_FAILED,
    STATUS_NOT_COMMITTED,
    STATUS_PARTIALLY_COMMITTED,
)
from runtime.checkpoint import CheckpointStore


RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
_PARTIAL_STATUSES = frozenset({
    STATUS_PARTIALLY_COMMITTED,
    STATUS_COMMITTED_UNCHECKPOINTED,
    STATUS_DOWNSTREAM_PROJECTION_FAILED,
})


def _now_iso():
    return datetime.now(timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _ingestion_id(candidate):
    """Resolve one unambiguous ingestion identity from prepared evidence."""
    values = []
    envelope = candidate.get("envelope") or {}
    prepare_report = candidate.get("prepare_report") or {}
    intake_fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
    for value in (
            envelope.get("ingestion_id"),
            prepare_report.get("ingestion_id"),
            intake_fetch.get("ingestion_id")):
        if value:
            values.append(value)
    unique = set(values)
    if len(unique) != 1:
        return None
    return values[0]


def _checkpoint_index(canonical_root_dir):
    store = CheckpointStore(str(Path(canonical_root_dir).resolve()))
    store.load(read_only=True)
    return {item["checkpoint_id"]: item for item in store.all_checkpoints}


def _checkpoint_matches(receipt, checkpoints):
    receipt_checkpoint = receipt.get("checkpoint") or {}
    checkpoint_id = receipt_checkpoint.get("checkpoint_id")
    checkpoint = checkpoints.get(checkpoint_id)
    if checkpoint is None:
        return False
    expected_revision = "journal:" + checkpoint["checkpoint_digest"]
    return receipt_checkpoint.get("canonical_revision") == expected_revision


def _candidate_ids_match(candidate, receipt):
    prepared = {
        (item.get("entity_type"), item.get("entity_id"))
        for item in ((candidate.get("prepare_report") or {}).get("candidates") or [])
    }
    committed = {
        (item.get("entity_type"), item.get("entity_id"))
        for item in (receipt.get("candidates") or [])
    }
    return not prepared or prepared == committed


def _canonical_refs(receipt):
    refs = {"ingestion_id": receipt["ingestion_id"]}
    checkpoint = receipt.get("checkpoint") or {}
    if checkpoint:
        refs["checkpoint_id"] = checkpoint.get("checkpoint_id")
        refs["canonical_revision"] = checkpoint.get("canonical_revision")
    journal = receipt.get("journal") or {}
    refs["events_appended"] = journal.get("events_appended", 0)
    provenance_ids = []
    for item in receipt.get("candidates") or []:
        entity_type = item.get("entity_type")
        entity_id = item.get("entity_id")
        if entity_type == "MEMORY":
            refs["memory_id"] = entity_id
        elif entity_type == "PROVENANCE":
            provenance_ids.append(entity_id)
    if provenance_ids:
        refs["provenance_id"] = provenance_ids[0]
        refs["provenance_ids"] = provenance_ids
    return refs


def _mark_reconciliation(store, candidate, reason, receipt=None):
    fields = {
        "status": "FAILED",
        "errors": ["%s: %s" % (RECONCILIATION_REQUIRED, reason)],
    }
    if receipt is not None:
        fields["commit_report"] = deepcopy(receipt)
    store.update(
        candidate["candidate_id"],
        expected_candidate_digest=candidate["candidate_digest"],
        **fields)
    return {
        "candidate_id": candidate["candidate_id"],
        "action": "MARK_RECONCILIATION_REQUIRED",
        "status": "FAILED",
        "reason": reason,
    }


def heal_prepared_candidates(*, store, canonical_root_dir,
                             ingestion_root=None):
    """Repair PREPARED operational state using receipts/checkpoints only."""
    ingestion_root = Path(
        ingestion_root or (Path(canonical_root_dir) / "ingestion")).resolve()
    prepared = store.all(status="PREPARED")
    results = []
    try:
        checkpoints = _checkpoint_index(canonical_root_dir)
        checkpoint_error = None
    except Exception as exc:  # fail closed; never attempt canonical repair here
        checkpoints = {}
        checkpoint_error = type(exc).__name__

    for candidate in prepared:
        if checkpoint_error is not None:
            results.append(_mark_reconciliation(
                store, candidate, "CHECKPOINT_SCAN_FAILED:%s" % checkpoint_error))
            continue
        ingestion_id = _ingestion_id(candidate)
        if ingestion_id is None:
            results.append(_mark_reconciliation(
                store, candidate, "INGESTION_ID_MISSING_OR_CONFLICTING"))
            continue
        try:
            receipt = load_receipt(str(ingestion_root), ingestion_id)
        except Exception as exc:
            results.append(_mark_reconciliation(
                store, candidate, "RECEIPT_READ_FAILED:%s" % type(exc).__name__))
            continue
        if receipt is None:
            results.append(_mark_reconciliation(
                store, candidate, "INGESTION_RECEIPT_MISSING"))
            continue

        status = receipt.get("status")
        if status == STATUS_COMMITTED_CHECKPOINTED:
            if (not _checkpoint_matches(receipt, checkpoints)
                    or not _candidate_ids_match(candidate, receipt)):
                results.append(_mark_reconciliation(
                    store, candidate, "COMMIT_EVIDENCE_INCONSISTENT", receipt))
                continue
            approved_at = ((receipt.get("approval") or {}).get("approved_at")
                           or (receipt.get("audit") or {}).get("attempted_at")
                           or _now_iso())
            store.update(
                candidate["candidate_id"],
                expected_candidate_digest=candidate["candidate_digest"],
                status="APPROVED", commit_report=deepcopy(receipt),
                canonical_refs=_canonical_refs(receipt), errors=[],
                approved_at=approved_at)
            results.append({
                "candidate_id": candidate["candidate_id"],
                "action": "RESTORE_APPROVED_STATE",
                "status": "APPROVED",
            })
            continue

        if status == STATUS_NOT_COMMITTED:
            journal = receipt.get("journal") or {}
            if receipt.get("checkpoint") or journal.get("events_appended", 0):
                results.append(_mark_reconciliation(
                    store, candidate, "NOT_COMMITTED_HAS_CANONICAL_EFFECT", receipt))
                continue
            store.update(
                candidate["candidate_id"],
                expected_candidate_digest=candidate["candidate_digest"],
                status="READY_FOR_REVIEW", errors=[])
            results.append({
                "candidate_id": candidate["candidate_id"],
                "action": "RETURN_READY_FOR_REVIEW",
                "status": "READY_FOR_REVIEW",
            })
            continue

        if status in _PARTIAL_STATUSES:
            reason = "PARTIAL_INGESTION:%s" % status
        else:
            reason = "UNSUPPORTED_INGESTION_STATUS:%s" % status
        results.append(_mark_reconciliation(store, candidate, reason, receipt))

    return {
        "scanned": len(prepared),
        "restored_approved": sum(
            item["action"] == "RESTORE_APPROVED_STATE" for item in results),
        "returned_ready_for_review": sum(
            item["action"] == "RETURN_READY_FOR_REVIEW" for item in results),
        "reconciliation_required": sum(
            item["action"] == "MARK_RECONCILIATION_REQUIRED"
            for item in results),
        "results": results,
    }
