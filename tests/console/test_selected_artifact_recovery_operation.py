"""Isolated Windows recovery state machine: no production selection or artifact."""
import copy
import hashlib
import json
import os
from contextlib import nullcontext
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402
from console_runtime import selected_artifact_recovery as recovery  # noqa: E402
from console_runtime import windows_installation as windows  # noqa: E402


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows handle contract")


class ScratchInstallation:
    def __init__(self, root, record):
        self.root = root
        self.record = record
        self.writes = []
        self.after_write = None
        self._flush()

    def _flush(self):
        (self.root / "selection.json").write_bytes(
            json.dumps(self.record, sort_keys=True, separators=(",", ":")).encode() + b"\n")

    def read(self):
        return copy.deepcopy(self.record)

    def locked(self):
        return nullcontext()

    def save_binding(self, proposed, *, intent, expected_control_sha256):
        assert expected_control_sha256 == recovery.artifacts.digest_file(
            self.root / "selection.json")
        install.authorize_control_write(intent, self.record, proposed)
        self.record = copy.deepcopy(proposed)
        self.writes.append((intent.name, copy.deepcopy(proposed["pending"])))
        self._flush()
        if self.after_write is not None:
            self.after_write(self)


def fixture_operation(tmp_path, monkeypatch):
    root = tmp_path / "installation"
    selected = root / "artifacts" / ("a" * 64)
    target = selected / "pkg" / "__pycache__" / "module.pyc"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"fixture pyc")
    members = {"python.exe": b"private interpreter",
               "pythonw.exe": b"private windowed interpreter",
               "console/emh.py": b"management entry",
               "console/console_runtime/gateway_lifecycle.py": b"gateway member"}
    listed = []
    for name, raw in members.items():
        path = selected / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        listed.append({"path": name, "size": len(raw),
                       "sha256": hashlib.sha256(raw).hexdigest()})
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
                "source": {"repository": "Engineering-Memory", "commit": "3" * 40,
                           "tree": "4" * 40}, "files": listed}
    manifest_raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (selected / "runtime-manifest.json").write_bytes(manifest_raw)
    manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
    observed = windows.recovery_extra_file(target)
    entry = {"path": "pkg/__pycache__/module.pyc", **observed}
    extra_set = {"schema": recovery.EXTRA_SET_SCHEMA, "entries": [entry]}
    carrier = {"archive_sha256": "b" * 64, "manifest_sha256": "e" * 64,
               "source_commit": "1" * 40, "source_tree": "2" * 40,
               "root_identity": {"volume": "4", "file_index": "5", "usn": "6"}}
    carrier["exact_artifact_identity"] = recovery.carrier_identity(carrier)
    selected_binding = {"archive_sha256": "a" * 64, "manifest_sha256": manifest_sha,
                        "root_identity": {"volume": "1", "file_index": "2", "usn": "3"},
                        "source_commit": "3" * 40, "source_tree": "4" * 40,
                        "manifest_good_digest": "5" * 64, "listed_count": 1675}
    record = {"version": install.VERSION, "owner_sid": "sid", "release_floor": 1,
              "current": {"selection_id": "d" * 32,
                          "artifact": {"archive_sha256": "a" * 64,
                                       "manifest_sha256": manifest_sha}},
              "pending": None}
    installation = ScratchInstallation(root, record)
    plan = {"schema": recovery.PLAN_SCHEMA,
            "control_sha256": recovery.artifacts.digest_file(root / "selection.json"),
            "selection_id": "d" * 32, "selected": selected_binding,
            "carrier": carrier,
            "gateway": {"pid": 1234, "creation_identity": "100",
                        "task_identity": "task", "executable_sha256": "7" * 64,
                        "incarnation": "incarnation"},
            "extra_set": extra_set,
            "extra_set_digest": recovery.extra_set_digest(extra_set),
            "legacy_evidence_digest": recovery.legacy_evidence_digest([entry]),
            "allowed_mutation": "UNLISTED_PYC_ONLY"}
    payload = recovery.approval_payload(plan, recovery.plan_digest(plan))
    approval = {"payload_digest": recovery.digest(recovery.canonical_bytes(payload)),
                "candidate_id": "CAND-FIXTURE", "candidate_digest": "9" * 64,
                "review_packet_digest": "8" * 64,
                "canonical_revision": "journal:" + "f" * 64,
                "approved_by": "local-human"}
    monkeypatch.setattr(recovery, "approved_candidate", lambda *a, **kw: approval)
    monkeypatch.setattr(recovery, "qualify_carrier", lambda *a, **kw: carrier)
    monkeypatch.setattr(recovery, "gateway_binding", lambda *a, **kw: plan["gateway"])
    monkeypatch.setattr(recovery, "selected_root", lambda *a, **kw: selected)
    monkeypatch.setattr(windows, "path_guard", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(windows, "assert_acl", lambda *a, **kw: None)

    def scan(*_args, **_kwargs):
        actual = []
        for path in selected.rglob("*.pyc"):
            actual.append({"path": path.relative_to(selected).as_posix(),
                           **windows.recovery_extra_file(path)})
        actual.sort(key=lambda row: row["path"].casefold().encode())
        return {"selected": selected_binding,
                "extra_set": {"schema": recovery.EXTRA_SET_SCHEMA, "entries": actual}}

    monkeypatch.setattr(recovery, "scan_selected", scan)
    return installation, plan, target, approval


def test_handle_bound_delete_and_physical_replacement(tmp_path):
    parent = tmp_path / "__pycache__"
    parent.mkdir()
    path = parent / "module.pyc"
    path.write_bytes(b"fixture")
    before = windows.recovery_extra_file(path)
    assert all(isinstance(value, str) for value in before["identity"].values())
    path.unlink()
    path.write_bytes(b"fixture")
    with pytest.raises(windows.WindowsInstallationError, match="RECOVERY_EXTRA_CHANGED"):
        windows.recovery_extra_file(path, expected=before, delete=True)
    assert path.exists()
    windows.recovery_extra_file(path, expected=windows.recovery_extra_file(path), delete=True)
    assert not path.exists()


def test_alternate_data_stream_refused_before_delete(tmp_path):
    parent = tmp_path / "__pycache__"
    parent.mkdir()
    path = parent / "module.pyc"
    path.write_bytes(b"fixture")
    Path(str(path) + ":unlisted").write_bytes(b"hidden")
    with pytest.raises(windows.WindowsInstallationError,
                       match="RECOVERY_ALTERNATE_DATA_STREAM_REJECTED"):
        windows.recovery_extra_file(path, delete=True)
    assert path.exists()


def test_pending_is_durable_before_first_delete_and_no_promotion(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    original = windows.recovery_extra_file
    def guarded(path, *, expected=None, delete=False):
        if delete:
            assert installation.record["pending"] is not None
            assert installation.record["pending"]["progress"][0]["state"] == "DELETE_ARMED"
            assert installation.writes[0][0] == "V1_SELECTED_ARTIFACT_RECOVERY_OPEN"
        return original(path, expected=expected, delete=delete)
    monkeypatch.setattr(windows, "recovery_extra_file", guarded)
    result = recovery.RecoveryExecutor(installation, {}).execute(
        recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert result["status"] == "COMPLETED_AUDIT_PENDING"
    assert not target.exists()
    assert installation.record["current"]["selection_id"] == plan["selection_id"]
    assert installation.record["pending"]["state"] == "COMPLETED_AUDIT_PENDING"
    assert all(row[0].startswith("V1_SELECTED_ARTIFACT_RECOVERY_")
               for row in installation.writes)


@pytest.mark.parametrize("failure", ["AMBIGUOUS_MISSING", "REPLACED", "NEW_EXTRA",
                                     "GATEWAY_DRIFT", "SELECTION_DRIFT", "CONTINUE"])
def test_crash_after_armed_is_exactly_classified(tmp_path, monkeypatch, failure):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    original = windows.recovery_extra_file
    crashed = False
    def crash(path, *, expected=None, delete=False):
        nonlocal crashed
        if delete and not crashed:
            crashed = True
            raise RuntimeError("simulated process interruption")
        return original(path, expected=expected, delete=delete)
    monkeypatch.setattr(windows, "recovery_extra_file", crash)
    executor = recovery.RecoveryExecutor(installation, {})
    with pytest.raises(RuntimeError, match="simulated process interruption"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    pending = installation.read()["pending"]
    assert pending["progress"][0]["state"] == "DELETE_ARMED"
    if failure == "AMBIGUOUS_MISSING":
        target.unlink()
        code = "RECOVERY_DELETE_AMBIGUOUS"
    elif failure == "REPLACED":
        target.unlink()
        target.write_bytes(b"fixture pyc")
        code = "RECOVERY_EXTRA_CHANGED"
    elif failure == "NEW_EXTRA":
        (target.parent / "new.pyc").write_bytes(b"new")
        code = "RECOVERY_UNPLANNED_EXTRA"
    elif failure == "GATEWAY_DRIFT":
        monkeypatch.setattr(recovery, "gateway_binding",
                            lambda *_a: dict(plan["gateway"], pid=9999))
        code = "RECOVERY_GATEWAY_GENERATION_DRIFT"
    elif failure == "SELECTION_DRIFT":
        installation.record["current"]["selection_id"] = "x" * 32
        installation._flush()
        code = "RECOVERY_SELECTION_DRIFT"
    else:
        code = None
    if code:
        with pytest.raises(recovery.RecoveryContractError, match=code):
            executor.resume(pending["id"])
        assert installation.read()["pending"]["id"] == pending["id"]
    else:
        result = executor.resume(pending["id"])
        assert result["status"] == "COMPLETED_AUDIT_PENDING"
        assert not target.exists()


def test_sharing_blocked_retains_operation(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    original = windows.recovery_extra_file
    def sharing(path, *, expected=None, delete=False):
        if delete:
            raise windows.WindowsInstallationError("RECOVERY_FILE_SHARING_BLOCKED")
        return original(path, expected=expected, delete=delete)
    monkeypatch.setattr(windows, "recovery_extra_file", sharing)
    result = recovery.RecoveryExecutor(installation, {}).execute(
        recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert result["status"] == "BLOCKED"
    assert result["reason_code"] == "RECOVERY_FILE_SHARING_BLOCKED"
    assert target.exists()
    assert installation.record["pending"]["state"] == "BLOCKED"


def test_regeneration_blocks_before_completion(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    def regenerate(instance):
        if instance.record["pending"] and instance.record["pending"]["state"] == "VERIFYING":
            target.write_bytes(b"regenerated")
    installation.after_write = regenerate
    result = recovery.RecoveryExecutor(installation, {}).execute(
        recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert result["status"] == "BLOCKED"
    assert result["reason_code"] == "RECOVERY_DELETED_ENTRY_REAPPEARED"


def test_official_verifier_failure_blocks_before_completion(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    def fail_verifier(*_args, **_kwargs):
        raise recovery.artifacts.ArtifactVerificationError("ARTIFACT_CLOSURE_MISMATCH")
    monkeypatch.setattr(recovery.artifacts, "verify_directory", fail_verifier)
    result = recovery.RecoveryExecutor(installation, {}).execute(
        recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert result["status"] == "BLOCKED"
    assert result["reason_code"] == "ARTIFACT_CLOSURE_MISMATCH"
    assert not target.exists()
    assert installation.record["pending"]["state"] == "BLOCKED"


def test_audit_readback_then_clear_is_separate_from_deletion(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    executor = recovery.RecoveryExecutor(installation, {})
    result = executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    operation = result["operation_id"]
    assert installation.record["pending"]["state"] == "COMPLETED_AUDIT_PENDING"
    assert not target.exists()
    assert executor.resume(operation)["audit_required"] is True
    assert installation.record["pending"] is not None
    monkeypatch.setattr(recovery, "verified_audit_receipt",
                        lambda _install, _selection, _pending, receipt_id: {
                            "receipt": receipt_id, "candidate": "CAND-AUDIT",
                            "canonical_revision": "journal:" + "f" * 64})
    cleared = executor.resume(operation, audit_receipt_id="EFR-AUDIT")
    assert cleared["status"] == "RECOVERY_CLOSED"
    assert cleared["promotion_performed"] is False
    assert installation.read()["pending"] is None
    assert installation.read()["current"]["selection_id"] == plan["selection_id"]
    assert installation.writes[-1][0] == "V1_SELECTED_ARTIFACT_RECOVERY_CLEAR"


def test_second_execute_cannot_reuse_approved_plan_while_pending(tmp_path, monkeypatch):
    installation, plan, _target, _approval = fixture_operation(tmp_path, monkeypatch)
    executor = recovery.RecoveryExecutor(installation, {})
    executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    before = installation.read()
    with pytest.raises(recovery.RecoveryContractError,
                       match="CONTROL_DIGEST_CONFLICT"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert installation.read() == before


def test_preoperation_authority_and_artifact_drift_refuse_without_pending(tmp_path, monkeypatch):
    installation, plan, target, approval = fixture_operation(tmp_path, monkeypatch)
    executor = recovery.RecoveryExecutor(installation, {})
    original_qualify = recovery.qualify_carrier
    monkeypatch.setattr(recovery, "qualify_carrier",
                        lambda *_a, **_kw: dict(plan["carrier"], archive_sha256="e" * 64))
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_CARRIER_DRIFT"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    monkeypatch.setattr(recovery, "qualify_carrier", original_qualify)
    original_scan = recovery.scan_selected
    monkeypatch.setattr(recovery, "scan_selected",
                        lambda *_a, **_kw: dict(original_scan(), selected=dict(
                            plan["selected"], root_identity={
                                "volume": "1", "file_index": "999", "usn": "3"})))
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_SELECTED_ARTIFACT_DRIFT"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    monkeypatch.setattr(recovery, "scan_selected", original_scan)
    target.write_bytes(b"changed pyc")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_EXTRA_SET_DRIFT"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    assert installation.read()["pending"] is None
    assert approval["candidate_id"] == "CAND-FIXTURE"


def test_external_disappearance_before_arm_is_not_authorized_delete(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    def interrupt_after_open(instance):
        if instance.record["pending"] and instance.record["pending"]["state"] == "APPROVED":
            raise RuntimeError("crash after durable OPEN")
    installation.after_write = interrupt_after_open
    executor = recovery.RecoveryExecutor(installation, {})
    with pytest.raises(RuntimeError, match="crash after durable OPEN"):
        executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    pending = installation.read()["pending"]
    assert pending["progress"][0]["state"] == "NOT_STARTED"
    target.unlink()
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_UNARMED_EXTRA_MISSING"):
        executor.resume(pending["id"])
    assert installation.read()["pending"]["id"] == pending["id"]


def test_durable_deleted_progress_cannot_accept_reappeared_file(tmp_path, monkeypatch):
    installation, plan, target, _approval = fixture_operation(tmp_path, monkeypatch)
    executor = recovery.RecoveryExecutor(installation, {})
    result = executor.execute(recovery.canonical_bytes(plan), "CAND-FIXTURE")
    target.write_bytes(b"fixture pyc")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_DELETED_ENTRY_REAPPEARED"):
        executor.resume(result["operation_id"])
    assert installation.read()["pending"]["state"] == "COMPLETED_AUDIT_PENDING"


def test_caller_cannot_supply_operation_id_to_execute(tmp_path, monkeypatch):
    installation, _plan, _target, _approval = fixture_operation(tmp_path, monkeypatch)
    card = tmp_path / "card.json"
    card.write_bytes(b"{}")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_ACTION_INPUT_CONFLICT"):
        recovery.child_action(installation, card, recovery.digest(card.read_bytes()),
                              "recovery-execute", plan_file="unused",
                              candidate_id="CAND-FIXTURE", operation_id="f" * 32)
    assert installation.read()["pending"] is None
