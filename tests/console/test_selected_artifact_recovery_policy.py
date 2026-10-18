"""Forward recovery authority: exact taxonomy, legacy fences and deep /pending gates."""
import copy
import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402
from console_runtime import selected_artifact_recovery as recovery  # noqa: E402


def _record(pending=None):
    return {"version": install.VERSION, "owner_sid": "sid", "release_floor": 1,
            "current": {"selection_id": "d" * 32,
                        "artifact": {"archive_sha256": "a" * 64,
                                     "manifest_sha256": "c" * 64}},
            "pending": pending}


def _plan():
    entry = {"path": "pkg/__pycache__/mod.cpython-311.pyc", "size": 3,
             "sha256": hashlib.sha256(b"abc").hexdigest(),
             "identity": {"volume": "123", "file_index": "18446744073709551615",
                          "usn": "-100"}}
    extra_set = {"schema": recovery.EXTRA_SET_SCHEMA, "entries": [entry]}
    carrier = {"archive_sha256": "b" * 64, "manifest_sha256": "e" * 64,
               "source_commit": "1" * 40, "source_tree": "2" * 40,
               "root_identity": {"volume": "4", "file_index": "5", "usn": "6"}}
    carrier["exact_artifact_identity"] = recovery.carrier_identity(carrier)
    return {"schema": recovery.PLAN_SCHEMA, "control_sha256": "f" * 64,
            "selection_id": "d" * 32,
            "selected": {"archive_sha256": "a" * 64,
                         "manifest_sha256": "c" * 64,
                         "root_identity": {"volume": "1", "file_index": "2", "usn": "3"},
                         "source_commit": "3" * 40, "source_tree": "4" * 40,
                         "manifest_good_digest": "5" * 64, "listed_count": 1675},
            "carrier": carrier,
            "gateway": {"pid": 1234, "creation_identity": "18446744073709551615",
                        "task_identity": "6" * 64, "executable_sha256": "7" * 64,
                        "incarnation": "8" * 32},
            "extra_set": extra_set,
            "extra_set_digest": recovery.extra_set_digest(extra_set),
            "legacy_evidence_digest": recovery.legacy_evidence_digest([entry]),
            "allowed_mutation": "UNLISTED_PYC_ONLY"}


def _pending():
    plan = _plan()
    payload = recovery.approval_payload(plan, recovery.plan_digest(plan))
    approval = {"payload_digest": recovery.digest(recovery.canonical_bytes(payload)),
                "candidate_id": "CAND-TEST", "candidate_digest": "9" * 64,
                "review_packet_digest": "a" * 64,
                "canonical_revision": "journal:" + "b" * 64,
                "approved_by": "local-owner"}
    pending = recovery._pending_template(plan, approval)
    pending["id"] = "1" * 32
    return pending


def _deny(intent, before, after, code):
    with pytest.raises(install.InstallationError) as caught:
        install.authorize_control_write(intent, before, after)
    assert caught.value.code == code


def test_exact_three_member_forward_taxonomy_and_23_fences():
    assert install.RUNTIME_TAXONOMY_TARGET == {
        "production": 71, "bootstrap": 1, "reserved_denied": 2,
        "enum_members": 74, "anti_intent_runtime_members": 0}
    from test_c2b_write_intent_transition_policy import RUNTIME_MEMBER_NAMES
    assert {m.name for m in install.RUNTIME_WRITE_INTENTS} - RUNTIME_MEMBER_NAMES == {
        "V1_SETUP_WRITE_ESTABLISH", "V2_SETUP_WRITE_PROMOTE_FULL",
        "V2_SETUP_FORWARD_PREPARE", "V2_SETUP_FORWARD_ADVANCE",
        "V2_NORMAL_UPGRADE_RESERVE", "V2_NORMAL_UPGRADE_BIND", "V2_NORMAL_COMPAT_BIND"}
    assert len(RUNTIME_MEMBER_NAMES) == 67
    directory = ROOT / "tests/fixtures/c4"
    normal = json.loads((directory / "normal-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
    compat = json.loads((directory / "normal-compat-bind-forward-taxonomy-v1.json").read_bytes())
    ordered = [member.name for member in install.RUNTIME_WRITE_INTENTS]
    assert set(ordered[:67]) == RUNTIME_MEMBER_NAMES
    assert ordered[:71] == normal["base_members_in_order"]
    assert ordered[:73] == normal["target_members_in_order"] == compat["base_members_in_order"]
    assert ordered[71:73] == normal["added_members"]
    assert ordered[73:] == compat["added_members"] == ["V2_NORMAL_COMPAT_BIND"]
    assert ordered == compat["target_members_in_order"]
    assert compat["predecessor"]["sha256"] == hashlib.sha256(
        (directory / compat["predecessor"]["path"]).read_bytes()).hexdigest()
    assert {member.name for member in install.RECOVERY_WRITE_INTENTS} == {
        "V1_SELECTED_ARTIFACT_RECOVERY_OPEN",
        "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE",
        "V1_SELECTED_ARTIFACT_RECOVERY_CLEAR"}
    assert len(install._observed_pending_branches) == 23
    assert install._observed_pending_branches == install._LEGACY_PENDING_BRANCHES
    for name, index in install._LEGACY_PENDING_BRANCHES:
        branch = install._WRITE_INTENT_POLICY[getattr(install.WriteIntent, name)][index]
        assert set(branch["pending_kinds"]) <= set(install._LEGACY_PENDING_KINDS)
        assert tuple(branch["proposed_pending_kinds"]) == install._LEGACY_PENDING_KINDS
    assert not hasattr(install.WriteIntent, "V1_SELECTED_ARTIFACT_RECOVERY_ABORT")


@pytest.mark.parametrize("name", ["V2_TRANSFER_REQUEST", "V2_TRANSFER_SELECT",
                                      "V2_TRANSFER_ABORT", "V2_TRANSFER_STOP"])
@pytest.mark.parametrize("direction", ["null_to_recovery", "recovery_to_null",
                                        "recovery_to_legacy"])
def test_twelve_old_transfer_escape_directions_refuse_before_validator(name, direction):
    intent = getattr(install.WriteIntent, name)
    bad = {"kind": recovery.KIND}  # intentionally invalid: policy must win
    legacy = {"kind": "transfer"}
    if direction == "null_to_recovery":
        before, after = _record(), _record(bad)
    elif direction == "recovery_to_null":
        before, after = _record(bad), _record()
    else:
        before, after = _record(bad), _record(legacy)
    _deny(intent, before, after,
          "WRITE_INTENT_RECOVERY_KIND_REQUIRES_RECOVERY_INTENT")


def test_all_35_old_members_refuse_recovery_and_unknown_pending_at_policy():
    before, after = _record(), _record({"kind": recovery.KIND})
    for member in install.RUNTIME_WRITE_INTENTS:
        if member in install.RECOVERY_WRITE_INTENTS:
            continue
        try:
            install.authorize_control_write(member, before, after)
        except install.InstallationError as exc:
            if member.name == "V2_NORMAL_UPGRADE_RESERVE":
                assert exc.code == "SETUP_WRITE_AUTHORITY_INVALID"
            elif member.name == "V2_NORMAL_UPGRADE_BIND":
                assert exc.code == "NORMAL_UPGRADE_EDGE_INVALID"
            elif member.name == "V2_NORMAL_COMPAT_BIND":
                assert exc.code == "NORMAL_COMPAT_PRIVATE_SCOPE_REQUIRED"
            elif member.name in install.correction.INTENTS:
                assert exc.code in ("UNBOUND_PRIVATE_AUTHORITY_REQUIRED", "UPGRADE_RECORD_INVALID")
            elif member.name in install.successor.INTENTS:
                assert exc.code in ("SUCCESSOR_PRIVATE_AUTHORITY_REQUIRED", "UPGRADE_RECORD_INVALID")
            elif member.name in install.upgrade.INTENTS:
                if member.name == install.upgrade.INTENTS[0]:
                    assert exc.code == "UPGRADE_SOURCE_OUTSIDE_SUPPORT"
                else:
                    assert exc.code in ("UPGRADE_RESERVATION_INVALID", "UPGRADE_RECORD_INVALID")
            elif member.name in install.restart.INTENTS:
                assert exc.code == "RESTART_TRANSITION_INVALID"
            else:
                assert exc.code in ("WRITE_INTENT_RECOVERY_KIND_REQUIRES_RECOVERY_INTENT",
                                    "WRITE_INTENT_RESERVED_DENIED")
        else:
            pytest.fail(member.name)
    _deny(install.WriteIntent.V2_TRANSFER_REQUEST, _record(),
          _record({"kind": "FUTURE_UNKNOWN"}), "WRITE_INTENT_PENDING_KIND_UNKNOWN")


@pytest.mark.parametrize("name,code", [
    ("V2_NORMAL_UPGRADE_RESERVE", "SETUP_WRITE_AUTHORITY_INVALID"),
    ("V2_NORMAL_UPGRADE_BIND", "NORMAL_UPGRADE_EDGE_INVALID"),
    ("V2_NORMAL_COMPAT_BIND", "NORMAL_COMPAT_PRIVATE_SCOPE_REQUIRED")])
@pytest.mark.parametrize("kind", [recovery.KIND, "FUTURE_UNKNOWN"])
def test_new_normal_dispatch_retains_exact_refusal(name, code, kind):
    before, after = _record(), _record({"kind": kind})
    original = copy.deepcopy((before, after))
    _deny(getattr(install.WriteIntent, name), before, after, code)
    assert (before, after) == original


def test_open_advance_clear_and_generic_pending_rewrite():
    original = _record()
    pending = _pending()
    opened = _record(pending)
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN, original, opened)
    executing = copy.deepcopy(opened)
    executing["pending"]["state"] = "EXECUTING"
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, opened, executing)
    armed = copy.deepcopy(executing)
    armed["pending"]["progress"][0] = {
        "state": "DELETE_ARMED", "armed_control_sha256": "c" * 64,
        "absent_control_sha256": None}
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, executing, armed)
    deleted = copy.deepcopy(armed)
    deleted["pending"]["progress"][0] = {
        "state": "DELETED", "armed_control_sha256": "c" * 64,
        "absent_control_sha256": "d" * 64}
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, armed, deleted)
    verifying = copy.deepcopy(deleted)
    verifying["pending"]["state"] = "VERIFYING"
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, deleted, verifying)
    complete = copy.deepcopy(verifying)
    complete["pending"]["state"] = "COMPLETED_AUDIT_PENDING"
    complete["pending"]["closure"] = {"result": "PASS", "manifest_sha256": "c" * 64,
                                      "control_sha256": "e" * 64}
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, verifying, complete)
    _deny(install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_CLEAR, complete,
          _record(), "RECOVERY_TRANSITION_INVALID")
    audited = copy.deepcopy(complete)
    audited["pending"]["audit"] = {"receipt": "EFR-TEST", "candidate": "CAND-TEST",
                                    "canonical_revision": "journal:" + "f" * 64}
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE, complete, audited)
    install.authorize_control_write(
        install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_CLEAR, audited, _record())
    forged = copy.deepcopy(executing)
    forged["pending"]["approval"]["candidate_digest"] = "0" * 64
    _deny(install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE,
          executing, forged, "RECOVERY_OPERATION_BINDING_CHANGED")
    forged = copy.deepcopy(executing)
    forged["current"]["selection_id"] = "0" * 32
    _deny(install.WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE,
          executing, forged, "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED")


def test_canonical_plan_and_decimal_physical_ids():
    plan = _plan()
    raw = recovery.canonical_bytes(plan)
    assert recovery.parse_canonical(raw) == plan
    assert isinstance(plan["extra_set"]["entries"][0]["identity"]["file_index"], str)
    with pytest.raises(recovery.RecoveryContractError):
        recovery.parse_canonical(raw + b"\n")
    with pytest.raises(recovery.RecoveryContractError):
        recovery.parse_canonical(b'{"x":1,"x":2}')
    bad = copy.deepcopy(plan)
    bad["extra_set"]["entries"][0]["identity"]["file_index"] = 2**64 - 1
    with pytest.raises(recovery.RecoveryContractError):
        recovery.validate_plan(bad)
    assert recovery.decimal_identity({"volume": 1, "file_index": 2**64 - 1,
                                      "usn": -1})["file_index"] == str(2**64 - 1)
    from ingestion.sensitivity import classify_structured_source
    assert classify_structured_source({"identity": 2**64})["decision"] == "INVALID_INPUT"
    assert classify_structured_source({"identity": str(2**64)})["decision"] == "SAFE"
    pathful = recovery.approval_payload(plan, recovery.plan_digest(plan))
    pathful["selected"]["local_path"] = r"C:\fixture\selected"
    assert classify_structured_source(pathful)["decision"] == "SECRET_BLOCKED"


def test_recovery_pending_reader_shape_is_closed():
    record = _record(_pending())
    install.validate_control_record_structure(record)
    for field, value in (("kind", "UNKNOWN"), ("state", "MAGIC"),
                         ("plan_digest", "0" * 64)):
        invalid = copy.deepcopy(record)
        invalid["pending"][field] = value
        with pytest.raises(install.InstallationError):
            install.validate_control_record_structure(invalid)
    invalid = copy.deepcopy(record)
    invalid["pending"]["extra_authority"] = True
    with pytest.raises(install.InstallationError):
        install.validate_control_record_structure(invalid)


def test_high_candidate_exact_payload_and_human_boundary(monkeypatch):
    from datetime import datetime, timezone, timedelta
    from ingestion.envelope import payload_from_bytes
    from console_runtime.candidate_store import candidate_digest
    plan = _plan()
    raw = recovery.canonical_bytes(recovery.approval_payload(
        plan, recovery.plan_digest(plan)))
    timestamp = datetime.now(timezone.utc).isoformat()
    candidate = {
        "candidate_id": "CAND-FIXTURE", "candidate_type": "DECISION",
        "project_id": "project:engineering-memory", "room_id": "ROOM-FIXTURE",
        "claim": "Approve exact selected-artifact extra closure plan "
                 + recovery.plan_digest(plan)
                 + "; execution expires 3600 seconds after human approval",
        "claim_domain": "POLICY", "evidence": {"content_hash": recovery.digest(raw)},
        "created_at": timestamp, "status": "APPROVED",
        "normalize_params": {"authority_level": "AUTHORITATIVE_RULING"},
        "review_packet_digest": "b" * 64,
        "canonical_refs": {"canonical_revision": "journal:" + "c" * 64,
                           "memory_id": "MEM-FIXTURE"},
        "approved_at": timestamp,
        "intake_source": {"fetch": {"ingestion_id": "fixture"}},
        "commit_report": {
            "status": "COMMITTED_CHECKPOINTED",
            "journal_effects": {"events_appended": 1},
            "approval": {"status": "APPROVED", "approved_by": "local-human",
                         "approved_at": timestamp,
                         "review_packet_digest": "b" * 64}},
    }
    candidate["candidate_digest"] = candidate_digest(candidate)
    envelope = {"payload": payload_from_bytes(raw, "approval.json")}
    class Loop:
        store = type("Store", (), {"get": lambda _self, _id: candidate})()
        data_dir = "fixture-canonical"
        def _fetch_envelope(self, *_args):
            return envelope
    class Canonical:
        def __init__(self, *_args):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass
        def require_current_projection(self):
            pass
        def get_entity(self, entity_id):
            return {"id": entity_id}
    monkeypatch.setattr(recovery, "_candidate_loop", lambda *_args: Loop())
    monkeypatch.setattr(recovery, "_authoritative_project_id",
                        lambda _selection, _plan: "project:engineering-memory")
    import console_runtime.canonical as canonical_module
    monkeypatch.setattr(canonical_module, "CanonicalSession", Canonical)
    assert recovery.approved_candidate(None, {}, "CAND-FIXTURE", plan,
                                       for_new_operation=True)["payload_digest"] == recovery.digest(raw)
    monkeypatch.setattr(recovery, "_authoritative_project_id",
                        lambda _selection, _plan: "project:fixture-b")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_APPROVAL_NOT_PROVEN"):
        recovery.approved_candidate(None, {}, "CAND-FIXTURE", plan)
    monkeypatch.setattr(recovery, "_authoritative_project_id",
                        lambda _selection, _plan: "project:engineering-memory")
    envelope["payload"] = payload_from_bytes(b"{}", "approval.json")
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_PAYLOAD_CHANGED"):
        recovery.approved_candidate(None, {}, "CAND-FIXTURE", plan)
    envelope["payload"] = payload_from_bytes(raw, "approval.json")
    candidate["commit_report"]["approval"]["approved_by"] = "EMH_MACHINE_CONTRACT"
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_APPROVAL_NOT_PROVEN"):
        recovery.approved_candidate(None, {}, "CAND-FIXTURE", plan)
    candidate["commit_report"]["approval"]["approved_by"] = "local-human"
    expired = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    candidate["commit_report"]["approval"]["approved_at"] = expired
    candidate["approved_at"] = expired
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_HIGH_APPROVAL_EXPIRED"):
        recovery.approved_candidate(None, {}, "CAND-FIXTURE", plan,
                                    for_new_operation=True)


def test_recovery_project_identity_uses_registered_source_not_caller(tmp_path, monkeypatch):
    from console_runtime import canonical as canonical_module
    from console_runtime import projects as project_module

    config = tmp_path / "config"
    config.mkdir()
    source_a = tmp_path / "source-a"
    source_b = tmp_path / "source-b"
    source_a.mkdir()
    source_b.mkdir()
    projects = {
        "project:fixture-a": {"project_id": "project:fixture-a",
                              "title": "Fixture A", "directories": [str(source_a)]},
        "project:fixture-b": {"project_id": "project:fixture-b",
                              "title": "Fixture B", "directories": [str(source_b)]},
    }
    (config / "project-registry.json").write_text(json.dumps({
        "registry_version": "EMH_PROJECT_REGISTRY_V1", "projects": projects,
    }), encoding="utf-8")

    class Canonical:
        def __init__(self, *_args):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass
        def active_project_room(self, project_id):
            return {"room_id": project_id} if project_id in projects else None

    class Loop:
        data_dir = tmp_path / "canonical"
        project_registry_root = config

    monkeypatch.setattr(canonical_module, "CanonicalSession", Canonical)
    monkeypatch.setattr(recovery, "_candidate_loop", lambda _selection: Loop())
    commits = {str(source_a): "1" * 40, str(source_b): "2" * 40}
    def clean_source(card):
        if commits.get(card["source_root"]) != card["source_commit"]:
            raise recovery.RecoveryContractError("RECOVERY_SOURCE_CARRIER_DIRTY_OR_CHANGED")
        return Path(card["source_root"])
    def registered_worktree(project_id, *, working_dir, run_dir_path):
        if working_dir not in projects[project_id]["directories"]:
            raise project_module.ProjectResolutionError("unregistered")
        return {"project_id": project_id}
    monkeypatch.setattr(recovery, "_clean_source", clean_source)
    monkeypatch.setattr(project_module, "validate_project_worktree", registered_worktree)
    for commit, expected in (("1" * 40, "project:fixture-a"),
                             ("2" * 40, "project:fixture-b")):
        plan = _plan()
        plan["carrier"]["source_commit"] = commit
        plan["carrier"]["exact_artifact_identity"] = recovery.carrier_identity(
            plan["carrier"])
        assert recovery._authoritative_project_id({}, plan) == expected
    plan["carrier"]["source_commit"] = "3" * 40
    plan["carrier"]["exact_artifact_identity"] = recovery.carrier_identity(
        plan["carrier"])
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_PROJECT_IDENTITY_UNBOUND"):
        recovery._authoritative_project_id({}, plan)
    plan["project_id"] = "project:forged"
    with pytest.raises(recovery.RecoveryContractError,
                       match="RECOVERY_PLAN_INVALID"):
        recovery._authoritative_project_id({}, plan)


def test_recovery_runtime_has_no_production_project_literal():
    assert "project:engineering-memory" not in Path(recovery.__file__).read_text(
        encoding="utf-8")


def test_ordinary_status_reports_recovery_without_claiming_closure(tmp_path, monkeypatch):
    from contextlib import nullcontext
    manager = install.Installation(tmp_path, scheduler=object())
    record = _record(_pending())
    monkeypatch.setattr(manager, "read", lambda: record)
    monkeypatch.setattr(manager, "observe", lambda _selection: {"status": "RUNNING"})
    monkeypatch.setattr(manager, "_verify", lambda _selection: pytest.fail(
        "status must not assert selected closure during recovery"))
    monkeypatch.setattr(install.windows, "path_guard", lambda _path: nullcontext())
    result = manager.status()
    assert result["status"] == "SELECTED_ARTIFACT_RECOVERY_PENDING"
    assert result["artifact_closure"] == "NOT_YET_PROVEN"
    assert result["gateway_status"] == "RUNNING"


def test_candidate_route_reuses_selected_layout_store(tmp_path):
    state = tmp_path / "state"
    split = {"layout": "split_setup", "roots": {
        "install_root": str(tmp_path / "carrier"),
        "resource_root": str(tmp_path / "resources"),
        "data_root": str(state / "data"),
        "runtime_root": str(state / "run"),
        "config_root": str(state / "config")}}
    routes = recovery._selected_routes(split)
    assert routes.candidate_store_path == state / "data" / "candidates" / "candidates.jsonl"
    assert routes.goal_ledger_path == state / "data" / "goal-ledger" / "goal-ledger.jsonl"
    legacy_data = tmp_path / "legacy-data"
    legacy = {"layout": "legacy", "roots": dict(split["roots"],
        data_root=str(legacy_data), runtime_root=str(legacy_data / "console" / "run"),
        config_root=str(legacy_data / "console" / "run"))}
    assert recovery._selected_routes(legacy) is None
