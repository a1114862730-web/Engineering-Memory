"""Real isolated Receipt/Canonical transactions; only OS rollout facts are synthetic.

Never touches live roots. No mocked approval, ingestion, writer or finalization.
"""
import copy
import hashlib
import json
import sys
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "console"), str(ROOT / "tests" / "runtime")]
from console_runtime import installation as install
from console_runtime import rollout_finalization as completion
from console_runtime.canonical import CanonicalSession
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_schema import normalize_receipt
from runtime.jcs import canonical_json
from runtime.fts5_discovery import Fts5DiscoveryIndex
from test_receipt_gateway import make_receipt
from test_installation_consistency import _m7_rollout_control, plant, m7_phase
from readmodel_fixture_world import build_world


@pytest.fixture
def world(tmp_path, monkeypatch):
    manager, path, _, proposal, _, _ = _m7_rollout_control(tmp_path, monkeypatch)
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["current"] = copy.deepcopy(record["pending"]["target"])
    # OS/task/boot facts only. Admission and every success mutation below use
    # product commands and the sole control writer.
    for selection in (record["guard"]["controller"], record["current"], record["pending"]["target"]):
        selection["task_identity"] = record["pending"]["retirement"]["task_target"]
    record["pending"]["stage"] = "waiting_g3"
    record["pending"]["retirement"]["boot_after"] = "boot-before"
    record["guard"]["mode"] = "V2_WRITABLE"
    plant(manager, record)
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "RUNNING"})
    roots = install._roots(record["current"])
    canonical = roots.data_root / "canonical-main"
    seed = build_world(canonical)
    seed["eng"].close(); seed["proj"].close()
    fts = Fts5DiscoveryIndex(str(canonical)); fts.rebuild(); fts.close()
    gateway = OrchestratorGateway(canonical_root_dir=str(canonical),
        run_dir_path=str(roots.runtime_root), readmodel_dir_path=str(tmp_path / "readmodel"),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    # Generation ingress already has separate exact-carrier suites. Here the
    # synthetic carrier is authorized ONLY as an OS fixture, not as success evidence.
    monkeypatch.setattr(install.Installation, "production_generation_status", lambda self, record=None: {"status": "CONVERGED"})
    monkeypatch.setattr(install.windows, "Scheduler", lambda: object())
    monkeypatch.setattr(install.generations, "runtime_contract", lambda root: {})
    monkeypatch.setattr(install.generations, "classify_local_cli_ingress", lambda **kw: {"production_write_ingress_allowed": True})
    receipt = make_receipt(gateway, task_id="FIRST-EXACT")
    normalized, _ = normalize_receipt(receipt)
    fingerprint = hashlib.sha256(canonical_json(normalized).encode()).hexdigest()
    m7_phase(manager, "admit-first-write", request_fingerprint=fingerprint)
    return manager, path, gateway, receipt, canonical


def submit_first(world):
    manager, path, gateway, receipt, canonical = world
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    record = manager.read()
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    return result, dict(operation_id=record["pending"]["id"],
        expected_revision=record["guard"]["revision"],
        expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))


def exact(gateway, result, canonical):
    candidate = gateway.write_loop.store.get(result["candidate_id"])
    assert candidate["status"] == "APPROVED"
    assert candidate["canonical_refs"]["canonical_revision"] == result["canonical_revision"]
    with CanonicalSession(str(canonical)) as session:
        assert session.get_entity(candidate["canonical_refs"]["memory_id"])
        assert any("journal:" + cp["checkpoint_digest"] == result["canonical_revision"]
                   for cp in session.engine.checkpoints.all_checkpoints)


def test_real_continuous_write_and_replay(world):
    manager, path, gateway, receipt, canonical = world
    first, args = submit_first(world)
    denied = gateway.submit_engineering_receipt(make_receipt(gateway, task_id="BEFORE-FINALIZE"), transport="CLI")
    assert denied["ingestion_status"] == "REJECTED"
    result = manager.finalize_rollout(**args)
    assert result["status"] == "ROLLOUT_FINALIZED"
    exact(gateway, first, canonical)
    results = []
    for n in range(2):
        result = gateway.submit_engineering_receipt(make_receipt(gateway,
            task_id="FOLLOWUP-%d" % n, facts=[{"fact": "distinct followup fact %d" % n}]), transport="CLI")
        assert result["ingestion_status"] == "ACCEPTED", result
        exact(gateway, result, canonical)
        results.append(result)
    assert len({r["receipt_id"] for r in results}) == 2
    assert len({r["candidate_id"] for r in results}) == 2
    before = (manager.root / install.RECORD).read_bytes()
    assert manager.finalize_rollout(**args)["status"] == "ALREADY_FINALIZED"
    assert (manager.root / install.RECORD).read_bytes() == before
    manager.block_writes()
    blocked = (manager.root / install.RECORD).read_bytes()
    replay = manager.finalize_rollout(**args)
    assert replay["current_write_mode"] == "WRITE_BLOCKED"
    assert (manager.root / install.RECORD).read_bytes() == blocked
    denied = gateway.submit_engineering_receipt(make_receipt(gateway, task_id="AFTER-CONTAIN"), transport="CLI")
    assert denied["ingestion_status"] == "REJECTED"


@pytest.mark.parametrize("attack", ["operation", "revision", "digest", "boot", "runtime", "generation", "candidate", "checkpoint"])
def test_refuse_wrong_success_evidence(world, monkeypatch, attack):
    manager, path, gateway, receipt, canonical = world
    first, args = submit_first(world)
    if attack == "operation": args["operation_id"] = "0" * 32
    elif attack == "revision": args["expected_revision"] += 1
    elif attack == "digest": args["expected_control_sha256"] = "0" * 64
    elif attack == "boot": monkeypatch.setattr(install.windows, "boot_identity", lambda: "different-boot")
    elif attack == "runtime": monkeypatch.setattr(manager, "observe_v2", lambda r: {"status": "OWNERSHIP_CONFLICT"})
    elif attack == "generation": monkeypatch.setattr(manager, "production_generation_status", lambda r: {"status": "NOT_READY"})
    elif attack == "candidate":
        # Corrupt durable Candidate bytes; reader must refuse, never trust a status.
        path.write_bytes(path.read_bytes().replace(b'APPROVED', b'REJECTED'))
    else:
        refs = gateway.write_loop.store.get(first["candidate_id"])["canonical_refs"]
        target = canonical / "checkpoints" / ("checkpoint-%s.json" % refs["checkpoint_id"])
        target.write_bytes(target.read_bytes().replace(refs["checkpoint_id"].encode(), b"CHK-INVALID"))
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(Exception): manager.finalize_rollout(**args)
    assert (manager.root / install.RECORD).read_bytes() == before


def test_active_request_lease_refuses_finalize(world):
    manager, *_ = world
    _, args = submit_first(world)
    with completion.lifetime(manager):
        with pytest.raises(install.InstallationError, match="FIRST_WRITE_ATTEMPT_ALREADY_BOUND"):
            manager.finalize_rollout(**args)
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


@pytest.mark.parametrize("where", ["before", "after"])
def test_commit_interruption_and_exact_recovery(world, monkeypatch, where):
    manager, *_ = world
    _, args = submit_first(world)
    original = manager.save
    def interrupted(*a, **kw):
        if kw.get("intent") != install.WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE:
            return original(*a, **kw)
        if where == "after": original(*a, **kw)
        raise RuntimeError("simulated process interruption")
    monkeypatch.setattr(manager, "save", interrupted)
    with pytest.raises(RuntimeError): manager.finalize_rollout(**args)
    assert manager.read()["guard"]["mode"] == ("WRITE_BLOCKED" if where == "before" else "V2_WRITABLE")
    monkeypatch.setattr(manager, "save", original)
    assert manager.finalize_rollout(**args)["status"] == ("ROLLOUT_FINALIZED" if where == "before" else "ALREADY_FINALIZED")


def test_real_process_restart_preserves_continuous_write(world, tmp_path):
    manager, path, gateway, receipt, canonical = world
    card = {"source_root": str(ROOT), "control_root": str(manager.root),
            "readmodel": str(tmp_path / "readmodel"), "receipt": receipt, "mode": "full"}
    file = tmp_path / "worker-card.json"
    worker = Path(__file__).with_name("rollout_finalization_worker.py")
    outputs = []
    for mode in ("full", "restart"):
        card["mode"] = mode
        file.write_text(json.dumps(card), encoding="utf-8")
        run = subprocess.run([sys.executable, "-I", "-B", str(worker), str(file)],
            capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stderr
        outputs.append(json.loads(run.stdout))
    assert outputs[0]["pid"] != outputs[1]["pid"]
    assert outputs[0]["normal"][0]["receipt"] != outputs[1]["restart_write"]["receipt"]
    assert manager.read()["guard"]["mode"] == "V2_WRITABLE"


def test_delayed_finally_cannot_overlap_success(world, monkeypatch):
    manager, path, gateway, receipt, canonical = world
    entered, release = threading.Event(), threading.Event()
    original = install.Installation.block_writes
    def delayed(self, **kwargs):
        entered.set()
        if not release.wait(10): raise RuntimeError("deterministic test barrier timed out")
        return original(self, **kwargs)
    monkeypatch.setattr(install.Installation, "block_writes", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(gateway.submit_engineering_receipt, receipt, transport="CLI")
        try:
            assert entered.wait(10)
            record = manager.read()
            args = dict(operation_id=record["pending"]["id"], expected_revision=record["guard"]["revision"],
                expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))
            with pytest.raises(install.InstallationError, match="FIRST_WRITE_ATTEMPT_ALREADY_BOUND"):
                manager.finalize_rollout(**args)
        finally:
            release.set()
        assert future.result(timeout=15)["ingestion_status"] == "ACCEPTED"
    record = manager.read()
    args.update(expected_revision=record["guard"]["revision"],
                expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))
    assert manager.finalize_rollout(**args)["status"] == "ROLLOUT_FINALIZED"
    assert manager.read()["guard"]["mode"] == "V2_WRITABLE"


def test_competing_completion_has_one_effect(world):
    manager, *_ = world
    _, args = submit_first(world)
    barrier = threading.Barrier(2)
    def finish():
        barrier.wait(timeout=10)
        try: return manager.finalize_rollout(**args)["status"]
        except install.InstallationError as exc: return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(finish) for _ in range(2)]
        results = [f.result(timeout=15) for f in futures]
    assert results.count("ROLLOUT_FINALIZED") == 1
    assert set(results) <= {"ROLLOUT_FINALIZED", "FIRST_WRITE_ATTEMPT_ALREADY_BOUND", "ALREADY_FINALIZED"}
    assert manager.read()["guard"]["revision"] == args["expected_revision"] + 1
    assert manager.finalize_rollout(**args)["status"] == "ALREADY_FINALIZED"


def test_cli_routes_exact_completion(world, monkeypatch, capsys):
    manager, *_ = world
    _, args = submit_first(world)
    monkeypatch.setattr(install, "Installation", lambda root: manager)
    code = install.main(["finalize-rollout", "--control-root", str(manager.root),
        "--operation-id", args["operation_id"], "--expected-revision", str(args["expected_revision"]),
        "--expected-control-sha256", args["expected_control_sha256"]])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ROLLOUT_FINALIZED"


def test_legacy_intents_cannot_forge_completion_or_clear_fence(world):
    manager, *_ = world
    _, args = submit_first(world)
    before = manager.read()
    proof = manager.finalize_rollout(**args)["completion"]
    # Fixture copy of the valid source, to attack the pure policy; no persistence.
    proposed = copy.deepcopy(before)
    proposed["pending"] = None
    proposed["guard"]["mode"] = "V2_WRITABLE"
    proposed["guard"]["revision"] += 1
    proposed["rollout_completion"] = proof
    for intent in install.RUNTIME_WRITE_INTENTS:
        if intent == install.WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE: continue
        with pytest.raises(install.InstallationError):
            install.authorize_control_write(intent, before, proposed)


def test_first_request_failure_does_not_create_exit(world, monkeypatch):
    manager, path, gateway, receipt, canonical = world
    def failed(*a, **kw): raise RuntimeError("first request did not commit")
    monkeypatch.setattr(gateway.write_loop, "intake_agent_report", failed)
    with pytest.raises(RuntimeError): gateway.submit_engineering_receipt(receipt, transport="CLI")
    record = manager.read()
    args = dict(operation_id=record["pending"]["id"], expected_revision=record["guard"]["revision"],
                expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))
    with pytest.raises(install.InstallationError, match="CANONICAL_REQUIRED"):
        manager.finalize_rollout(**args)
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


def test_preflight_is_not_mutation_permission_and_wrong_generation_denied(world, monkeypatch):
    manager, path, gateway, receipt, canonical = world
    with pytest.raises(install.InstallationError, match="PRODUCTION_WRITE_BLOCKED"):
        install.candidate_mutation_context(path)
    monkeypatch.setattr(install.generations, "classify_local_cli_ingress", lambda **kw: {
        "production_write_ingress_allowed": False, "reason_code": "EXACT_GENERATION_REQUIRED"})
    before = (manager.root / install.RECORD).read_bytes()
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["reason_code"] == "EXACT_GENERATION_REQUIRED"
    assert path.read_bytes() == b""
    assert (manager.root / install.RECORD).read_bytes() == before


def test_pending_human_approval_cannot_finalize(world):
    manager, path, gateway, receipt, canonical = world
    gateway.policy.delegation_mode = "MANUAL"
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "REVIEW_REQUIRED"
    assert result["candidate_status"] == "READY_FOR_REVIEW"
    record = manager.read()
    with pytest.raises(install.InstallationError, match="CANONICAL_REQUIRED"):
        manager.finalize_rollout(operation_id=record["pending"]["id"], expected_revision=record["guard"]["revision"],
            expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


def test_lost_success_response_uses_durable_first_effect(world, monkeypatch):
    manager, path, gateway, receipt, canonical = world
    original = gateway.receipts._stamp_identity
    def lost(body, *a, **kw):
        if body.get("reason_code") == "MACHINE_CONTRACT_COMMITTED": raise TimeoutError("response lost")
        return original(body, *a, **kw)
    monkeypatch.setattr(gateway.receipts, "_stamp_identity", lost)
    lost_result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert lost_result["ingestion_status"] is None
    assert lost_result["reason_code"] == "EMH_TEMPORARILY_UNAVAILABLE"
    assert lost_result["canonical_effect"] == "UNKNOWN_REQUIRES_RECONCILIATION"
    record = manager.read()
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    result = manager.finalize_rollout(operation_id=record["pending"]["id"], expected_revision=record["guard"]["revision"],
        expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))
    assert result["status"] == "ROLLOUT_FINALIZED"


def test_same_bytes_different_store_identity_refused(world):
    manager, path, *_ = world
    _, args = submit_first(world)
    replacement = path.with_name("replacement.jsonl")
    replacement.write_bytes(path.read_bytes())
    os.replace(replacement, path)
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError, match="STORE_IDENTITY_CHANGED"):
        manager.finalize_rollout(**args)
    assert (manager.root / install.RECORD).read_bytes() == before


def test_inner_scope_cannot_bypass_lifetime(world):
    manager, path, *_ = world
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError, match="SCOPE_REQUIRED"):
        with install._gateway_attempt_scope(path, {}, "0" * 64, "invalid"):
            pytest.fail("unleased inner scope admitted")
    assert (manager.root / install.RECORD).read_bytes() == before


@pytest.mark.parametrize("where", ["before", "after"])
def test_process_death_releases_lock_and_recovers_exact_commit(world, tmp_path, where):
    manager, path, gateway, receipt, canonical = world
    card = {"source_root": str(ROOT), "control_root": str(manager.root),
        "readmodel": str(tmp_path / "readmodel"), "receipt": receipt, "mode": "crash-" + where}
    file = tmp_path / "crash-card.json"
    worker = Path(__file__).with_name("rollout_finalization_worker.py")
    file.write_text(json.dumps(card), encoding="utf-8")
    run = subprocess.run([sys.executable, "-I", "-B", str(worker), str(file)],
        capture_output=True, text=True, timeout=60)
    assert run.returncode == 97, run.stderr
    assert manager.read()["guard"]["mode"] == ("WRITE_BLOCKED" if where == "before" else "V2_WRITABLE")
    card["mode"] = "recover"
    file.write_text(json.dumps(card), encoding="utf-8")
    run = subprocess.run([sys.executable, "-I", "-B", str(worker), str(file)],
        capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["completion"]["status"] == ("ROLLOUT_FINALIZED" if where == "before" else "ALREADY_FINALIZED")
    assert result["restart_write"]["candidate"]
