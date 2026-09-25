"""Real isolated recovery evidence: verifier, disk CAS, and HIGH Candidate."""
import copy
import hashlib
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "console", ROOT / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime import artifact_verification as artifacts  # noqa: E402
from console_runtime import installation as install  # noqa: E402
from console_runtime import selected_artifact_recovery as recovery  # noqa: E402
from console_runtime import windows_installation as windows  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402
from console_runtime.receipt_schema import RECEIPT_VERSION  # noqa: E402
from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installation identity")


def _artifact(root):
    members = {
        "python.exe": b"private interpreter",
        "pythonw.exe": b"private windowed interpreter",
        "console/emh.py": b"management entry",
        "console/console_runtime/gateway_lifecycle.py": b"gateway member",
    }
    rows = []
    for name, raw in members.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        rows.append({"path": name, "size": len(raw),
                     "sha256": hashlib.sha256(raw).hexdigest()})
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
                "source": {"repository": "Engineering-Memory", "commit": "1" * 40,
                           "tree": "2" * 40}, "files": rows}
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (root / "runtime-manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def real_recovery(tmp_path, monkeypatch):
    # Only the host ACL and unavailable carrier/Gateway observations are isolated.
    # Installation, WriterLock, raw-byte CAS, scanner, verifier and WriteLoop are real.
    monkeypatch.setattr(windows, "assert_acl", lambda *_a, **_kw: None)
    monkeypatch.setattr(windows, "path_guard", lambda *_a, **_kw: nullcontext())
    control = tmp_path / "control"
    selected = control / "artifacts" / ("a" * 64)
    selected.mkdir(parents=True)
    manifest_sha = _artifact(selected)
    extra = selected / "console" / "__pycache__" / "emh.pyc"
    extra.parent.mkdir()
    extra.write_bytes(b"unlisted bytecode")
    data = tmp_path / "data"
    run = data / "console" / "run"
    run.mkdir(parents=True)
    canonical = data / "canonical-main"
    world = build_world(canonical, active_project_id="project:engineering-memory")
    world["eng"].close()
    world["proj"].close()
    fts = Fts5DiscoveryIndex(str(canonical))
    fts.rebuild()
    fts.close()
    selection = {
        "selection_id": "d" * 32,
        "artifact": {"archive_sha256": "a" * 64, "manifest_sha256": manifest_sha},
        "layout": "legacy",
        "roots": {"install_root": str(selected), "resource_root": str(selected),
                  "data_root": str(data), "runtime_root": str(run),
                  "config_root": str(run)},
        "task_name": "ISOLATED-RECOVERY-TEST", "task_identity": "e" * 64,
        "port": 19191, "delegation_mode": "MANUAL", "projection_restore": False,
        "release_order": 1, "locator_path": str(tmp_path / "locator.json"),
    }
    manager = install.Installation(control, scheduler=object())
    initial = {"version": install.VERSION, "owner_sid": windows.current_sid(),
               "current": selection, "pending": None, "release_floor": 1}
    with manager.locked():
        manager.save(initial, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    scan = recovery.scan_selected(manager, manager.read())
    carrier = {"archive_sha256": "b" * 64, "manifest_sha256": "c" * 64,
               "source_commit": "3" * 40, "source_tree": "4" * 40,
               "root_identity": {"volume": "4", "file_index": "5", "usn": "6"}}
    carrier["exact_artifact_identity"] = recovery.carrier_identity(carrier)
    gateway = {"pid": 1234, "creation_identity": "100", "task_identity": "task",
               "executable_sha256": "7" * 64, "incarnation": "incarnation"}
    monkeypatch.setattr(recovery, "qualify_carrier", lambda *_a, **_kw: carrier)
    monkeypatch.setattr(recovery, "gateway_binding", lambda *_a, **_kw: gateway)
    monkeypatch.setattr(recovery, "_authoritative_project_id",
                        lambda _selection, _plan: "project:engineering-memory")
    plan = {"schema": recovery.PLAN_SCHEMA,
            "control_sha256": artifacts.digest_file(control / "selection.json"),
            "selection_id": selection["selection_id"], "selected": scan["selected"],
            "carrier": carrier, "gateway": gateway, "extra_set": scan["extra_set"],
            "extra_set_digest": scan["extra_set_digest"],
            "legacy_evidence_digest": scan["legacy_evidence_digest"],
            "allowed_mutation": "UNLISTED_PYC_ONLY"}
    recovery.validate_plan(plan)
    return manager, plan, extra, selected


def _approve(manager, plan, actor, *, payload_override=None):
    loop = recovery._candidate_loop(manager.read()["current"])
    plan_sha = recovery.plan_digest(plan)
    payload = (recovery.canonical_bytes(recovery.approval_payload(plan, plan_sha))
               if payload_override is None else payload_override)
    candidate = loop.intake_agent_report(
        payload, agent_name="LOCAL_RECOVERY_CARRIER", report_id="real-" + actor,
        candidate_type="DECISION",
        claim=("Approve exact selected-artifact extra closure plan " + plan_sha
               + "; execution expires 3600 seconds after human approval"),
        claim_domain="POLICY", project_id="project:engineering-memory",
        sensitivity_hint="INTERNAL", authority_level="AUTHORITATIVE_RULING")
    prepared = loop.prepare(candidate["candidate_id"])
    assert prepared["status"] == "READY_FOR_REVIEW"
    frozen = loop.store.get(candidate["candidate_id"])
    approved = loop.approve(candidate["candidate_id"],
                           candidate_digest_confirm=frozen["candidate_digest"],
                           review_packet_digest_confirm=frozen["review_packet_digest"],
                           approved_by=actor)
    assert approved["status"] == "APPROVED"
    return candidate["candidate_id"]


def test_real_verifier_disk_pending_and_human_candidate(real_recovery, monkeypatch):
    manager, plan, extra, selected = real_recovery
    with pytest.raises(artifacts.ArtifactVerificationError,
                       match="ARTIFACT_CLOSURE_MISMATCH"):
        artifacts.verify_directory(selected,
                                   manifest_sha256=plan["selected"]["manifest_sha256"],
                                   require_application_identity=False)
    candidate_id = _approve(manager, plan, "isolated-human-reviewer")
    approval = recovery.approved_candidate(manager, manager.read()["current"],
                                           candidate_id, plan, for_new_operation=True)
    assert approval["approved_by"] == "isolated-human-reviewer"
    original_verify = artifacts.verify_directory
    original_delete = windows.recovery_extra_file
    verified = []
    def measured_verify(*args, **kwargs):
        verified.append((args, kwargs))
        return original_verify(*args, **kwargs)
    def guarded_delete(path, *, expected=None, delete=False):
        if delete:
            # Reopen the actual selection file, not an in-memory fixture.
            durable = install.Installation(manager.root, scheduler=object()).read()
            assert durable["pending"]["state"] == "EXECUTING"
            assert durable["pending"]["progress"][0]["state"] == "DELETE_ARMED"
            assert durable["current"]["selection_id"] == plan["selection_id"]
        return original_delete(path, expected=expected, delete=delete)
    monkeypatch.setattr(artifacts, "verify_directory", measured_verify)
    monkeypatch.setattr(windows, "recovery_extra_file", guarded_delete)
    result = recovery.RecoveryExecutor(manager, {}).execute(
        recovery.canonical_bytes(plan), candidate_id)
    assert result["status"] == "COMPLETED_AUDIT_PENDING"
    assert result["official_closure"] == "PASS"
    assert len(verified) >= 1
    assert verified[-1][0][0] == selected
    assert not extra.exists()
    assert original_verify(selected,
                           manifest_sha256=plan["selected"]["manifest_sha256"],
                           require_application_identity=False)
    reopened = install.Installation(manager.root, scheduler=object()).read()
    assert reopened["pending"]["state"] == "COMPLETED_AUDIT_PENDING"
    assert reopened["current"]["selection_id"] == plan["selection_id"]
    assert recovery.RecoveryExecutor(manager, {}).resume(result["operation_id"])[
        "audit_required"] is True
    selection = reopened["current"]
    roots = selection["roots"]
    gateway = OrchestratorGateway(
        canonical_root_dir=str(Path(roots["data_root"]) / "canonical-main"),
        run_dir_path=roots["runtime_root"],
        readmodel_dir_path=str(Path(roots["data_root"]) / "readmodel" /
                               "generated-v0.1"),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    revision = gateway.project_context("project:engineering-memory")[
        "canonical_revision"]
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:engineering-memory",
        "goal_id": "GOAL-ISOLATED-RECOVERY-TEST",
        "task_id": "ISOLATED-RECOVERY-CLEAR",
        "actor": "CODEX", "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": revision, "starting_state": {"status": "OPEN"}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
        "facts": [{"fact": "official verifier passed on selected fixture"}],
        "decisions": [], "friction": [],
        "verification": [{"test": "isolated recovery", "result": "PASS"}],
        "unresolved": [], "next_actions": [], "constraints": [], "evidence": [],
        "git": {"before": None, "after": None},
        "extensions": {"selected_artifact_recovery": {
            "operation_id": result["operation_id"],
            "plan_digest": recovery.plan_digest(plan),
            "approval_digest": approval["payload_digest"],
            "official_closure": "PASS"}},
    }
    submitted = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert submitted["ingestion_status"] == "ACCEPTED"
    cleared = recovery.RecoveryExecutor(manager, {}).resume(
        result["operation_id"], audit_receipt_id=submitted["receipt_id"])
    assert cleared["status"] == "RECOVERY_CLOSED"
    assert install.Installation(manager.root, scheduler=object()).read()["pending"] is None
    assert cleared["selection_mutated"] is False


def test_real_raw_cas_refuses_stale_control_before_delete(real_recovery, monkeypatch):
    manager, plan, extra, _selected = real_recovery
    before = (manager.root / "selection.json").read_bytes()
    deletes = []
    original = windows.recovery_extra_file
    def watched(path, *, expected=None, delete=False):
        if delete:
            deletes.append(path)
        return original(path, expected=expected, delete=delete)
    monkeypatch.setattr(windows, "recovery_extra_file", watched)
    with manager.locked():
        with pytest.raises(install.InstallationError, match="CONTROL_DIGEST_CONFLICT"):
            manager.save_binding(manager.read(),
                intent=install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN,
                expected_control_sha256="0" * 64)
    assert (manager.root / "selection.json").read_bytes() == before
    assert extra.exists() and deletes == []
    assert manager.read()["pending"] is None


def test_real_high_candidate_refuses_machine_and_wrong_bindings(real_recovery):
    manager, plan, extra, _selected = real_recovery
    machine_plan = copy.deepcopy(plan)
    machine_plan["gateway"]["pid"] = 9998  # distinct exact evidence avoids dedup
    machine = _approve(manager, machine_plan, "EMH_MACHINE_CONTRACT")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_APPROVAL_NOT_PROVEN"):
        recovery.approved_candidate(manager, manager.read()["current"],
                                    machine, machine_plan)
    wrong_payload = _approve(manager, plan, "isolated-wrong-payload-reviewer",
                             payload_override=b'{"wrong":"approval payload"}')
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_APPROVAL_NOT_PROVEN"):
        recovery.approved_candidate(manager, manager.read()["current"],
                                    wrong_payload, plan)
    human = _approve(manager, plan, "isolated-human-reviewer")
    assert recovery.approved_candidate(manager, manager.read()["current"], human, plan)
    for mutation in (
        lambda p: p["carrier"].update({"archive_sha256": "8" * 64,
                                        "exact_artifact_identity": recovery.carrier_identity(
                                            dict(p["carrier"], archive_sha256="8" * 64))}),
        lambda p: p["gateway"].update({"pid": 9999}),
        lambda p: p.update({"control_sha256": "0" * 64}),
    ):
        wrong = copy.deepcopy(plan)
        mutation(wrong)
        with pytest.raises(recovery.RecoveryContractError,
                           match="RECOVERY_HIGH_APPROVAL_NOT_PROVEN"):
            recovery.approved_candidate(manager, manager.read()["current"], human, wrong)
    assert extra.exists() and manager.read()["pending"] is None
