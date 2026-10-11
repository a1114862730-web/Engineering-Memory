import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console", WORKSPACE / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from ingestion.receipt import write_receipt
from ingestion.pipeline import IngestionPipeline
from runtime.fts5_discovery import Fts5DiscoveryIndex

from console_runtime.canonical import CanonicalSession, ProjectRoomBindingError
from console_runtime import bootstrap as bootstrap_module
from console_runtime.bootstrap import restore_engineering_context
from console_runtime.contracts import (
    RECEIPT_SEMANTIC_PROFILES, receipt_candidate_type,
)
from console_runtime.current_context_projection import project_from_gateway
from console_runtime.health import ingestion_audit
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.projects import SUBMISSION_SCOPE_GLOBAL_GOVERNANCE
from console_runtime.recall import RecallEngine
from console_runtime.receipt_schema import RECEIPT_VERSION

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


@pytest.mark.parametrize("failure", [None, "store", "timeout", "exception", "validation"])
def test_m7_real_gateway_attempt_propagation_and_cleanup(receipt_world, tmp_path, monkeypatch, failure):
    from test_candidate_store_write_fence import make_control, open_first_write
    from console_runtime import installation as install, candidate_store as stores
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    import hashlib
    manager, path, _ = make_control(tmp_path, monkeypatch)
    gateway = receipt_world["gateway"]
    gateway.write_loop.store = stores.CandidateStore(path)
    receipt = make_receipt(gateway)
    normalized, _ = normalize_receipt(receipt)
    fingerprint = hashlib.sha256(canonical_json(normalized).encode()).hexdigest()
    open_first_write(manager, path, fingerprint)
    observed = []
    original = stores.CandidateStore._append
    def append(store, candidate_id):
        context = install._ATTEMPT.get()
        assert context is not None
        observed.append(dict(context))
        if failure == "store": raise OSError("isolated store failure")
        if failure == "timeout": raise TimeoutError("isolated timeout")
        if failure == "exception": raise RuntimeError("isolated exception")
        return original(store, candidate_id)
    monkeypatch.setattr(stores.CandidateStore, "_append", append)
    if failure == "validation": receipt["attempt_id"] = "forged"
    if failure == "exception":
        with pytest.raises(RuntimeError, match="isolated exception"):
            gateway.submit_engineering_receipt(receipt, transport="CLI")
    else:
        result = gateway.submit_engineering_receipt(receipt, transport="CLI")
        if failure is None:
            assert result["ingestion_status"] == "ACCEPTED"
            assert len(observed) == 4  # Real intake, prepare, approve and finalize.
            assert len({json.dumps(item, sort_keys=True) for item in observed}) == 1
            permit = manager.read()["pending"]["retirement"]["first_write"]
            assert permit["bound_attempt_id"] == result["audit_receipt"]["attempt_audit_id"]
            assert permit["receipt_id"] == result["receipt_id"]
        elif failure == "validation":
            assert not observed
    assert install._ATTEMPT.get() is None
    if failure != "validation":
        assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    with pytest.raises(install.InstallationError, match="PRODUCTION_WRITE_BLOCKED"):
        stores.CandidateStore(path).create(candidate_type="RUNTIME_OBSERVATION",
            project_id="project:fixture", room_id="room:fixture", claim="direct",
            claim_domain="INTERPRETATION", evidence={})


def test_m7_same_payload_real_gateway_requests_one_attempt(receipt_world, tmp_path, monkeypatch):
    from test_candidate_store_write_fence import make_control, open_first_write
    from console_runtime import installation as install, candidate_store as stores
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    import hashlib
    manager, path, _ = make_control(tmp_path, monkeypatch)
    gateway = receipt_world["gateway"]
    gateway.write_loop.store = stores.CandidateStore(path)
    receipt = make_receipt(gateway)
    normalized, _ = normalize_receipt(receipt)
    open_first_write(manager, path, hashlib.sha256(canonical_json(normalized).encode()).hexdigest())
    # Both requests reach their own durable audit INTENT before either binds.
    barrier = threading.Barrier(2)
    receipts = gateway.receipts
    original = receipts.audit.begin
    ids = []
    def begin(**kwargs):
        result = original(**kwargs)
        ids.append(result["audit_id"])
        barrier.wait(timeout=10)
        return result
    monkeypatch.setattr(receipts.audit, "begin", begin)
    def submit(_): return gateway.submit_engineering_receipt(receipt, transport="CLI")
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, range(2)))
    assert len(set(ids)) == 2
    assert sorted(item["ingestion_status"] for item in results) == ["ACCEPTED", "REJECTED"]
    loser = next(item for item in results if item["ingestion_status"] == "REJECTED")
    assert loser["reason_code"] == "FIRST_WRITE_ATTEMPT_ALREADY_BOUND"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert len(rows) == 4 and len({row["candidate_id"] for row in rows}) == 1
    permit = manager.read()["pending"]["retirement"]["first_write"]
    winner = next(item for item in results if item["ingestion_status"] == "ACCEPTED")
    assert permit["bound_attempt_id"] == winner["audit_receipt"]["attempt_audit_id"]
    assert install._ATTEMPT.get() is None


def test_m7_response_lost_exact_product_effect_readback(receipt_world, tmp_path, monkeypatch):
    import hashlib
    import shutil
    from test_candidate_store_write_fence import make_control, open_first_write
    from console_runtime import installation as install, candidate_store as stores
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    manager, path, _ = make_control(tmp_path, monkeypatch)
    gateway = receipt_world["gateway"]
    gateway.write_loop.store = stores.CandidateStore(path)
    receipt = make_receipt(gateway)
    normalized, _ = normalize_receipt(receipt)
    open_first_write(manager, path, hashlib.sha256(canonical_json(normalized).encode()).hexdigest())
    stamp = gateway.receipts._stamp_identity
    def lost(body, *args, **kwargs):
        if body.get("reason_code") == "MACHINE_CONTRACT_COMMITTED":
            raise RuntimeError("response lost after physical and Canonical effect")
        return stamp(body, *args, **kwargs)
    monkeypatch.setattr(gateway.receipts, "_stamp_identity", lost)
    with pytest.raises(RuntimeError, match="response lost"):
        gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert install._ATTEMPT.get() is None
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    # Reconcile via a detached, exact fixture copy in the selected layout. The
    # classifier consumes durable evidence, never the missing response object.
    selected_data = Path(manager.read()["current"]["roots"]["data_root"])
    shutil.copytree(receipt_world["root"], selected_data / "canonical-main")
    shutil.copytree(receipt_world["run"] / "gateway-audit", path.parent / "gateway-audit")
    assert manager.first_write_effect(manager.read()) == "ATTEMPT_BOUND_PRODUCT_EFFECT"
    before = path.read_bytes()
    repeated = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert repeated["reason_code"] == "FIRST_WRITE_ATTEMPT_ALREADY_BOUND"
    assert path.read_bytes() == before


def test_concurrent_independent_receipts_wait_for_canonical_writer(
        receipt_world):
    gateway = receipt_world["gateway"]
    receipts = [
        make_receipt(
            gateway, goal_id="GOAL-CONCURRENT-LANE-%s" % lane,
            task_id="CONCURRENT-LANE-%s" % lane)
        for lane in "ABCD"
    ]
    assert len({receipt["baseline"]["revision"]
                for receipt in receipts}) == 1
    barrier = threading.Barrier(4)

    def submit(receipt):
        barrier.wait()
        return gateway.submit_engineering_receipt(receipt, transport="CLI")

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(submit, receipts))

    assert {result["ingestion_status"] for result in results} == {"ACCEPTED"}
    assert {result["reason_code"] for result in results} == {
        "MACHINE_CONTRACT_COMMITTED"}
    assert len({result["candidate_id"] for result in results}) == 4
    candidates = [
        gateway.write_loop.store.get(result["candidate_id"])
        for result in results
    ]
    assert {candidate["status"] for candidate in candidates} == {"APPROVED"}
    assert {
        candidate["canonical_refs"]["canonical_revision"]
        for candidate in candidates
    } == {result["canonical_revision"] for result in results}


def test_receipt_stage_telemetry_is_bounded_and_opt_in(
        receipt_world, monkeypatch):
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    result = receipt_world["gateway"].submit_engineering_receipt(
        make_receipt(
            receipt_world["gateway"],
            goal_id="GOAL-TELEMETRY",
            task_id="TELEMETRY-ONE"),
        transport="CLI")

    assert result["ingestion_status"] == "ACCEPTED"
    telemetry = result["telemetry"]
    assert telemetry["schema_version"] == \
        "EMH_LOCAL_RECEIPT_TELEMETRY_V1"
    timing = telemetry["timing_ms"]
    top = timing["top_level_exclusive_ms"]
    assert {
        "validation_ms", "audit_intent_ms", "candidate_prepare_ms",
        "approval_ms", "canonical_readback_ms", "handoff_ms",
        "goal_ledger_ms", "response_build_ms", "audit_outcome_ms",
        "orchestration_overhead_ms",
    } == set(top)
    assert all(isinstance(value, int) and value >= 0 for value in top.values())
    assert sum(top.values()) == timing["closure"]["top_level_sum_ms"]
    assert timing["closure"]["absolute_error_ms"] <= \
        timing["closure"]["rounding_tolerance_ms"]
    nested = timing["nested_inclusive_ms"]
    validation = nested["validation_detail_ms"]
    assert {"schema_validation_ms", "project_binding_ms",
            "candidate_identity_check_ms", "historical_ingestion_check_ms",
            "git_validation_ms", "policy_ms"} <= set(validation)
    approval = nested["approval_detail_ms"]
    assert {"admission_revalidation_ms", "pipeline_total_ms",
            "candidate_finalize_ms", "other_ms", "pipeline_detail"} <= \
        set(approval)
    assert top["approval_ms"] >= max(
        approval["admission_revalidation_ms"], approval["pipeline_total_ms"],
        approval["candidate_finalize_ms"])
    pipeline = approval["pipeline_detail"]
    acquisition = pipeline["writer_acquisition"]
    assert acquisition["writer_acquisition_total_ms"] >= 0
    assert acquisition["writer_acquisition_attempt_setup_ms"] >= 0
    assert acquisition["writer_acquisition_attempts"] >= 1
    assert acquisition["os_lock_poll_ms_status"] == "EVIDENCE_GAP"
    assert pipeline["writer_lock_hold_ms"] >= max(
        pipeline["writer_lock_detail_ms"].values())
    amplification = telemetry["data_amplification"]
    assert amplification["input"]["receipt_bytes"] > 0
    assert amplification["input"]["new_canonical_events"] > 0
    assert amplification["canonical"]["historical_events_read"] >= 0
    assert amplification["canonical"]["bytes_appended"] > 0
    assert amplification["candidate_store"]["candidates_read"] >= 0
    candidate_io = amplification["candidate_store_io"]
    assert candidate_io["load_operations"] >= 1
    assert candidate_io["records_loaded"] >= 0
    assert candidate_io["bytes_read"] >= 0
    assert candidate_io["rewrite_operations"] == 0
    assert candidate_io["append_operations"] == 4
    assert candidate_io["durable_append_operations"] == 4
    assert candidate_io["records_written"] >= 1
    assert candidate_io["bytes_written"] > 0
    assert candidate_io["records_written"] == \
        candidate_io["append_operations"]
    assert candidate_io["atomic_replace_operations"] == 0
    assert candidate_io["get_operations"] >= 1
    assert candidate_io["all_operations"] >= 1
    assert candidate_io["mutation_operations"] >= 1
    assert amplification["historical_receipts"]["files_read"] >= 0
    assert amplification["sqlite"]["events_applied"] > 0
    assert amplification["fts"]["docs_read"] > 0
    assert amplification["readmodel"]["files_written"] > 0
    assert amplification["readmodel"]["bytes_written"] > 0
    assert len(json.dumps(telemetry, sort_keys=True)) < 12288


def test_receipt_reuses_atomic_candidate_results_and_validated_journal(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    from runtime.engine import JournalEngine

    real_get = gateway.write_loop.store.get
    real_open = JournalEngine.open
    calls = {"get": 0}
    opens = {"read_only": 0, "write": 0}

    def counted_get(candidate_id):
        calls["get"] += 1
        return real_get(candidate_id)

    def counted_open(engine, read_only=False):
        opens["read_only" if read_only else "write"] += 1
        return real_open(engine, read_only=read_only)

    monkeypatch.setattr(gateway.write_loop.store, "get", counted_get)
    monkeypatch.setattr(JournalEngine, "open", counted_open)
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert calls["get"] == 2
    assert opens == {"read_only": 3, "write": 1}
    sqlite = result["telemetry"]["data_amplification"]["sqlite"]
    assert sqlite["journal_events_scanned"] > 0
    assert sqlite["journal_bytes_scanned"] == 0
    reused = result["telemetry"]["data_amplification"]["request_context"]
    assert reused["replay_executed"] == 3
    assert result["telemetry"]["data_amplification"]["commit_checkpoint_readback"] == 1
    assert reused["request_context_reuse_hits"] == 2
    assert reused["replay_avoided"] == 2
    assert reused["reuse_rejected"] == 0
    assert reused["reuse_rejected_reason"] == []
    assert reused["scope"] == "REQUEST_LOCAL_PREFLIGHT_ONLY"


def test_idempotent_replay_does_not_claim_request_context_avoidance(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway, task_id="TELEMETRY-IDEMPOTENT")
    first = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert first["ingestion_status"] == "ACCEPTED"

    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    replayed = gateway.submit_engineering_receipt(receipt, transport="CLI")

    counters = replayed["telemetry"]["data_amplification"]["request_context"]
    assert replayed["idempotent_replay"] is True
    assert counters["replay_executed"] == 1
    assert counters["request_context_reuse_hits"] == 0
    assert counters["replay_avoided"] == 0


def test_receipt_replay_counters_follow_no_reuse_and_rejected_paths(
    receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt_gateway = gateway.receipts
    real_resolve = receipt_gateway._resolve_binding

    def no_reuse(*args, **kwargs):
        project, room, scope, before, binding, _context = real_resolve(
            *args, **kwargs)
        return project, room, scope, before, binding, None

    monkeypatch.setattr(receipt_gateway, "_resolve_binding", no_reuse)
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    result = gateway.submit_engineering_receipt(make_receipt(
        gateway, task_id="TELEMETRY-NO-REUSE"), transport="CLI")
    counters = result["telemetry"]["data_amplification"]["request_context"]
    assert result["ingestion_status"] == "ACCEPTED"
    assert counters["replay_executed"] == 5
    assert counters["replay_avoided"] == 0
    assert counters["request_context_reuse_hits"] == 0

    monkeypatch.setattr(receipt_gateway, "_resolve_binding", real_resolve)

    def mismatched(*args, **kwargs):
        project, room, scope, before, binding, context = real_resolve(
            *args, **kwargs)
        context = dict(context)
        context["canonical_revision"] = "journal:" + ("0" * 64)
        return project, room, scope, before, binding, context

    monkeypatch.setattr(receipt_gateway, "_resolve_binding", mismatched)
    rejected = gateway.submit_engineering_receipt(make_receipt(
        gateway, task_id="TELEMETRY-REUSE-MISMATCH"), transport="CLI")
    rejected_counters = rejected["telemetry"]["data_amplification"][
        "request_context"]
    assert rejected["ingestion_status"] == "REJECTED"
    assert rejected_counters["replay_avoided"] == 0
    assert rejected_counters["reuse_rejected"] == 1
    assert rejected_counters["reuse_rejected_reason"] == [
        "VERIFIED_REQUEST_CONTEXT_IDENTITY_MISMATCH"]


def test_writer_acquisition_total_tracks_controlled_lock_wall(receipt_world):
    from runtime.writer_lock import WriterLock

    root = str(receipt_world["root"])
    blocker = WriterLock(root)
    blocker.acquire("telemetry-controlled-blocker")
    released = threading.Event()

    def release():
        blocker.release()
        released.set()

    timer = threading.Timer(0.2, release)
    timer.start()
    started = time.perf_counter()
    eng, metrics = receipt_world["gateway"].write_loop.pipeline.\
        _open_write_engine()
    elapsed_ms = int(round((time.perf_counter() - started) * 1000.0))
    eng.close()
    timer.join()

    assert released.is_set()
    assert metrics["writer_acquisition_attempts"] > 1
    assert metrics["writer_acquisition_total_ms"] >= 150
    assert abs(metrics["writer_acquisition_total_ms"] - elapsed_ms) <= 50


def test_receipt_stage_telemetry_is_absent_by_default(receipt_world):
    result = receipt_world["gateway"].submit_engineering_receipt(
        make_receipt(
            receipt_world["gateway"],
            goal_id="GOAL-NO-TELEMETRY",
            task_id="NO-TELEMETRY-ONE"),
        transport="CLI")

    assert result["ingestion_status"] == "ACCEPTED"
    assert "telemetry" not in result


def test_early_return_retains_executed_validation(receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway, task_id="EARLY-VALIDATION")
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    def unavailable(*args, **kwargs):
        time.sleep(0.015)
        raise ProjectRoomBindingError("controlled fixture failure")
    monkeypatch.setattr(gateway.receipts, "_resolve_binding", unavailable)
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    telemetry = result["telemetry"]
    assert telemetry["early_return_reason"] == result["reason_code"]
    timing = telemetry["timing_ms"]
    assert timing["top_level_exclusive_ms"]["validation_ms"] >= 10
    assert timing["nested_inclusive_ms"]["validation_detail_ms"]["project_binding_ms"] >= 10
    assert timing["closure"]["absolute_error_ms"] <= 2
    assert not any(key.startswith("_active") for key in telemetry)


def test_scope_early_return_does_not_invent_schema_execution(receipt_world, monkeypatch):
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    result = receipt_world["gateway"].receipts.submit({}, transport="CLI", submission_scope="INVALID")
    assert result["telemetry"]["early_return_reason"] == "SUBMISSION_SCOPE_INVALID"
    detail = result["telemetry"]["timing_ms"]["nested_inclusive_ms"]["validation_detail_ms"]
    assert "schema_validation_ms" not in detail


def test_candidate_store_duration_measures_durability_operations(receipt_world, monkeypatch):
    import console_runtime.candidate_store as module
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway, task_id="DURATION-OPERATIONS")
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")
    original = module.os.fsync
    def fsync(fd):
        time.sleep(0.002)
        return original(fd)
    monkeypatch.setattr(module.os, "fsync", fsync)
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED"
    durations = result["telemetry"]["data_amplification"]["candidate_store_io"]
    assert durations["load_ms"] > 0
    assert durations["fsync_ms"] >= durations["append_operations"]
    assert durations["append_ms"] >= durations["fsync_ms"]
    assert durations["rewrite_ms"] == 0
    assert durations["replace_ms"] == 0


def observation(observed_at, target_revision, *, target="runtime:emh-mcp-gateway"):
    return {
        "observed_at": observed_at,
        "target": target,
        "target_revision": target_revision,
    }


def parse_timestamp(value):
    return datetime.fromisoformat(
        value[:-1] + "+00:00" if value.endswith("Z") else value)


def journal_bytes(root):
    return {
        name: (Path(root) / name).read_bytes()
        for name in ("events.jsonl", "journal_head.json", "checkpoint_head.json")
    }


def readmodel_memory_entry(readmodel_root, memory_id):
    for path in Path(readmodel_root).rglob("memories.json"):
        document = json.loads(path.read_text(encoding="utf-8"))
        for entry in document.get("entries") or []:
            if entry.get("entity_id") == memory_id:
                return entry
    return None


def bootstrap_inputs(decisions=()):
    revision = "journal:" + "a" * 64
    project_context = {
        "project": {"project_id": "project:sandbox-alpha"},
        "scope": {"active_project_room_id": "ROOM-ACTIVE"},
        "canonical_revision": revision,
        "warnings": [],
    }
    recall = {
        "result": {
            "included": {
                "memories": [],
                "decisions": list(decisions),
                "incidents": [],
                "constraints": [{
                    "entity_id": "MEM-CONSTRAINT",
                    "entity_type": "MEMORY",
                    "freshness_status": "FRESH",
                }],
            },
            "excluded": {},
        },
        "warnings": [],
    }
    return project_context, recall, {"warnings": []}


def projected_latest_decision(value=None, *, status="AVAILABLE", gaps=()):
    return {
        "projection": {
            "latest_decision": {
                "value": value,
                "status": status,
                "source": None,
                "reason": None,
            },
        },
        "evidence_gaps": list(gaps),
    }


def test_bootstrap_uses_available_projection_decision_as_aggregate(
        monkeypatch):
    receipt_decision = {"answer": "RETURN_TO_CROSS_AI_ACCESS"}
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision(receipt_decision))
    project_context, recall, projection = bootstrap_inputs()

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert result["latest_decision"] == receipt_decision
    assert "LATEST_DECISION_MISSING" not in result["evidence_gaps"]


def test_bootstrap_projection_decision_precedes_unbound_recall_decision(
        monkeypatch):
    native_decision = {
        "entity_id": "DEC-NATIVE",
        "entity_type": "DECISION",
        "decision": "NATIVE_DECISION",
        "temporal": {"decided_at": "2026-09-01T00:00:00Z"},
    }
    receipt_decision = {"answer": "RECEIPT_DECISION"}
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision(receipt_decision))
    project_context, recall, projection = bootstrap_inputs([native_decision])

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert result["latest_decision"] == receipt_decision


def test_bootstrap_retains_missing_gap_when_both_decision_views_are_empty(
        monkeypatch):
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision(
            status="EVIDENCE_GAP"))
    project_context, recall, projection = bootstrap_inputs()

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert result["latest_decision"] is None
    assert "LATEST_DECISION_MISSING" in result["evidence_gaps"]


def test_bootstrap_projection_fallback_removes_only_decision_missing_gap(
        monkeypatch):
    receipt_decision = {"answer": "RETURN_TO_CROSS_AI_ACCESS"}
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision(
            receipt_decision, gaps=("SOME_OTHER_GAP",)))
    project_context, recall, projection = bootstrap_inputs()

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert result["latest_decision"] == receipt_decision
    assert result["evidence_gaps"] == ["SOME_OTHER_GAP"]


def test_bootstrap_reads_compact_excluded_counts_without_false_zero_gaps(
        monkeypatch):
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision({"answer": "READY"}))
    project_context, recall, projection = bootstrap_inputs()
    recall["result"]["excluded"] = {
        "budget": {
            "items": [{"entity_id": "MEM-REF"}],
            "total_count": 211,
            "returned_ref_count": 1,
            "omitted_count": 210,
        },
        "superseded": {
            "items": [{"entity_id": "MEM-OLD"}],
            "total_count": 1,
            "returned_ref_count": 1,
            "omitted_count": 0,
        },
        "stale": {"items": [], "total_count": 0,
                  "returned_ref_count": 0, "omitted_count": 0},
        "closed_room": {"refs": [], "count": 0, "omitted_count": 0},
        "wrong_project": {"items": [], "total_count": 0,
                          "returned_ref_count": 0, "omitted_count": 0},
    }

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert "RECALL_EXCLUDED_BUDGET:211" not in result["evidence_gaps"]
    assert "RECALL_EXCLUDED_SUPERSEDED:1" in result["evidence_gaps"]
    assert result["budget_summary"]["excluded_by_reason"]["budget"] == 211
    assert not any(gap.endswith(":4") for gap in result["evidence_gaps"])
    assert not any("STALE" in gap or "CLOSED_ROOM" in gap
                   or "WRONG_PROJECT" in gap
                   for gap in result["evidence_gaps"])


def test_bootstrap_excluded_count_keeps_legacy_list_compatibility(monkeypatch):
    monkeypatch.setattr(
        bootstrap_module, "project_from_gateway",
        lambda *args, **kwargs: projected_latest_decision({"answer": "READY"}))
    project_context, recall, projection = bootstrap_inputs()
    recall["result"]["excluded"] = {
        "budget": [{"entity_id": "MEM-A"}, {"entity_id": "MEM-B"}],
        "superseded": [],
    }

    result = bootstrap_module._ready_response(
        object(), project_context, recall, projection)

    assert "RECALL_EXCLUDED_BUDGET:2" not in result["evidence_gaps"]
    assert result["budget_summary"]["excluded_by_reason"]["budget"] == 2
    assert not any("SUPERSEDED" in gap for gap in result["evidence_gaps"])


def test_submit_binds_project_and_machine_contract_commits_once(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    before = journal_bytes(receipt_world["root"])

    first = gateway.submit_engineering_receipt(receipt)
    assert first["transport_status"] == "OK"
    assert first["ingestion_status"] == "ACCEPTED"
    assert first["canonical_effect"] == "CANONICAL_COMMITTED"
    assert first["project_id"] == "project:sandbox-alpha"
    assert first["room_resolved"] == receipt_world["world"]["ids"]["active_room"]
    assert first["candidate_status"] == "APPROVED"
    assert first["approved_by"] == "EMH_MACHINE_CONTRACT"
    candidate = gateway.write_loop.store.get(first["candidate_id"])
    assert candidate["commit_report"]["approval"]["approved_by"] \
        == "EMH_MACHINE_CONTRACT"
    after = journal_bytes(receipt_world["root"])
    assert after != before

    second = gateway.submit_engineering_receipt(receipt)
    assert second["idempotent_replay"] is True
    assert second["candidate_id"] == first["candidate_id"]
    assert len(gateway.write_loop.store.all()) == 1
    assert second["ingestion_status"] == "ACCEPTED"
    assert journal_bytes(receipt_world["root"]) == after


def test_downstream_failure_reports_partial_canonical_effect_truthfully(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "DOWNSTREAM-PARTIAL-PERSISTENCE"
    before = journal_bytes(receipt_world["root"])

    def fail_downstream(_self, _events, _checkpoint):
        raise RuntimeError("simulated downstream projection failure")

    monkeypatch.setattr(IngestionPipeline, "_run_downstream", fail_downstream)

    first = gateway.submit_engineering_receipt(receipt)

    assert first["ingestion_status"] == "CONFLICT"
    assert first["candidate_status"] == "FAILED"
    assert first["canonical_effect"] == "UNKNOWN_REQUIRES_RECONCILIATION"
    assert first["canonical_revision"] != receipt["baseline"]["revision"]
    assert first["handoff_snapshot"]["canonical_effect"] \
        == "UNKNOWN_REQUIRES_RECONCILIATION"
    assert not any("Goal ledger" in warning for warning in first["warnings"])
    candidate = gateway.write_loop.store.get(first["candidate_id"])
    report = candidate["commit_report"]
    assert report["status"] == "DOWNSTREAM_PROJECTION_FAILED"
    assert report["journal_effects"] == {
        "events_appended": 2,
        "new_event_ids": report["journal_effects"]["new_event_ids"],
        "sequence_delta": 2,
        "checkpoint_created": True,
    }
    assert len(report["journal_effects"]["new_event_ids"]) == 2
    after = journal_bytes(receipt_world["root"])
    assert after != before

    replayed = gateway.submit_engineering_receipt(receipt)

    assert replayed["idempotent_replay"] is True
    assert replayed["ingestion_status"] == "CONFLICT"
    assert replayed["canonical_effect"] == "UNKNOWN_REQUIRES_RECONCILIATION"
    assert replayed["candidate_id"] == first["candidate_id"]
    assert journal_bytes(receipt_world["root"]) == after


def test_global_governance_cli_binds_global_room_and_requires_review(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "GLOBAL-GOVERNANCE-CLI"
    before = journal_bytes(receipt_world["root"])
    monkeypatch.setenv("EMH_PIPELINE_TELEMETRY", "1")

    result = gateway.submit_engineering_receipt(
        receipt, transport="CLI",
        submission_scope=SUBMISSION_SCOPE_GLOBAL_GOVERNANCE)

    assert result["transport_status"] == "OK"
    assert result["ingestion_status"] == "REVIEW_REQUIRED"
    assert result["reason_code"] == "HUMAN_REVIEW_REQUIRED"
    assert result["canonical_effect"] == "NONE_PENDING_HUMAN_REVIEW"
    assert result["room_resolved"] == receipt_world["world"]["ids"]["global_room"]
    assert result["candidate_status"] == "READY_FOR_REVIEW"
    assert result["approved_by"] is None
    assert result["approval_policy"]["decision"] == "REQUIRE_CONFIRMATION"
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    assert candidate["room_id"] == receipt_world["world"]["ids"]["global_room"]
    counters = result["telemetry"]["data_amplification"]["request_context"]
    assert counters["replay_executed"] == 3
    assert counters["replay_avoided"] == 2
    assert counters["reuse_rejected"] == 0
    assert journal_bytes(receipt_world["root"]) == before


def test_global_governance_scope_is_not_exposed_through_mcp(receipt_world):
    gateway = receipt_world["gateway"]
    before_candidates = len(gateway.write_loop.store.all())
    result = gateway.submit_engineering_receipt(
        make_receipt(gateway), transport="MCP",
        submission_scope=SUBMISSION_SCOPE_GLOBAL_GOVERNANCE)
    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "GLOBAL_GOVERNANCE_LOCAL_CLI_REQUIRED"
    assert len(gateway.write_loop.store.all()) == before_candidates


def test_unknown_submission_scope_fails_closed(receipt_world):
    gateway = receipt_world["gateway"]
    before_candidates = len(gateway.write_loop.store.all())
    result = gateway.submit_engineering_receipt(
        make_receipt(gateway), transport="CLI", submission_scope="ROOM-ARBITRARY")
    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "SUBMISSION_SCOPE_INVALID"
    assert len(gateway.write_loop.store.all()) == before_candidates


def test_receipt_machine_digest_approval_then_recall_uses_existing_path_a(
        receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "APPROVE-READBACK"
    submitted = gateway.submit_engineering_receipt(receipt)
    candidate = gateway.write_loop.store.get(submitted["candidate_id"])
    assert submitted["canonical_effect"] == "CANONICAL_COMMITTED"
    assert candidate["status"] == "APPROVED"
    assert candidate["commit_report"]["status"] == "COMMITTED_CHECKPOINTED"
    recalled = gateway.recall(
        query="bounded receipt fact",
        project_id="project:sandbox-alpha",
        intent="HISTORY")
    claims = [item.get("claim") or ""
              for item in recalled["result"]["included"]["memories"]]
    assert any("bounded receipt fact" in claim for claim in claims)


def test_approved_receipt_replay_reuses_first_handoff_without_writes(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "APPROVE-THEN-REPLAY"
    submitted = gateway.submit_engineering_receipt(receipt)
    candidate = gateway.write_loop.store.get(submitted["candidate_id"])
    snapshot = submitted["handoff_snapshot"]

    after_approval = gateway.project_context("project:sandbox-alpha")
    assert after_approval["canonical_revision"] != receipt["baseline"]["revision"]
    journal_after_approval = journal_bytes(receipt_world["root"])

    replayed = gateway.submit_engineering_receipt(receipt)
    assert replayed["idempotent_replay"] is True
    assert replayed["ingestion_status"] == "ACCEPTED"
    assert replayed["candidate_id"] == submitted["candidate_id"]
    assert replayed["handoff_snapshot"] == snapshot
    assert len(gateway.write_loop.store.all()) == 1
    assert len(gateway.receipts.handoffs.all()) == 1
    assert journal_bytes(receipt_world["root"]) == journal_after_approval
    assert gateway.project_context("project:sandbox-alpha")[
        "canonical_revision"] == after_approval["canonical_revision"]


def test_unrelated_revision_change_replay_reuses_first_handoff(receipt_world):
    gateway = receipt_world["gateway"]
    original = make_receipt(gateway)
    original["task_id"] = "ORIGINAL-RECEIPT"
    first = gateway.submit_engineering_receipt(original)

    unrelated = make_receipt(gateway)
    unrelated["task_id"] = "UNRELATED-RECEIPT"
    other = gateway.submit_engineering_receipt(unrelated)
    journal_after_unrelated = journal_bytes(receipt_world["root"])

    replayed = gateway.submit_engineering_receipt(original)
    assert replayed["idempotent_replay"] is True
    assert replayed["candidate_id"] == first["candidate_id"]
    assert replayed["handoff_snapshot"] == first["handoff_snapshot"]
    assert len(gateway.write_loop.store.all()) == 2
    assert len(gateway.receipts.handoffs.all()) == 2
    assert journal_bytes(receipt_world["root"]) == journal_after_unrelated


def test_baseline_conflict_and_cross_project_write_create_no_candidate(receipt_world):
    gateway = receipt_world["gateway"]
    stale = make_receipt(gateway)
    stale["baseline"]["revision"] = "journal:stale"
    conflict = gateway.submit_engineering_receipt(stale)
    assert conflict["ingestion_status"] == "CONFLICT"
    assert conflict["reason_code"] == "BASELINE_REVISION_CONFLICT"

    closed = make_receipt(gateway, project_id="project:sandbox-beta")
    rejected = gateway.submit_engineering_receipt(closed)
    assert rejected["ingestion_status"] == "REJECTED"
    assert rejected["room_resolved"] is None
    assert gateway.write_loop.store.all() == []


def test_same_receipt_id_with_different_content_is_rejected(receipt_world):
    gateway = receipt_world["gateway"]
    original = make_receipt(gateway)
    normalized = gateway.receipts.submit(original)
    collision = make_receipt(gateway)
    collision["receipt_id"] = normalized["receipt_id"]
    collision["facts"] = [{"fact": "different content under reused identity"}]

    rejected = gateway.submit_engineering_receipt(collision)
    assert rejected["ingestion_status"] == "REJECTED"
    assert rejected["reason_code"] == "RECEIPT_ID_DIGEST_MISMATCH"
    assert len(gateway.write_loop.store.all()) == 1


def test_failed_and_design_receipts_preserve_semantics_and_auto_commit(receipt_world):
    gateway = receipt_world["gateway"]
    failed = make_receipt(gateway)
    failed["outcome"] = {"result": "FAILED",
                         "resulting_state": {"status": "FAILED"}}
    failed["task_id"] = "FAILED-TASK"
    body = gateway.submit_engineering_receipt(failed)
    candidate = gateway.write_loop.store.get(body["candidate_id"])
    assert body["ingestion_status"] == "ACCEPTED"
    assert candidate["status"] == "APPROVED"
    assert candidate["candidate_type"] == "INCIDENT"
    assert "outcome=FAILED" in candidate["claim"]

    design = make_receipt(gateway)
    design["task_id"] = "DESIGN-TASK"
    design["actor"] = "CODEX"
    design["actor_role"] = "DESIGNER"
    design["receipt_type"] = "ARCHITECTURE_DESIGN"
    design["decisions"] = [{"decision": "MCP and CLI share one gateway"}]
    design_body = gateway.submit_engineering_receipt(design, transport="CLI")
    design_candidate = gateway.write_loop.store.get(design_body["candidate_id"])
    assert design_body["ingestion_status"] == "ACCEPTED"
    assert design_candidate["status"] == "APPROVED"
    assert design_candidate["candidate_type"] == "DECISION"
    assert design["git"] == {"before": None, "after": None}


@pytest.mark.parametrize(("receipt_type", "candidate_type"), [
    (receipt_type, profile.candidate_type)
    for receipt_type, profile in sorted(RECEIPT_SEMANTIC_PROFILES.items())
])
def test_receipt_type_semantic_matrix(receipt_type, candidate_type):
    receipt = {
        "receipt_type": receipt_type,
        "actor_role": "ORCHESTRATOR",
        "outcome": {"result": "PASS"},
        "decisions": [{"decision": "content must not override type"}],
    }
    assert receipt_candidate_type(receipt) == candidate_type


def test_unknown_receipt_type_is_explicit_history_not_task_closeout():
    for outcome in ("PASS", "FAILED", "BLOCKED", "EVIDENCE_GAP"):
        receipt = {
            "receipt_type": "FUTURE_UNMAPPED_TYPE",
            "actor_role": "DESIGNER",
            "outcome": {"result": outcome},
            "decisions": [{"decision": "must not trigger open inference"}],
        }
        assert receipt_candidate_type(receipt) == "EXPLICIT_REMEMBER"


def test_unknown_receipt_type_remains_recordable_without_semantic_escalation(
        receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "UNKNOWN-NEUTRAL-FALLBACK",
        "receipt_type": "NEW_BUSINESS_VOCABULARY",
        "decisions": [{"decision": "content must not escalate semantics"}],
    })

    result = gateway.submit_engineering_receipt(receipt)
    candidate = gateway.write_loop.store.get(result["candidate_id"])

    assert result["ingestion_status"] == "ACCEPTED"
    assert candidate["candidate_type"] == "EXPLICIT_REMEMBER"
    assert candidate["candidate_type"] not in {
        "TASK_CLOSEOUT", "DECISION", "INCIDENT"}


@pytest.mark.parametrize("receipt_type", ["CONSTRUCTION", "FIX"])
def test_ordinary_receipts_remain_recordable_without_observation(
        receipt_world, receipt_type):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "NO-OBSERVATION-" + receipt_type
    receipt["receipt_type"] = receipt_type

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["candidate_status"] == "APPROVED"
    assert "observation" not in receipt.get("extensions", {})


@pytest.mark.parametrize("receipt_type", [
    "RUNTIME_ACCEPTANCE",
    "INCIDENT_HISTORY",
    "ENGINEERING_USAGE_FRICTION",
    "VERIFICATION",
    "SELF_USAGE_TEST",
])
def test_observation_style_receipts_require_observation_before_candidate(
        receipt_world, receipt_type):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "MISSING-OBSERVATION-" + receipt_type
    receipt["receipt_type"] = receipt_type
    before = journal_bytes(receipt_world["root"])

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "OBSERVATION_REQUIRED"
    assert result["candidate_created"] is False
    assert gateway.write_loop.store.all() == []
    assert journal_bytes(receipt_world["root"]) == before


@pytest.mark.parametrize("invalid_observation", [
    {"observed_at": "2026-08-27", "target": "runtime:gateway",
     "target_revision": "pid:1"},
    {"observed_at": "2026-08-27T12:30:00Z", "target": "",
     "target_revision": "pid:1"},
    {"observed_at": "2026-08-27T12:30:00Z", "target": "runtime:gateway",
     "target_revision": 1},
])
def test_invalid_observation_is_rejected_before_candidate(
        receipt_world, invalid_observation):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "INVALID-OBSERVATION",
        "receipt_type": "VERIFICATION",
        "extensions": {"observation": invalid_observation},
    })

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "INVALID_OBSERVATION"
    assert result["candidate_created"] is False
    assert gateway.write_loop.store.all() == []


@pytest.mark.parametrize("target_revision", [
    None,
    "pid:27120",
    "commit:26950c9",
    "journal:916892",
    "sha256:abcdef",
    "receipt:EFR-EXAMPLE",
    "activation:gateway-refresh",
    "future-instance:opaque-value",
])
def test_observation_target_revision_vocabulary_is_open(
        receipt_world, target_revision):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "OPEN-TARGET-REVISION",
        "receipt_type": "VERIFICATION",
        "extensions": {"observation": observation(
            "2026-08-27T12:30:00Z", target_revision)},
    })

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    expected = target_revision if target_revision is not None else "null"
    assert "observation_target_revision=%s" % expected in candidate["claim"]


def test_observation_ab_preserves_occurrence_target_and_machine_capture(
        receipt_world):
    gateway = receipt_world["gateway"]
    old = make_receipt(gateway)
    old.update({
        "task_id": "OBSERVATION-A",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "VERIFICATION",
        "facts": [{"receipt_semantics_visible": False}],
        "extensions": {
            "captured_at": "2026-08-27T12:30:00Z",
            "observation": observation(
                "2026-08-27T12:30:00Z", "pid:29208"),
        },
    })
    old_before = datetime.now(timezone.utc)
    old_result = gateway.submit_engineering_receipt(old, transport="CLI")
    old_after = datetime.now(timezone.utc)

    new = make_receipt(gateway)
    new.update({
        "task_id": "OBSERVATION-B",
        "receipt_type": "VERIFICATION",
        "facts": [{"receipt_semantics_visible": True}],
        "extensions": {
            "captured_at": "2026-08-27T20:30:00Z",
            "observation": observation(
                "2026-08-27T20:30:00Z", "pid:27120"),
        },
    })
    new_before = datetime.now(timezone.utc)
    new_result = gateway.submit_engineering_receipt(new)
    new_after = datetime.now(timezone.utc)

    assert old_result["ingestion_status"] == "ACCEPTED"
    assert new_result["ingestion_status"] == "ACCEPTED"
    old_refs = gateway.write_loop.store.get(
        old_result["candidate_id"])["canonical_refs"]
    new_refs = gateway.write_loop.store.get(
        new_result["candidate_id"])["canonical_refs"]
    with CanonicalSession(str(receipt_world["root"])) as canonical:
        old_memory = canonical.get_entity(old_refs["memory_id"])
        new_memory = canonical.get_entity(new_refs["memory_id"])
        old_provenance = canonical.get_entity(old_refs["provenance_id"])
        new_provenance = canonical.get_entity(new_refs["provenance_id"])

    assert old_memory["observed_at"] == "2026-08-27T12:30:00Z"
    assert new_memory["observed_at"] == "2026-08-27T20:30:00Z"
    assert old_memory["observed_at"] != new_memory["observed_at"]
    assert "observation_target_revision=pid:29208" in old_memory["claim"]
    assert "observation_target_revision=pid:27120" in new_memory["claim"]
    assert "observation_target=runtime:emh-mcp-gateway" in old_memory["claim"]
    assert "observation_target=runtime:emh-mcp-gateway" in new_memory["claim"]
    old_captured = parse_timestamp(old_provenance["captured_at"])
    new_captured = parse_timestamp(new_provenance["captured_at"])
    assert old_before <= old_captured <= old_after
    assert new_before <= new_captured <= new_after
    assert old_provenance["captured_at"] != old["extensions"]["captured_at"]
    assert new_provenance["captured_at"] != new["extensions"]["captured_at"]
    assert old_provenance["authority_level"] == "OPERATIONAL_SECONDARY"
    assert new_provenance["authority_level"] == "OPERATIONAL_SECONDARY"


def test_cli_transport_preserves_non_mcp_actor_identity(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "LOCAL-CODEX-ACTOR",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
    })

    result = gateway.submit_engineering_receipt(receipt, transport="CLI")

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["executor_actor"] == {
        "actor": "CODEX", "actor_role": "CONSTRUCTOR"}
    candidate = gateway.inspect(
        kind="candidates", project_id="project:sandbox-alpha",
        identifier=result["candidate_id"])["result"]
    assert candidate["evidence"]["source_ref"].startswith(
        "agent-report://CODEX/")
    recalled = gateway.recall(
        query="bounded receipt fact", project_id="project:sandbox-alpha",
        intent="PROVENANCE", include_provenance=True)["result"]
    assert any(item.get("submitter") == "CODEX"
               for item in recalled["provenance"])


def test_shared_gateway_rejects_unknown_actor_for_both_local_paths(
        receipt_world, tmp_path, monkeypatch, capsys):
    from console.emh import main

    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "UNKNOWN-DIRECT-CLI",
        "actor": "UNKNOWN_PARTNER",
        "actor_role": "CONSTRUCTOR",
    })
    direct = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert direct["ingestion_status"] == "REJECTED"
    assert direct["reason_code"] == "ACTOR_NOT_REGISTERED"
    assert direct["candidate_created"] is False

    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(receipt_world["root"]))
    monkeypatch.setenv("EMH_RUN_DIR", str(receipt_world["run"]))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(receipt_world["readmodel"]))
    task = {
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-UNKNOWN-PARTNER",
        "task_id": "UNKNOWN-PRODUCE-SUBMIT",
        "actor": "UNKNOWN_PARTNER",
        "actor_role": "READ_ONLY_REVIEWER",
        "receipt_type": "READ_ONLY_REVIEW",
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
    }
    task_path = tmp_path / "unknown-task.json"
    output_path = tmp_path / "unknown-receipt.json"
    task_path.write_text(json.dumps(task), encoding="utf-8")
    assert main([
        "produce-receipt", "--task-result", str(task_path),
        "--output", str(output_path), "--repo-root", str(WORKSPACE),
        "--submit",
    ]) == 2
    produced = json.loads(capsys.readouterr().out)
    assert produced["gateway"]["ingestion_status"] == "REJECTED"
    assert produced["gateway"]["reason_code"] == "ACTOR_NOT_REGISTERED"


def test_mcp_web_chatgpt_registration_and_transport_contract_remain_valid(
        receipt_world):
    result = receipt_world["gateway"].submit_engineering_receipt(
        make_receipt(receipt_world["gateway"]))

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["executor_actor"] == {
        "actor": "WEB_CHATGPT", "actor_role": "ORCHESTRATOR"}


def test_receipt_policy_decision_semantics_characterization(receipt_world):
    policy = receipt_world["gateway"].policy
    submit = policy.evaluate(
        "receipt.submit", scope={"authority_scope": "ROOM"})
    routine_approve = policy.evaluate(
        "candidate.approve", scope={"authority_scope": "ROOM"},
        authority_impact="ROUTINE", evidence_complete=True)
    high_impact = policy.evaluate(
        "candidate.approve", scope={"authority_scope": "GLOBAL"},
        authority_impact="HIGH", evidence_complete=True)

    assert (submit["decision"], submit["reason"]) == (
        "ALLOW", "read or operational workflow action")
    assert (routine_approve["decision"], routine_approve["reason"]) == (
        "ALLOW", "routine complete-evidence write")
    assert (high_impact["decision"], high_impact["reason"]) == (
        "REQUIRE_CONFIRMATION",
        "high-impact, global, or incomplete-evidence write")


def test_local_cli_has_no_authenticated_policy_principal_but_keeps_legacy_actor(
        receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "LOCAL-CLI-PRINCIPAL-LABEL"

    accepted = gateway.submit_engineering_receipt(
        receipt, transport="CLI", transport_actor=None)

    assert accepted["ingestion_status"] == "ACCEPTED"
    assert accepted["authenticated_transport_actor"] is None
    assert accepted["policy_evaluation_principal"] == {
        "actor_id": None,
        "role": None,
        "source": "NO_AUTHENTICATED_TRANSPORT",
    }
    assert accepted["tool_access_context"] == {
        "authentication_required": False,
        "mode": "LOCAL_CLI",
    }
    assert accepted["policy"]["actor"] == {
        "actor_id": "WEB_CHATGPT",
        "role": "ENGINEERING_ORCHESTRATOR",
    }
    assert (accepted["policy"]["decision"], accepted["policy"]["reason"]) \
        == ("ALLOW", "read or operational workflow action")


def test_authenticated_transport_actor_is_separate_from_executor_and_bound(
        receipt_world):
    gateway = receipt_world["gateway"]
    gateway.actors.register(
        "CLAUDE_TEST", credential="claude-receipt-test-token-0001")
    gateway.bind_actor_project("CLAUDE_TEST", "project:sandbox-alpha")
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "TRANSPORT-EXECUTOR-SEPARATION",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
    })

    accepted = gateway.submit_engineering_receipt(
        receipt, transport="MCP", transport_actor="CLAUDE_TEST")

    assert accepted["ingestion_status"] == "ACCEPTED"
    assert accepted["transport_actor"] == {
        "actor_id": "CLAUDE_TEST", "role": "MCP_CLIENT"}
    assert accepted["executor_actor"] == {
        "actor": "CODEX", "actor_role": "CONSTRUCTOR"}
    assert accepted["authenticated_transport_actor"] == {
        "actor_id": "CLAUDE_TEST", "role": "MCP_CLIENT"}
    assert accepted["receipt_executor"] == {
        "actor": "CODEX", "actor_role": "CONSTRUCTOR"}
    assert accepted["policy_evaluation_principal"] == {
        "actor_id": "CLAUDE_TEST", "role": "MCP_CLIENT"}
    assert accepted["policy"]["actor"] == \
        accepted["policy_evaluation_principal"]
    assert accepted["tool_access_context"] == {
        "authentication_required": True,
        "mode": "AUTHENTICATED_MCP",
    }
    candidate = gateway.write_loop.store.get(accepted["candidate_id"])
    assert candidate["evidence"]["source_ref"].startswith(
        "agent-report://CODEX/")
    audit_before_unbind = gateway.audit.recent()[-1]
    assert audit_before_unbind["actor"] == {
        "actor_id": "CLAUDE_TEST", "role": "MCP_CLIENT"}

    gateway.unbind_actor_project("CLAUDE_TEST", "project:sandbox-alpha")
    blocked_receipt = make_receipt(gateway)
    blocked_receipt["task_id"] = "UNBOUND-TRANSPORT"
    blocked = gateway.submit_engineering_receipt(
        blocked_receipt, transport="MCP", transport_actor="CLAUDE_TEST")

    assert blocked["ingestion_status"] == "REJECTED"
    assert blocked["reason_code"] == "ACTOR_NOT_BOUND"
    assert blocked["candidate_created"] is False
    assert gateway.write_loop.store.get(accepted["candidate_id"])[
        "evidence"] == candidate["evidence"]


@pytest.mark.parametrize("transport_actor,executor_actor,executor_role", [
    ("WEB_CHATGPT", "WEB_CHATGPT", "ORCHESTRATOR"),
    ("CODEX", "CODEX", "CONSTRUCTOR"),
    ("DEEPSEEK", "DEEPSEEK", "READ_ONLY_REVIEWER"),
])
def test_receipt_identity_labels_follow_authenticated_transport_without_policy_drift(
        receipt_world, transport_actor, executor_actor, executor_role):
    gateway = receipt_world["gateway"]
    gateway.bind_actor_project(transport_actor, "project:sandbox-alpha")
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "IDENTITY-%s" % transport_actor,
        "actor": executor_actor,
        "actor_role": executor_role,
        "git": {"before": None, "after": None},
    })

    accepted = gateway.submit_engineering_receipt(
        receipt, transport="MCP", transport_actor=transport_actor)

    principal = {"actor_id": transport_actor, "role": "MCP_CLIENT"}
    executor = {"actor": executor_actor, "actor_role": executor_role}
    assert accepted["ingestion_status"] == "ACCEPTED"
    assert accepted["authenticated_transport_actor"] == principal
    assert accepted["transport_actor"] == principal
    assert accepted["actor"] == principal
    assert accepted["policy_evaluation_principal"] == principal
    assert accepted["policy"]["actor"] == principal
    assert accepted["receipt_executor"] == executor
    assert accepted["executor_actor"] == executor
    assert (accepted["policy"]["decision"], accepted["policy"]["reason"]) == (
        "ALLOW", "read or operational workflow action")
    assert (accepted["approval_policy"]["decision"],
            accepted["approval_policy"]["reason"]) == (
                "ALLOW", "routine complete-evidence write")
    assert accepted["approved_by"] == "EMH_MACHINE_CONTRACT"
    assert "credential" not in json.dumps(accepted).casefold()


def test_observation_retry_rebinds_observed_at_without_nameerror(
        receipt_world, monkeypatch):
    pipeline = receipt_world["gateway"].write_loop.pipeline
    ingestion_id = "ING-OBSERVATION-RETRY"
    observed_at = "2026-08-27T12:30:00Z"
    write_receipt(pipeline.root, ingestion_id, {
        "ingestion_id": ingestion_id,
        "normalize_params": {"observed_at": observed_at},
    })
    reached = {}

    def fake_pipeline_retry(self, actual_ingestion_id, approval_note=None):
        reached["ingestion_id"] = actual_ingestion_id
        reached["approval_note"] = approval_note
        reached["observed_at"] = self._bound_observed_at
        return {"status": "RETRY_BRANCH_REACHED"}

    monkeypatch.setattr(IngestionPipeline, "retry", fake_pipeline_retry)

    result = pipeline.retry(
        ingestion_id, approval_note="preserve observation binding")

    assert result == {"status": "RETRY_BRANCH_REACHED"}
    assert reached == {
        "ingestion_id": ingestion_id,
        "approval_note": "preserve observation binding",
        "observed_at": observed_at,
    }


def test_engineering_decision_is_recallable_but_not_an_active_constraint(
        receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt.update({
        "task_id": "DECISION-RECALL-BRIDGE",
        "actor": "CODEX",
        "actor_role": "DESIGNER",
        "receipt_type": "ARCHITECTURE_DESIGN",
        "decisions": [{
            "decision": "Keep Connector policy local to the consumer."}],
        "facts": [{"fact": "decision preservation marker"}],
    })
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    candidate = gateway.write_loop.store.get(result["candidate_id"])

    recalled = gateway.recall(
        query="decision preservation marker",
        project_id="project:sandbox-alpha", intent="DECISION",
        budget=16000)["result"]
    claims = [item.get("claim") or ""
              for item in recalled["included"]["memories"]]
    context = restore_engineering_context(gateway, "project:sandbox-alpha")

    assert candidate["candidate_type"] == "DECISION"
    assert any("decision preservation marker" in claim for claim in claims)
    assert all("decision preservation marker" not in (item.get("claim") or "")
               for item in context["active_constraints"])


def test_incident_history_pass_does_not_close_goal(receipt_world):
    gateway = receipt_world["gateway"]
    root_goal = "GOAL-INCIDENT-HISTORY-NOT-CLOSEOUT"
    incident = make_receipt(gateway)
    incident.update({
        "goal_id": root_goal,
        "task_id": "HISTORICAL-PASS",
        "receipt_type": "INCIDENT_HISTORY",
        "outcome": {"result": "PASS", "resulting_state": {
            "status": "HISTORICAL_STAGE_RECORDED"}},
        "extensions": {
            "goal_node": {
                "version": "EMH_GOAL_NODE_V1",
                "root_goal_id": root_goal,
                "parent_goal_id": None,
                "relation_type": "ROOT",
            },
            "observation": observation(
                "2026-08-27T10:00:00Z", "receipt:incident-history"),
        },
    })

    committed = gateway.submit_engineering_receipt(incident)
    candidate = gateway.write_loop.store.get(committed["candidate_id"])
    history = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha",
        identifier=root_goal)

    assert candidate["candidate_type"] == "INCIDENT"
    assert history["result"]["root_lifecycle"] != "CLOSED"


def test_five_stage_connector_dry_run_supports_six_recovery_questions(
        receipt_world):
    gateway = receipt_world["gateway"]
    acceptance_scope = {
        "scope": "GOAL_SPECIFIC_ACCEPTANCE",
        "global_mandatory_gate": False,
    }
    assert acceptance_scope["global_mandatory_gate"] is False
    root_goal = "GOAL-CONNECTOR-FIVE-STAGE-FIXTURE"
    stages = [
        ("INCIDENT_HISTORY", "STAGE-1-7-OF-11",
         "Fresh chat exposed only 7 tools of the intended 11 tools; the cause "
         "was unknown, so Runtime was not modified without evidence."),
        ("INCIDENT_HISTORY", "STAGE-2-SERVER-DISCOVER-400",
         "server discover returned 400; this endpoint evidence did not prove "
         "an adapter was required, so no server discover adapter was added."),
        ("INCIDENT_HISTORY", "STAGE-3-PKTMON-GAP",
         "PktMon produced a protocol evidence gap and did not justify a "
         "Runtime Host expansion."),
        ("INCIDENT_HISTORY", "STAGE-4-RECOVERY",
         "Connector capability refresh restored the surface from 7 to 11 "
         "tools without changing Runtime."),
        ("RUNTIME_ACCEPTANCE", "STAGE-5-FRESH-CHAT-PASS",
         "A new fresh chat independently listed 11 tools and passed contract "
         "readback, proving the recovery was real."),
    ]
    submitted = []
    for index, (receipt_type, task_id, fact) in enumerate(stages, 1):
        receipt = make_receipt(gateway)
        receipt.update({
            "goal_id": root_goal,
            "task_id": task_id,
            "receipt_type": receipt_type,
            "facts": [{"stage": index, "fact": fact}],
            "next_actions": [],
            "unresolved": [],
            "extensions": {"observation": observation(
                "2026-08-27T%02d:00:00Z" % (10 + index),
                "activation:stage-%d" % index)},
        })
        if index == 1:
            receipt["extensions"]["goal_node"] = {
                "version": "EMH_GOAL_NODE_V1",
                "root_goal_id": root_goal,
                "parent_goal_id": None,
                "relation_type": "ROOT",
            }
        body = gateway.submit_engineering_receipt(receipt)
        submitted.append(gateway.write_loop.store.get(body["candidate_id"]))

    assert [candidate["candidate_type"] for candidate in submitted] == [
        "INCIDENT", "INCIDENT", "INCIDENT", "INCIDENT",
        "RUNTIME_OBSERVATION",
    ]

    context = restore_engineering_context(
        gateway, "project:sandbox-alpha")
    assert context["status"] == "ENGINEERING_CONTEXT_READY"
    assert context["current_context"]["projection"]["active_goal"][
        "value"] != root_goal
    assert context["current_context"]["projection"]["next_action"][
        "value"] is None

    closeout = make_receipt(gateway)
    closeout.update({
        "goal_id": root_goal + "-CLOSEOUT",
        "task_id": "FIVE-STAGE-CLOSEOUT",
        "receipt_type": "GOAL_CLOSEOUT",
        "facts": [{"fact": "Five fixture stages are causally ordered and recallable."}],
        "next_actions": [],
        "unresolved": [],
        "extensions": {"goal_node": {
            "version": "EMH_GOAL_NODE_V1",
            "root_goal_id": root_goal,
            "parent_goal_id": root_goal,
            "relation_type": "CLOSEOUT",
        }},
    })
    closed = gateway.submit_engineering_receipt(closeout)
    assert gateway.write_loop.store.get(closed["candidate_id"])[
        "candidate_type"] == "TASK_CLOSEOUT"
    history = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha",
        identifier=root_goal)
    assert history["result"]["root_lifecycle"] == "CLOSED"

    questions = {
        "only 7 tools": "only 7 tools",
        "Runtime was not modified": "Runtime was not modified",
        "server discover returned 400": "no server discover adapter",
        "restored the surface": "restored the surface from 7 to 11",
        "proving the recovery": "proving the recovery was real",
    }
    for query, expected in questions.items():
        recalled = gateway.recall(
            query=query, project_id="project:sandbox-alpha",
            intent="HISTORY", budget=16000)["result"]
        claims = "\n".join(
            item.get("claim") or ""
            for item in recalled["included"]["memories"])
        assert expected in claims

    timeline = gateway.recall(
        query="Connector", project_id="project:sandbox-alpha",
        intent="TIMELINE", budget=32000)["result"]
    sequence_by_entity = {
        item["entity_id"]: item["sequence_number"]
        for item in timeline["timeline"]
    }
    stage_sequences = [
        sequence_by_entity[candidate["canonical_refs"]["memory_id"]]
        for candidate in submitted
    ]
    assert stage_sequences == sorted(stage_sequences)


@pytest.mark.parametrize(("record_label", "outcome_result"), [
    ("PASS", "PASS"),
    ("WARN", "PARTIAL"),
    ("FAIL", "FAILED"),
    ("BLOCKED", "BLOCKED"),
])
def test_result_labels_are_recordable_history(
        receipt_world, record_label, outcome_result):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "RESULT-" + record_label
    receipt["outcome"] = {
        "result": outcome_result,
        "resulting_state": {"record_label": record_label},
    }
    receipt["facts"] = [{"result_label": record_label}]

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["candidate_status"] == "APPROVED"
    assert result["approved_by"] == "EMH_MACHINE_CONTRACT"


def test_goal_closeout_machine_commit_closes_goal_tree(receipt_world):
    gateway = receipt_world["gateway"]
    root_goal = "GOAL-AUTO-CLOSE-ROOT"
    root = make_receipt(gateway)
    root["goal_id"] = root_goal
    root["task_id"] = "ROOT-RECORD"
    root["extensions"] = {"goal_node": {
        "version": "EMH_GOAL_NODE_V1",
        "root_goal_id": root_goal,
        "parent_goal_id": None,
        "relation_type": "ROOT",
    }}
    assert gateway.submit_engineering_receipt(root)["candidate_status"] \
        == "APPROVED"

    closeout = make_receipt(gateway)
    closeout["goal_id"] = "GOAL-AUTO-CLOSE-NODE"
    closeout["task_id"] = "CLOSEOUT-RECORD"
    closeout["receipt_type"] = "GOAL_CLOSEOUT"
    closeout["decisions"] = [{
        "decision": "Close only after the approved Receipt chain is durable",
    }]
    closeout["extensions"] = {"goal_node": {
        "version": "EMH_GOAL_NODE_V1",
        "root_goal_id": root_goal,
        "parent_goal_id": root_goal,
        "relation_type": "CLOSEOUT",
    }}
    committed = gateway.submit_engineering_receipt(closeout)

    assert committed["candidate_status"] == "APPROVED"
    assert "observation" not in closeout["extensions"]
    candidate = gateway.write_loop.store.get(committed["candidate_id"])
    assert candidate["candidate_type"] == "TASK_CLOSEOUT"
    history = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha",
        identifier=root_goal)
    assert history["result"]["root_lifecycle"] == "CLOSED"


def test_goal_lifecycle_correction_requires_high_local_review(receipt_world):
    gateway = receipt_world["gateway"]
    goal_id = "GOAL-HIGH-CORRECTION-TEST"
    navigation = make_receipt(gateway)
    navigation.update({
        "goal_id": goal_id, "task_id": "GLC-NAVIGATION",
        "receipt_type": "MAINLINE_NAVIGATION", "decisions": [],
        "outcome": {"result": "PASS", "resulting_state": {
            "active_goal": goal_id, "lane_state": "ACTIONABLE",
            "current_phase": "GLC-TEST", "latest_decision": "GLC test",
            "next_action": "REVIEW", "blockers": [],
        }},
    })
    assert gateway.submit_engineering_receipt(navigation)["candidate_status"] \
        == "APPROVED"
    closeout = make_receipt(gateway)
    closeout.update({"goal_id": goal_id, "task_id": "GLC-CLOSE",
                     "receipt_type": "GOAL_CLOSEOUT", "decisions": []})
    closed = gateway.submit_engineering_receipt(closeout)
    assert closed["candidate_status"] == "APPROVED"
    target_candidate = gateway.write_loop.store.get(closed["candidate_id"])
    correction = make_receipt(gateway)
    correction.update({
        "goal_id": goal_id, "task_id": "GLC-CORRECT",
        "receipt_type": "POLICY_RECONCILIATION",
        "extensions": {"goal_lifecycle_correction": {
            "schema": "EMH_GOAL_LIFECYCLE_CORRECTION_V1",
            "action": "INVALIDATE_ERRONEOUS_CLOSEOUT",
            "target": {
                "receipt_id": closed["receipt_id"],
                "candidate_id": closed["candidate_id"],
                "canonical_revision": target_candidate["canonical_refs"][
                    "canonical_revision"],
            },
            "expected_state_before": "CLOSED", "resulting_state": "ACTIVE",
        }},
    })
    staged = gateway.submit_engineering_receipt(correction)
    assert staged["ingestion_status"] == "REVIEW_REQUIRED"
    assert staged["canonical_effect"] == "NONE_PENDING_HUMAN_REVIEW"
    assert staged["approval_policy"]["authority_impact"] == "HIGH"
    candidate = gateway.write_loop.store.get(staged["candidate_id"])
    assert candidate["status"] == "READY_FOR_REVIEW"
    assert candidate["normalize_params"]["authority_level"] == \
        "AUTHORITATIVE_RULING"
    refused = gateway.memory_work(action="approve", request={
        "project_id": "project:sandbox-alpha",
        "candidate_id": staged["candidate_id"],
    })
    assert refused["status"] == "REQUIRE_CONFIRMATION"
    assert gateway.write_loop.store.get(staged["candidate_id"])["status"] == \
        "READY_FOR_REVIEW"
    # Simulate the existing local digest-confirmed Console approval boundary.
    approved = gateway.write_loop.approve(
        staged["candidate_id"],
        candidate_digest_confirm=candidate["candidate_digest"],
        review_packet_digest_confirm=candidate["review_packet_digest"],
        approved_by="LOCAL_HUMAN_TEST")
    assert approved["status"] == "APPROVED"
    assert gateway.goal_projection._forest(
        "project:sandbox-alpha")["nodes"][goal_id]["lifecycle_status"] \
        == "ACTIVE"
    reopened = project_from_gateway(
        gateway, recall={}, project_id="project:sandbox-alpha",
        canonical_revision=approved["canonical_refs"]["canonical_revision"])
    assert reopened["projection"]["active_goal"]["value"] == goal_id
    later = make_receipt(gateway)
    later.update({"goal_id": goal_id, "task_id": "GLC-RECLOSE",
                  "receipt_type": "GOAL_CLOSEOUT", "decisions": []})
    assert gateway.submit_engineering_receipt(later)["candidate_status"] \
        == "APPROVED"
    stale = make_receipt(gateway)
    stale.update({"goal_id": goal_id, "task_id": "GLC-STALE",
                  "receipt_type": "POLICY_RECONCILIATION",
                  "extensions": correction["extensions"]})
    rejected = gateway.submit_engineering_receipt(stale)
    assert rejected["ingestion_status"] == "REJECTED"
    assert rejected["reason_code"] == "TARGET_NOT_CURRENT_EFFECTIVE_CLOSEOUT"
    assert rejected["candidate_id"] is None
    closed_again = project_from_gateway(
        gateway, recall={}, project_id="project:sandbox-alpha",
        canonical_revision=rejected["canonical_revision"])
    assert closed_again["projection"]["active_goal"]["value"] != goal_id
    assert closed_again["projection"]["inert_navigation"][0]["reason_code"] \
        == "NAVIGATION_INERT:GOAL_EFFECTIVELY_CLOSED"


def test_live_receipt_chain_closeout_cuts_off_current_context_goal(receipt_world):
    gateway = receipt_world["gateway"]
    goal_a = "GOAL-CURRENT-CONTEXT-A"

    admission_a = make_receipt(gateway)
    admission_a.update({
        "goal_id": goal_a,
        "task_id": "ADMIT-GOAL-A",
        "receipt_type": "TASK_ADMISSION",
        "decisions": [],
        "next_actions": [{"action": "OLD-GOAL-A-ACTION"}],
        "unresolved": [],
    })
    admitted_a = gateway.submit_engineering_receipt(admission_a)
    assert admitted_a["candidate_status"] == "APPROVED"
    assert admitted_a["canonical_effect"] == "CANONICAL_COMMITTED"

    before_closeout = restore_engineering_context(
        gateway, "project:sandbox-alpha")
    before_projection = before_closeout["current_context"]["projection"]
    assert before_projection["active_goal"]["value"] == goal_a
    assert before_projection["next_action"]["value"] == {
        "action": "OLD-GOAL-A-ACTION"}

    closeout_a = make_receipt(gateway)
    closeout_a.update({
        "goal_id": goal_a,
        "task_id": "CLOSE-GOAL-A",
        "receipt_type": "GOAL_CLOSEOUT",
        "decisions": [],
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CLOSED"},
        },
        "next_actions": [{"action": "CLOSEOUT-MUST-NOT-BE-CURRENT"}],
        "unresolved": [],
    })
    closed_a = gateway.submit_engineering_receipt(closeout_a)
    assert closed_a["candidate_status"] == "APPROVED"
    assert closed_a["canonical_effect"] == "CANONICAL_COMMITTED"
    closeout_candidate = gateway.write_loop.store.get(
        closed_a["candidate_id"])
    assert closeout_candidate["candidate_type"] == "TASK_CLOSEOUT"
    assert closeout_candidate["canonical_refs"]["checkpoint_id"]

    after_closeout = restore_engineering_context(
        gateway, "project:sandbox-alpha")
    after_projection = after_closeout["current_context"]["projection"]
    assert after_projection["active_goal"]["value"] != goal_a
    assert after_projection["next_action"]["value"] not in ({
        "action": "OLD-GOAL-A-ACTION"}, {
        "action": "CLOSEOUT-MUST-NOT-BE-CURRENT"})

    admission_b = make_receipt(gateway)
    admission_b.update({
        "goal_id": "GOAL-CURRENT-CONTEXT-B",
        "task_id": "ADMIT-GOAL-B",
        "receipt_type": "TASK_ADMISSION",
        "decisions": [],
        "next_actions": [{"action": "GOAL-B-ACTION"}],
        "unresolved": [],
    })
    admitted_b = gateway.submit_engineering_receipt(admission_b)
    assert admitted_b["candidate_status"] == "APPROVED"

    after_goal_b = restore_engineering_context(
        gateway, "project:sandbox-alpha")
    goal_b_projection = after_goal_b["current_context"]["projection"]
    assert goal_b_projection["active_goal"]["value"] == \
        "GOAL-CURRENT-CONTEXT-B"
    assert goal_b_projection["next_action"]["value"] == {
        "action": "GOAL-B-ACTION"}


def test_live_bootstrap_projects_explicit_mainline_and_bounded_parallel_lanes(
        receipt_world):
    gateway = receipt_world["gateway"]
    main_goal = "GOAL-PHASE4-MAINLINE"
    mainline = make_receipt(gateway, **{
        "goal_id": main_goal,
        "task_id": "DECLARE-PHASE4-MAINLINE",
        "receipt_type": "MAINLINE_NAVIGATION",
        "outcome": {"result": "PASS", "resulting_state": {
            "active_goal": main_goal,
            "lane_state": "ACTIONABLE",
            "current_phase": "PHASE_4",
            "latest_decision": "CONTINUE_PHASE_4",
            "next_action": "IMPLEMENT_WS1",
            "blockers": [],
        }},
        "next_actions": [],
        "unresolved": [],
        "extensions": {"observation": observation(
            "2026-09-03T01:00:00Z", "phase4-mainline", target="goal")},
    })
    submitted = gateway.submit_engineering_receipt(mainline)
    assert submitted["candidate_status"] == "APPROVED"

    for index, lane_state in enumerate((
            "EXTERNAL_WAIT", "ACTIONABLE", "INTERNAL_BLOCKED"), 1):
        lane_goal = "GOAL-PARALLEL-%d" % index
        lane = make_receipt(gateway, **{
            "goal_id": lane_goal,
            "task_id": "RECORD-LANE-%d" % index,
            "receipt_type": "TASK_COMPLETED",
            "outcome": {"result": "PASS", "resulting_state": {
                "lane_state": lane_state,
                "current_phase": "LANE-PHASE-%d" % index,
                "latest_decision": "LANE-DECISION-%d" % index,
                "next_action": "LANE-ACTION-%d" % index,
                "blockers": (["WAIT-%d" % index]
                             if lane_state != "ACTIONABLE" else []),
            }},
            "facts": [{"large_historical_blob": "x" * 2000}],
            "next_actions": [],
            "unresolved": [],
            "extensions": {"observation": observation(
                "2026-09-03T0%d:00:00Z" % (index + 1),
                "lane-%d" % index, target="goal")},
        })
        lane_result = gateway.submit_engineering_receipt(lane)
        assert lane_result["candidate_status"] == "APPROVED"

    context = restore_engineering_context(gateway, "project:sandbox-alpha")
    projection = context["current_context"]["projection"]
    lanes = projection["parallel_lanes"]

    assert context["status"] == "ENGINEERING_CONTEXT_READY"
    assert projection["active_goal"]["value"] == main_goal
    assert [lane["lane_state"] for lane in lanes] == [
        "EXTERNAL_WAIT", "ACTIONABLE", "INTERNAL_BLOCKED",
    ]
    assert context["working_set"]["L0_NAVIGATION"][
        "parallel_lanes"] == lanes
    assert all(set(lane) == {
        "goal_id", "lane_state", "current_phase", "next_action", "blockers",
        "source_ref",
    } for lane in lanes)
    assert "large_historical_blob" not in json.dumps(lanes)
    assert context["working_set"]["L1_CURRENT_GOAL_WORKING_SET"][
        "full_historical_claim_blobs_included"] is False

    ordinary = make_receipt(gateway, **{
        "goal_id": "GOAL-PARALLEL-1",
        "task_id": "ORDINARY-FIX-MUST-NOT-HIJACK",
        "receipt_type": "FIX",
        "outcome": {"result": "PASS", "resulting_state": {
            "current_phase": "AUTH3-REPLIED",
        }},
        "extensions": {"observation": observation(
            "2026-09-03T10:00:00Z", "ordinary-fix", target="goal")},
    })
    gateway.submit_engineering_receipt(ordinary)

    after_ordinary = restore_engineering_context(
        gateway, "project:sandbox-alpha")
    assert after_ordinary["current_context"]["projection"]["active_goal"][
        "value"] == main_goal


def test_manual_mode_retains_routine_receipt_confirmation_boundary(receipt_world):
    gateway = OrchestratorGateway(
        canonical_root_dir=str(receipt_world["root"]),
        run_dir_path=str(receipt_world["run"]),
        readmodel_dir_path=str(receipt_world["readmodel"]),
        delegation_mode="MANUAL")
    receipt = make_receipt(gateway)
    receipt["task_id"] = "MANUAL-ROLLBACK"
    before = journal_bytes(receipt_world["root"])

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "REVIEW_REQUIRED"
    assert result["candidate_status"] == "READY_FOR_REVIEW"
    assert result["approval_policy"]["decision"] == "REQUIRE_CONFIRMATION"
    assert journal_bytes(receipt_world["root"]) == before


def test_live_candidate_review_lifecycle_updates_projection_and_exact_lookup(
        receipt_world):
    gateway = OrchestratorGateway(
        canonical_root_dir=str(receipt_world["root"]),
        run_dir_path=str(receipt_world["run"]),
        readmodel_dir_path=str(receipt_world["readmodel"]),
        delegation_mode="MANUAL")
    receipt = make_receipt(gateway)
    receipt.update({
        "goal_id": "GOAL-REVIEW-LIFECYCLE",
        "task_id": "REVIEW-LIFECYCLE",
        "next_actions": [{
            "action": "HUMAN_REVIEW_CANDIDATE",
            "authority": "HUMAN_REQUIRED",
        }],
        "unresolved": [],
    })

    submitted = gateway.submit_engineering_receipt(receipt)
    assert submitted["candidate_status"] == "READY_FOR_REVIEW"
    receipt_id = submitted["receipt_id"]
    candidate_id = submitted["candidate_id"]

    pending_projection = project_from_gateway(
        gateway, recall={}, project_id="project:sandbox-alpha",
        canonical_revision=gateway.project_context(
            "project:sandbox-alpha")["canonical_revision"])["projection"]
    assert pending_projection["next_action"]["status"] == "AVAILABLE"
    assert pending_projection["next_action"]["source"]["candidate_id"] == \
        candidate_id
    pending_binding = gateway.inspect(
        kind="receipt_candidate", project_id="project:sandbox-alpha",
        identifier=receipt_id)["result"]
    assert pending_binding == {
        "receipt_id": receipt_id,
        "candidate_id": candidate_id,
        "candidate_status": "READY_FOR_REVIEW",
        "checkpoint_id": None,
        "canonical_revision": None,
    }

    candidate = gateway.write_loop.store.get(candidate_id)
    approved = gateway.write_loop.approve(
        candidate_id,
        candidate_digest_confirm=candidate["candidate_digest"],
        review_packet_digest_confirm=candidate["review_packet_digest"],
        approved_by="TEST_EXACT_BINDING")
    assert approved["status"] == "APPROVED"

    approved_projection = project_from_gateway(
        gateway, recall={}, project_id="project:sandbox-alpha",
        canonical_revision=approved["canonical_refs"][
            "canonical_revision"])["projection"]
    assert approved_projection["active_goal"]["value"] == \
        "GOAL-REVIEW-LIFECYCLE"
    assert approved_projection["next_action"]["status"] == "SUPERSEDED"
    assert approved_projection["next_action"]["source"]["candidate_id"] == \
        candidate_id
    approved_binding = gateway.inspect(
        kind="receipt_candidate", project_id="project:sandbox-alpha",
        identifier=receipt_id)["result"]
    refs = approved["canonical_refs"]
    assert approved_binding == {
        "receipt_id": receipt_id,
        "candidate_id": candidate_id,
        "candidate_status": "APPROVED",
        "checkpoint_id": refs["checkpoint_id"],
        "canonical_revision": refs["canonical_revision"],
    }


def test_read_only_blocker_is_saved_as_incident_without_git_or_closure(receipt_world):
    gateway = receipt_world["gateway"]
    value = make_receipt(gateway)
    value["task_id"] = "READONLY-BLOCKER"
    value["actor"] = "DEEPSEEK"
    value["actor_role"] = "READ_ONLY_REVIEWER"
    value["receipt_type"] = "READ_ONLY_REVIEW"
    value["outcome"] = {"result": "BLOCKED",
                        "resulting_state": {"status": "BLOCKED"}}
    value["facts"] = []
    value["unresolved"] = [{"blocker": "independent evidence gap"}]
    result = gateway.submit_engineering_receipt(value, transport="CLI")
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    assert result["ingestion_status"] == "ACCEPTED"
    assert result["canonical_effect"] == "CANONICAL_COMMITTED"
    assert candidate["status"] == "APPROVED"
    assert candidate["candidate_type"] == "INCIDENT"
    assert value["git"] == {"before": None, "after": None}


def test_git_machine_conflict_is_explicit_and_precedes_candidate_write(
        receipt_world, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "receipt@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name",
                    "Receipt Test"], check=True)
    (repo / "evidence.txt").write_text("machine fact", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "evidence.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"],
                   check=True)
    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {"project:sandbox-alpha": {
            "title": "Sandbox Alpha", "directories": [str(repo)]}},
    }
    (receipt_world["run"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")
    receipt = make_receipt(receipt_world["gateway"])
    receipt["git"] = {"before": None, "after": {"head": "0" * 40}}
    result = receipt_world["gateway"].submit_engineering_receipt(receipt)
    assert result["ingestion_status"] == "CONFLICT"
    assert result["reason_code"] == "GIT_EVIDENCE_CONFLICT"
    assert result["git_verification"]["reason_code"] == "GIT_HEAD_MISMATCH"
    assert receipt_world["gateway"].write_loop.store.all() == []


def test_gateway_independently_verifies_selected_worktree_and_rejects_switch(
        receipt_world, tmp_path):
    repo = tmp_path / "registered-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "receipt@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name",
                    "Receipt Test"], check=True)
    (repo / "evidence.txt").write_text("machine fact", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "evidence.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"],
                   check=True)
    selected = tmp_path / "selected"
    switched = tmp_path / "switched"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "selected",
         str(selected), "HEAD"], check=True)
    subprocess.run(
        ["git", "-C", str(selected), "commit", "--allow-empty", "-q", "-m",
         "selected head"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "switched",
         str(switched), "HEAD"], check=True)
    subprocess.run(
        ["git", "-C", str(switched), "commit", "--allow-empty", "-q", "-m",
         "switched head"], check=True)
    selected_head = subprocess.run(
        ["git", "-C", str(selected), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()
    switched_head = subprocess.run(
        ["git", "-C", str(switched), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()
    assert selected_head != switched_head
    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {"project:sandbox-alpha": {
            "title": "Sandbox Alpha", "directories": [str(repo)]}},
    }
    (receipt_world["run"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")
    gateway = receipt_world["gateway"]

    receipt = make_receipt(gateway)
    receipt["task_id"] = "SELECTED-WORKTREE-VERIFIED"
    receipt["git"] = {"before": None, "after": {"head": selected_head}}
    accepted = gateway.submit_engineering_receipt(
        receipt, working_dir=str(selected))
    assert accepted["ingestion_status"] == "ACCEPTED"
    assert accepted["git_verification"] == {
        "status": "VERIFIED", "machine_checked": True,
        "head": selected_head.lower(),
    }

    switched_receipt = make_receipt(gateway)
    switched_receipt["task_id"] = "SELECTED-WORKTREE-SWITCH-ATTACK"
    switched_receipt["git"] = {
        "before": None, "after": {"head": selected_head}}
    before_candidates = len(gateway.write_loop.store.all())
    switched_result = gateway.submit_engineering_receipt(
        switched_receipt, working_dir=str(switched))
    assert switched_result["ingestion_status"] == "CONFLICT"
    assert switched_result["git_verification"]["reason_code"] == \
        "GIT_HEAD_MISMATCH"
    assert switched_result["git_verification"]["actual_head"] == \
        switched_head.lower()
    assert len(gateway.write_loop.store.all()) == before_candidates

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    subprocess.run(["git", "init", "-q", str(foreign)], check=True)
    foreign_receipt = make_receipt(gateway)
    foreign_receipt["task_id"] = "SELECTED-WORKTREE-FOREIGN-ATTACK"
    foreign_receipt["git"] = {
        "before": None, "after": {"head": selected_head}}
    foreign_result = gateway.submit_engineering_receipt(
        foreign_receipt, working_dir=str(foreign))
    assert foreign_result["ingestion_status"] == "CONFLICT"
    assert foreign_result["git_verification"] == {
        "status": "CONFLICT", "machine_checked": False,
        "reason_code": "PROJECT_WORKTREE_INVALID",
    }
    assert len(gateway.write_loop.store.all()) == before_candidates


def test_historical_git_evidence_without_submission_guard_is_recorded(
        receipt_world, tmp_path):
    repo = tmp_path / "historical-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "receipt@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name",
                    "Receipt Test"], check=True)
    evidence_path = repo / "evidence.txt"
    evidence_path.write_text("historical fact", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "evidence.txt"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                    "historical evidence"], check=True)
    historical_head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()
    evidence_path.write_text("current state", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "evidence.txt"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                    "current head"], check=True)
    current_head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
        capture_output=True, text=True).stdout.strip()
    assert historical_head != current_head

    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {"project:sandbox-alpha": {
            "title": "Sandbox Alpha", "directories": [str(repo)]}},
    }
    (receipt_world["run"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")
    receipt = make_receipt(receipt_world["gateway"])
    receipt["task_id"] = "HISTORICAL-GIT-EVIDENCE"
    receipt["evidence"] = [{
        "source_type": "GIT_COMMIT",
        "commit": historical_head,
        "source_ref": "evidence.txt",
    }]
    receipt["git"] = {"before": None, "after": None}

    result = receipt_world["gateway"].submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["git_verification"]["status"] == "NOT_APPLICABLE"
    assert result["git_verification"].get("reason_code") \
        != "GIT_HEAD_MISMATCH"
    assert result["candidate_status"] == "APPROVED"


def test_git_evidence_gap_is_visible_in_candidate_and_review_packet(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "GIT-EVIDENCE-GAP"
    receipt["git"] = {"before": None, "after": {"head": "a" * 40}}

    result = gateway.submit_engineering_receipt(receipt)
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    review = json.dumps(candidate["review_packet"], sort_keys=True)
    assert result["ingestion_status"] == "REVIEW_REQUIRED"
    assert result["git_verification"] == {
        "status": "EVIDENCE_GAP",
        "machine_checked": False,
        "reason_code": "PROJECT_GIT_ROOT_NOT_UNIQUE",
    }
    assert "git_verification_status=EVIDENCE_GAP" in candidate["claim"]
    assert "git_verification_reason=PROJECT_GIT_ROOT_NOT_UNIQUE" in candidate["claim"]
    assert "git_verification_status=EVIDENCE_GAP" in review
    assert "git_verification_reason=PROJECT_GIT_ROOT_NOT_UNIQUE" in review
    assert candidate["status"] == "READY_FOR_REVIEW"
    assert result["approval_policy"]["evidence_complete"] is False
    assert result["approval_policy"]["decision"] == "REQUIRE_CONFIRMATION"


def test_git_not_applicable_remains_explicit_and_can_be_recorded(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "NO-GIT-DESIGN"
    receipt["actor"] = "CODEX"
    receipt["actor_role"] = "DESIGNER"
    receipt["receipt_type"] = "ARCHITECTURE_DESIGN"
    receipt["decisions"] = [{"decision": "No Git evidence is applicable"}]

    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    assert result["ingestion_status"] == "ACCEPTED"
    assert result["git_verification"]["status"] == "NOT_APPLICABLE"
    assert "git_verification_status=NOT_APPLICABLE" in candidate["claim"]


def test_secret_rejection_has_zero_candidate_and_zero_canary_bytes(receipt_world):
    receipt = make_receipt(receipt_world["gateway"])
    canary = "sk-abcdefghijklmnopqrstuvwxyz123456"
    receipt["facts"] = [{"credential": canary}]
    result = receipt_world["gateway"].submit_engineering_receipt(receipt)
    assert result["ingestion_status"] == "REJECTED"
    assert result["reason_code"] == "SECRET_BLOCKED"
    assert result["diagnostic"]["field_path"].startswith("$")
    assert result["diagnostic"]["rule_id"].startswith(
        "HIGH_RISK_SECRET_PATTERNS[")
    serialized_result = json.dumps(result, ensure_ascii=False)
    assert canary not in serialized_result
    assert canary[3:18] not in serialized_result
    assert "credential" not in serialized_result.casefold()
    assert result["audit_receipt"]["phase"] == "OUTCOME"
    assert result["audit_receipt"]["audit_pending"] is False
    audit_rows = receipt_world["gateway"].audit.recent()
    assert [row["metadata"]["audit_phase"] for row in audit_rows] == [
        "INTENT", "OUTCOME",
    ]
    assert audit_rows[-1]["result"]["reason_code"] == "SECRET_BLOCKED"
    assert receipt_world["gateway"].write_loop.store.all() == []
    for root in (receipt_world["root"], receipt_world["run"]):
        for path in Path(root).rglob("*"):
            if path.is_file():
                assert canary.encode("utf-8") not in path.read_bytes()


def test_derived_windows_cli_representation_reaches_machine_commit(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "DERIVED-WINDOWS-CLI"
    receipt["verification"] = [{
        "command": (
            r".\.venv\Scripts\python.exe .\console\emh.py validate-receipt "
            r"--file .\docs\receipts\draft.json"),
        "result": "PASS",
    }]
    before = journal_bytes(receipt_world["root"])

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["candidate_status"] == "APPROVED"
    assert result["reason_code"] == "MACHINE_CONTRACT_COMMITTED"
    assert result["canonical_effect"] == "CANONICAL_COMMITTED"
    assert len(gateway.write_loop.store.all()) == 1
    assert journal_bytes(receipt_world["root"]) != before
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    entry = readmodel_memory_entry(
        receipt_world["readmodel"], candidate["canonical_refs"]["memory_id"])
    assert entry["publish_status"] == "EMITTED"


def test_quoted_full_receipt_claim_survives_nested_json_projection(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "QUOTED-FULL-READMODEL"
    receipt["facts"] = [{
        "fact": 'Hosted emh_write_contract(section="FULL") returned OK.',
    }]

    result = gateway.submit_engineering_receipt(receipt)

    assert result["ingestion_status"] == "ACCEPTED"
    assert result["canonical_effect"] == "CANONICAL_COMMITTED"
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    entry = readmodel_memory_entry(
        receipt_world["readmodel"], candidate["canonical_refs"]["memory_id"])
    assert entry["publish_status"] == "EMITTED"
    assert r'\"FULL\"' in entry["fields"]["claim"]


def test_unexpected_exception_after_intent_has_outcome_and_reraises(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "UNEXPECTED-AFTER-INTENT"
    before = journal_bytes(receipt_world["root"])
    private_message = "sk-unexpectedexceptioncanary123456"

    def fail_unexpectedly(*args, **kwargs):
        raise RuntimeError(private_message)

    monkeypatch.setattr(
        gateway.write_loop, "intake_agent_report", fail_unexpectedly)
    with pytest.raises(RuntimeError, match=private_message):
        gateway.submit_engineering_receipt(receipt)

    audit_rows = gateway.audit.recent()
    assert [row["metadata"]["audit_phase"] for row in audit_rows] == [
        "INTENT", "OUTCOME",
    ]
    outcome = audit_rows[-1]["result"]
    assert outcome["reason_code"] == "UNEXPECTED_GATEWAY_EXCEPTION"
    assert outcome["exception_class"] == "RuntimeError"
    assert outcome["candidate_created"] is False
    assert outcome["candidate_id"] is None
    assert outcome["canonical_effect"] == "NONE"
    assert gateway.write_loop.store.all() == []
    assert journal_bytes(receipt_world["root"]) == before
    for root in (receipt_world["root"], receipt_world["run"]):
        for path in Path(root).rglob("*"):
            if path.is_file():
                assert private_message.encode("utf-8") not in path.read_bytes()


def test_audit_outcome_failure_does_not_mask_primary_exception(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "AUDIT-OUTCOME-FAILURE"

    def fail_primary(*args, **kwargs):
        raise RuntimeError("primary operation failure")

    def fail_audit(*args, **kwargs):
        raise OSError("audit append failure")

    monkeypatch.setattr(gateway.write_loop, "intake_agent_report", fail_primary)
    monkeypatch.setattr(gateway.audit, "outcome", fail_audit)

    with pytest.raises(RuntimeError, match="primary operation failure"):
        gateway.submit_engineering_receipt(receipt)

    assert [row["metadata"]["audit_phase"]
            for row in gateway.audit.recent()] == ["INTENT"]
    assert gateway.write_loop.store.all() == []


def test_transport_retry_is_separate_and_same_receipt_can_resume(
        receipt_world, monkeypatch):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    real = gateway.write_loop.intake_agent_report
    calls = {"count": 0}

    def fail_once(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("temporary carrier failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(gateway.write_loop, "intake_agent_report", fail_once)
    first = gateway.submit_engineering_receipt(receipt)
    second = gateway.submit_engineering_receipt(receipt)
    assert first["transport_status"] == "RETRYABLE_ERROR"
    assert first["ingestion_status"] is None
    assert second["transport_status"] == "OK"
    assert second["ingestion_status"] == "ACCEPTED"


def test_handoff_is_pointer_only_and_not_a_current_source(receipt_world):
    gateway = receipt_world["gateway"]
    before = gateway.recall(query="sandbox alpha", project_id="project:sandbox-alpha")
    body = gateway.submit_engineering_receipt(make_receipt(gateway))
    snapshot = body["handoff_snapshot"]
    assert snapshot["authority"] == "NAVIGATION_ONLY"
    assert snapshot["canonical_source"] is False
    assert snapshot["current_projection_source"] is False
    assert "bounded receipt fact" not in json.dumps(snapshot)
    after = gateway.recall(
        query="bounded receipt fact", project_id="project:sandbox-alpha",
        intent="HISTORY", include_history=True)
    assert before["canonical_revision"] != after["canonical_revision"]
    assert any("bounded receipt fact" in (item.get("claim") or "")
               for item in after["result"]["included"]["memories"])
    inspected = gateway.inspect(
        kind="handoff_snapshots", project_id="project:sandbox-alpha")
    assert inspected["result"][0]["snapshot_id"] == snapshot["snapshot_id"]


def test_handoff_replay_does_not_overwrite_existing_snapshot(receipt_world):
    gateway = receipt_world["gateway"]
    receipt = make_receipt(gateway)
    receipt["task_id"] = "EXISTING-HANDOFF"
    first = gateway.submit_engineering_receipt(receipt)
    snapshot_id = first["handoff_snapshot"]["snapshot_id"]
    path = receipt_world["run"] / "handoff-snapshots" / (snapshot_id + ".json")
    existing = json.loads(path.read_text(encoding="utf-8"))
    existing["current_revision_ref"] = "journal:older-compatible-revision"
    existing["canonical_effect"] = "NONE_PENDING_HUMAN_REVIEW"
    path.write_text(json.dumps(existing, sort_keys=True), encoding="utf-8")
    before = path.read_bytes()

    replayed = gateway.submit_engineering_receipt(receipt)
    assert replayed["idempotent_replay"] is True
    assert replayed["handoff_snapshot"] == existing
    assert path.read_bytes() == before


def test_cli_uses_the_same_internal_receipt_gateway(
        receipt_world, tmp_path, monkeypatch, capsys):
    from console.emh import main

    receipt = make_receipt(receipt_world["gateway"])
    receipt["task_id"] = "CLI-SUBMIT"
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(receipt_world["root"]))
    monkeypatch.setenv("EMH_RUN_DIR", str(receipt_world["run"]))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(receipt_world["readmodel"]))
    assert main(["submit-receipt", "--file", str(path)]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["transport_status"] == "OK"
    assert body["ingestion_status"] == "ACCEPTED"


def test_cli_global_governance_option_stops_at_human_review(
        receipt_world, tmp_path, monkeypatch, capsys):
    from console.emh import main

    receipt = make_receipt(receipt_world["gateway"])
    receipt["task_id"] = "CLI-GLOBAL-SUBMIT"
    path = tmp_path / "global-receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(receipt_world["root"]))
    monkeypatch.setenv("EMH_RUN_DIR", str(receipt_world["run"]))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(receipt_world["readmodel"]))

    assert main([
        "submit-receipt", "--file", str(path),
        "--submission-scope", "GLOBAL_GOVERNANCE",
    ]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ingestion_status"] == "REVIEW_REQUIRED"
    assert body["room_resolved"] == receipt_world["world"]["ids"]["global_room"]
    assert body["approved_by"] is None


def test_health_aggregates_legacy_and_live_ingestion_roots(tmp_path):
    legacy = {
        "ingestion_id": "ING-LEGACY", "status": "ROOM_ADMISSION_DENIED",
        "envelope": {"requested_room_id": "ROOM-A"},
        "audit": {"attempted_at": "2026-01-01T00:00:00Z"},
        "errors": ["legacy"],
    }
    live = {
        "ingestion_id": "ING-LIVE", "status": "SECRET_BLOCKED",
        "envelope": {"requested_room_id": "ROOM-A"},
        "audit": {"attempted_at": "2026-01-02T00:00:00Z"},
        "errors": ["live"],
    }
    write_receipt(str(tmp_path), "ING-LEGACY", legacy)
    write_receipt(str(tmp_path / "ingestion"), "ING-LIVE", live)
    counts, latest = ingestion_audit(str(tmp_path), allowed_room_ids={"ROOM-A"})
    assert counts == {"ROOM_ADMISSION_DENIED": 1, "SECRET_BLOCKED": 1}
    assert latest["ingestion_id"] == "ING-LIVE"


def test_post_fts_room_check_populates_wrong_project(receipt_world, monkeypatch):
    engine = RecallEngine(str(receipt_world["root"]))
    closed_id = receipt_world["world"]["ids"]["mem_cl"]

    def injected(canon, req, scope_rooms):
        entity = canon.get_entity(closed_id)
        return {"candidates": {closed_id: {
            "candidate": {"entity_id": closed_id, "entity_type": "MEMORY",
                          "score": 0.0, "rank": 1, "excerpt": "forged"},
            "entity": entity, "bucket": "memories"}}, "index_state": None}

    monkeypatch.setattr(engine, "_l2_relevant", injected)
    pack = engine.recall({"query": "sandbox alpha",
                          "project_id": "project:sandbox-alpha",
                          "intent": "HISTORY", "include_history": True})
    assert [item["entity_id"] for item in
            pack["excluded"]["wrong_project"]["items"]] \
        == [closed_id]
    assert all(item["entity_id"] != closed_id
               for item in pack["included"]["memories"])


def test_exactly_one_active_room_fails_closed():
    canon = CanonicalSession("unused")
    canon.project_rooms = lambda _project: [
        {"room_id": "ROOM-A", "status": "ACTIVE", "default_detail_search": True},
        {"room_id": "ROOM-B", "status": "ACTIVE", "default_detail_search": True},
    ]
    with pytest.raises(ProjectRoomBindingError):
        canon.active_project_room("project:ambiguous")


def test_receipt_gateway_contains_no_direct_journal_writer():
    source = (Path(__file__).resolve().parents[2] / "console" / "console_runtime" /
              "receipt_gateway.py").read_text(encoding="utf-8")
    assert "append_event(" not in source
    assert "create_checkpoint(" not in source
