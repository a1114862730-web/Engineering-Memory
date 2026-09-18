"""Durable idempotency ledger tests for the Receipt-first submit path.

Regression coverage for the lost-response retry defect
(TASK-EMH-MCP-RECEIPT-SUBMIT-TIMEOUT-REPLAY-REPAIR-GLM-1):

- one logical submission with a stable key -> exactly one authoritative
  effect, no matter how the client retries (identical content, regenerated
  content, concurrent duplicate, gateway restart, or a crash between the
  canonical commit and the ledger outcome write);
- same key with different content -> fail-closed rejection that carries the
  original outcome for client reconciliation;
- unkeyed (legacy) submissions keep the exact pre-existing behavior.
"""
import hashlib
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console", WORKSPACE / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.jcs import canonical_json

from console_runtime.idempotency_ledger import (
    DECISION_CLAIMED, DECISION_COMPLETED, DECISION_CONFLICT,
    DECISION_CONTENT_DIVERGENT, DECISION_IN_PROGRESS, DECISION_MISMATCH,
    IdempotencyLedger,
)
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_schema import normalize_receipt, RECEIPT_VERSION

from readmodel_fixture_world import build_world


@pytest.fixture
def receipt_world(tmp_path):
    canonical = tmp_path / "canonical"
    world = build_world(canonical)
    world["eng"].close()
    world["proj"].close()
    fts = Fts5DiscoveryIndex(str(canonical))
    fts.rebuild()
    fts.close()
    run = tmp_path / "run"
    readmodel = tmp_path / "readmodel"
    run.mkdir()
    readmodel.mkdir()
    gateway = OrchestratorGateway(
        canonical_root_dir=str(canonical), run_dir_path=str(run),
        readmodel_dir_path=str(readmodel),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    return {"root": canonical, "run": run, "readmodel": readmodel,
            "world": world, "gateway": gateway}


def make_receipt(gateway, **changes):
    revision = gateway.project_context("project:sandbox-alpha")[
        "canonical_revision"]
    value = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-RECEIPT-TEST",
        "task_id": "TASK-1",
        "actor": "WEB_CHATGPT",
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": revision, "starting_state": {"status": "OPEN"}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
        "facts": [{"fact": "bounded receipt fact"}],
        "decisions": [], "friction": [],
        "verification": [{"test": "targeted", "result": "PASS"}],
        "unresolved": [], "next_actions": [{"action": "independent review"}],
        "constraints": ["no git closeout"], "evidence": [],
        "git": {"before": None, "after": None},
    }
    value.update(changes)
    return value


def fast_ledger(gateway, **overrides):
    """Inject a test-speed ledger into the (lazily built) ReceiptGateway."""
    kwargs = {"poll_timeout_seconds": 1.0,
              "recovery_scan_after_seconds": 0.1,
              "poll_interval_seconds": 0.05,
              "stale_claim_seconds": 2.0}
    kwargs.update(overrides)
    receipts = gateway.receipts
    ledger = IdempotencyLedger(receipts.idempotency_ledger_path, **kwargs)
    receipts._idempotency_ledger_instance = ledger
    return ledger


def candidate_stats(gateway):
    candidates = list(gateway.write_loop.store.all())
    approved = [c for c in candidates if c.get("status") == "APPROVED"]
    return {"count": len(candidates), "approved": len(approved),
            "ids": sorted(c["candidate_id"] for c in candidates)}


def receipt_identity(receipt):
    normalized, digest = normalize_receipt(receipt)
    payload = canonical_json(normalized).encode("utf-8")
    return digest, hashlib.sha256(payload).hexdigest()


KEY = "task-glm-idem-0001"


# -- exact replay -----------------------------------------------------------

def test_keyed_exact_retry_replays_from_ledger(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"
    assert first["reason_code"] == "MACHINE_CONTRACT_COMMITTED"
    assert first["idempotent_replay"] is False

    second = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert second["idempotent_replay"] is True
    assert second["reason_code"] == "IDEMPOTENT_REPLAY"
    assert second["ingestion_status"] == "ACCEPTED"
    assert second["idempotency"]["source"] == "LEDGER"
    assert (second["idempotency"]["original_receipt_id"]
            == first["receipt_id"])
    assert second["candidate_id"] == first["candidate_id"]
    assert second["handoff_snapshot"] == first["handoff_snapshot"]

    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


def test_unkeyed_exact_retry_keeps_legacy_behavior(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"
    second = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert second["idempotent_replay"] is True
    assert second["reason_code"] == "IDEMPOTENT_REPLAY"
    assert "idempotency" not in second
    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


# -- the P5c defect: regenerated content under a stable key -----------------

def test_keyed_regenerated_content_retry_is_fail_closed(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    first_receipt = make_receipt(
        gateway, facts=[{"fact": "original engineering fact"}],
        extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(first_receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"

    # Client regenerated the receipt (fresh content identity) but reuses
    # the same logical key after losing the first response.
    regenerated = make_receipt(
        gateway, facts=[{"fact": "regenerated engineering fact v2"}],
        extensions={"idempotency_key": KEY})
    assert regenerated["facts"] != first_receipt["facts"]

    second = gateway.submit_engineering_receipt(regenerated, transport="CLI")
    assert second["ingestion_status"] == "REJECTED"
    assert second["reason_code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert second["idempotent_replay"] is False
    assert (second["idempotency"]["original_outcome"]["candidate_id"]
            == first["candidate_id"])
    assert second["candidate_created"] is False

    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


def test_keyed_terminal_rejection_replays_deterministically(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    receipt = make_receipt(
        gateway,
        baseline={"revision": "REV-DOES-NOT-EXIST",
                  "starting_state": {"status": "OPEN"}},
        extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "CONFLICT"
    assert first["reason_code"] == "BASELINE_REVISION_CONFLICT"

    second = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert second["idempotent_replay"] is True
    assert second["reason_code"] == "IDEMPOTENT_REPLAY"
    assert second["ingestion_status"] == "CONFLICT"
    assert second["idempotency"]["source"] == "LEDGER"
    stats = candidate_stats(gateway)
    assert stats["count"] == 0


# -- key hygiene ------------------------------------------------------------

@pytest.mark.parametrize("bad_key", ["short", "bad key!", "x" * 200, 42])
def test_invalid_idempotency_key_rejected(receipt_world, bad_key):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway, extensions={"idempotency_key": bad_key})
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "IDEMPOTENCY_KEY_INVALID"
    assert candidate_stats(gateway)["count"] == 0


def test_same_key_different_actor_binding_conflicts(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"

    second = gateway.submit_engineering_receipt(
        receipt, transport="MCP", transport_actor=None)
    assert second["ingestion_status"] == "REJECTED"
    assert second["reason_code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert second["idempotency"]["bound_actor_binding"] == "transport:CLI"
    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


# -- concurrency ------------------------------------------------------------

def test_concurrent_same_key_yields_single_authoritative_effect(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway, poll_timeout_seconds=20.0)
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    barrier = threading.Barrier(2)

    def run():
        barrier.wait()
        return gateway.submit_engineering_receipt(receipt, transport="CLI")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [f.result() for f in
                         (pool.submit(run), pool.submit(run))]

    outcomes = sorted([first, second], key=lambda r: (
        0 if r["reason_code"] == "MACHINE_CONTRACT_COMMITTED" else 1,))
    winner, loser = outcomes
    assert winner["ingestion_status"] == "ACCEPTED"
    assert winner["reason_code"] == "MACHINE_CONTRACT_COMMITTED"
    assert loser["idempotent_replay"] is True
    assert loser["reason_code"] == "IDEMPOTENT_REPLAY"
    assert loser["candidate_id"] == winner["candidate_id"]
    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


def test_concurrent_holder_stall_returns_retryable_in_progress(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway, poll_timeout_seconds=0.5,
                recovery_scan_after_seconds=60.0,
                stale_claim_seconds=60.0)
    receipts = gateway.receipts
    original_prepare = receipts.write_loop.prepare
    # Event-driven stall BEFORE the canonical commit: the holder blocks in
    # prepare (no writer lock held, candidate still DETECTED), so the
    # competing submission observes CLAIMED and the durable-fact scan
    # proves no authoritative effect exists yet.
    release = threading.Event()

    def stalled_prepare(*args, **kwargs):
        release.wait(timeout=60.0)
        return original_prepare(*args, **kwargs)

    receipts.write_loop.prepare = stalled_prepare
    try:
        receipt = make_receipt(gateway,
                               extensions={"idempotency_key": KEY})
        result_box = {}

        def run_holder():
            result_box["first"] = gateway.submit_engineering_receipt(
                receipt, transport="CLI")

        thread = threading.Thread(target=run_holder)
        thread.start()
        # Wait until the holder owns the durable claim, then compete.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            record = None
            try:
                record = receipts._idempotency_ledger_instance.fetch_record(
                    KEY, "project:sandbox-alpha")
            except Exception:
                record = None
            if record is not None:
                break
            time.sleep(0.05)
        assert record is not None, "holder never claimed the key"

        competing = gateway.submit_engineering_receipt(
            receipt, transport="CLI")
        assert competing["transport_status"] == "RETRYABLE_ERROR"
        assert competing["reason_code"] == "SUBMISSION_IN_PROGRESS"
        assert competing["idempotent_replay"] is False

        release.set()
        thread.join(timeout=60.0)
        assert result_box["first"]["ingestion_status"] == "ACCEPTED"

        settled = gateway.submit_engineering_receipt(
            receipt, transport="CLI")
        assert settled["idempotent_replay"] is True
        assert settled["reason_code"] == "IDEMPOTENT_REPLAY"
        stats = candidate_stats(gateway)
        assert stats["count"] == 1 and stats["approved"] == 1
    finally:
        receipts.write_loop.prepare = original_prepare


# -- restart durability -----------------------------------------------------

def test_ledger_survives_gateway_restart(receipt_world):
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"

    # A fresh gateway over the same run_dir/canonical root models a process
    # restart: every in-memory structure is gone, only durable facts remain.
    restarted = OrchestratorGateway(
        canonical_root_dir=str(receipt_world["root"]),
        run_dir_path=str(receipt_world["run"]),
        readmodel_dir_path=str(receipt_world["readmodel"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    fast_ledger(restarted)
    second = restarted.submit_engineering_receipt(receipt, transport="CLI")
    assert second["idempotent_replay"] is True
    assert second["reason_code"] == "IDEMPOTENT_REPLAY"
    assert second["candidate_id"] == first["candidate_id"]
    stats = candidate_stats(restarted)
    assert stats["count"] == 1 and stats["approved"] == 1


# -- crash windows ----------------------------------------------------------

def test_crash_after_commit_before_ledger_completion_recovers(receipt_world,
                                                              monkeypatch):
    """The canonical commit succeeded but the holder died before writing the
    ledger outcome: the next retry must reconstruct the effect from durable
    facts instead of re-executing the pipeline."""
    gateway = receipt_world["gateway"]
    fast_ledger(gateway)
    monkeypatch.setattr(IdempotencyLedger, "complete",
                        lambda self, **kwargs: False)
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"
    assert first["candidate_id"] is not None
    assert any("completion pending" in w for w in first["warnings"])

    monkeypatch.undo()
    second = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert second["idempotent_replay"] is True
    assert second["reason_code"] == "IDEMPOTENT_REPLAY"
    assert second["ingestion_status"] == "ACCEPTED"
    assert second["idempotency"].get("recovered") is True
    assert second["candidate_id"] == first["candidate_id"]
    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


def test_stale_claim_without_effect_is_taken_over(receipt_world):
    """A holder crashed before intake (no candidate, no effect): after the
    stale threshold a retry takes the claim over and executes exactly once."""
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway,
                           extensions={"idempotency_key": KEY})
    digest, payload_hash = receipt_identity(receipt)

    ledger = fast_ledger(gateway)
    ledger.claim(key=KEY, project_id="project:sandbox-alpha",
                 actor_binding="transport:CLI", normalized_digest=digest,
                 first_receipt_id="RCP-ORPHANED0000000000000000000000",
                 first_payload_hash=payload_hash)
    # Age the claim past the stale threshold.
    aged = (datetime.now(timezone.utc)
            - timedelta(hours=2)).isoformat(timespec="milliseconds")
    conn = sqlite3.connect(str(ledger.path))
    try:
        conn.execute(
            "UPDATE idempotency_claims SET created_at=?, updated_at=?"
            " WHERE idempotency_key=?", (aged, aged, KEY))
        conn.commit()
    finally:
        conn.close()

    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED"
    assert result["reason_code"] == "MACHINE_CONTRACT_COMMITTED"
    assert result["idempotent_replay"] is False
    stats = candidate_stats(gateway)
    assert stats["count"] == 1 and stats["approved"] == 1


# -- ledger primitives (unit) ----------------------------------------------

def test_ledger_claim_classifies_and_cas_roundtrip(tmp_path):
    ledger = IdempotencyLedger(tmp_path / "ledger.sqlite3")
    first = ledger.claim(key="k-12345678", project_id="project:p",
                         actor_binding="transport:CLI",
                         normalized_digest="d1",
                         first_receipt_id="RCP-1", first_payload_hash="h1")
    assert first.kind == DECISION_CLAIMED

    conflict = ledger.claim(key="k-12345678", project_id="project:p",
                            actor_binding="actor:OTHER",
                            normalized_digest="d1",
                            first_receipt_id="RCP-2",
                            first_payload_hash="h2")
    assert conflict.kind == DECISION_CONFLICT

    in_progress = ledger.claim(key="k-12345678", project_id="project:p",
                               actor_binding="transport:CLI",
                               normalized_digest="d1",
                               first_receipt_id="RCP-3",
                               first_payload_hash="h3")
    assert in_progress.kind == DECISION_IN_PROGRESS

    divergent = ledger.claim(key="k-12345678", project_id="project:p",
                             actor_binding="transport:CLI",
                             normalized_digest="d2",
                             first_receipt_id="RCP-4",
                             first_payload_hash="h4")
    assert divergent.kind == DECISION_CONTENT_DIVERGENT  # unsettled + different digest

    # A wrong owner cannot complete; the rightful owner can.
    assert ledger.complete(key="k-12345678", project_id="project:p",
                           owner="forged", outcome={"reason_code": "X"}) is False
    assert ledger.complete(key="k-12345678", project_id="project:p",
                           owner=first.owner,
                           outcome={"ingestion_status": "ACCEPTED"}) is True

    replay = ledger.claim(key="k-12345678", project_id="project:p",
                          actor_binding="transport:CLI",
                          normalized_digest="d1",
                          first_receipt_id="RCP-5",
                          first_payload_hash="h5")
    assert replay.kind == DECISION_COMPLETED
    assert replay.outcome["ingestion_status"] == "ACCEPTED"

    mismatch = ledger.claim(key="k-12345678", project_id="project:p",
                            actor_binding="transport:CLI",
                            normalized_digest="d2",
                            first_receipt_id="RCP-6",
                            first_payload_hash="h6")
    assert mismatch.kind == DECISION_MISMATCH

    # Separate project records are independent.
    other = ledger.claim(key="k-12345678", project_id="project:q",
                         actor_binding="transport:CLI",
                         normalized_digest="d1",
                         first_receipt_id="RCP-7",
                         first_payload_hash="h7")
    assert other.kind == DECISION_CLAIMED
