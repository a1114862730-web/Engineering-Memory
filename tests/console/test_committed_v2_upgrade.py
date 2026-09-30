"""Upgrade authority boundaries, preserving real approved receipt history."""
import ast
import copy
import hashlib
import json
import subprocess
from pathlib import Path
import pytest
from console_runtime import installation as i, committed_upgrade as u
from test_rollout_finalization import world, submit_first


@pytest.mark.parametrize('action', ['upgrade-preflight', 'upgrade-successor-preflight'])
def test_preflight_observes_native_dependencies_before_qualification_and_rechecks_last(source, monkeypatch, tmp_path, action):
    from console_runtime import rollout_handoff as h, management_system_images as images, upgrade_successor as successor
    manager = source[0]
    card = card_for(manager)
    path = tmp_path / 'preflight-card.json'
    path.write_text(json.dumps(card))
    order = []
    monkeypatch.setattr(h, 'host_observations', lambda *_: order.append('native-read'))
    monkeypatch.setattr(u, 'qualify', lambda *_a, **_k: order.append('qualify'))
    monkeypatch.setattr(images.Admission, 'check', lambda *_: order.append('image') or {'status': 'PASS'})
    monkeypatch.setattr(u, 'preflight', lambda *_: order.append('operation-read') or {'status': 'PASS'})
    monkeypatch.setattr(successor, 'action', lambda *_: order.append('operation-read') or {'status': 'PASS'})
    before = (manager.root / i.RECORD).read_bytes()
    result = u.child_action(manager, path, hashlib.sha256(path.read_bytes()).hexdigest(), action)
    assert order[0:2] == ['native-read', 'qualify']
    assert order[-2:] == ['operation-read', 'image']
    assert result['management_admission']['status'] == 'PASS'
    assert (manager.root / i.RECORD).read_bytes() == before


def test_late_preflight_image_refusal_is_zero_write(source, monkeypatch, tmp_path):
    from console_runtime import rollout_handoff as h, management_system_images as images
    manager = source[0]
    card = card_for(manager)
    path = tmp_path / 'preflight-card.json'
    path.write_text(json.dumps(card))
    monkeypatch.setattr(h, 'host_observations', lambda *_: None)
    monkeypatch.setattr(u, 'qualify', lambda *_a, **_k: None)
    monkeypatch.setattr(images.Admission, 'check', lambda *_: {'status': 'PASS'})
    def late(*_):
        monkeypatch.setattr(images.Admission, 'check', lambda *_: images.fail('LATE_IMAGE_REFUSED'))
        return {'status': 'WOULD_HAVE_PASSED'}
    monkeypatch.setattr(u, 'preflight', late)
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.windows.WindowsInstallationError, match='LATE_IMAGE_REFUSED'):
        u.child_action(manager, path, hashlib.sha256(path.read_bytes()).hexdigest(), 'upgrade-preflight')
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.fixture
def source(world):
    manager, path, gateway, receipt, canonical = world
    _, args = submit_first(world)
    manager.finalize_rollout(**args)
    return world


def card_for(manager):
    record = manager.read()
    return {"schema": u.CARD_VERSION, "nonce": "d" * 32, "owner_sid": record["owner_sid"],
            "control_root": str(manager.root), "source_control_sha256": i.artifacts.digest_file(manager.root / i.RECORD),
            "source_record": record, "carrier": {"source_root": str(manager.root), "source_commit": "a" * 40,
                "source_tree": "b" * 40, "archive_path": str(manager.root / "fixture.zip"),
                "archive_sha256": hashlib.sha256(b"new-upgrade-fixture").hexdigest(),
                "manifest_sha256": record["current"]["artifact"]["manifest_sha256"],
                "descriptor_path": str(manager.root / "fixture.json"), "descriptor_sha256": "d" * 64},
            "release_order": record["release_floor"] + 1,
            "first_request": {"receipt_id": "EFR-NEW-UPGRADE", "request_fingerprint": "c" * 64},
            "authorization_ref": "ISOLATED_UNIT_FIXTURE"}


def reservation(record, card):
    after = copy.deepcopy(record)
    after["pending"] = {"id": u.operation(card), "kind": "stop", "stage": "intent",
                        "before": record["current"], "target": record["current"], "retirement": {}}
    after["guard"].update(mode="WRITE_BLOCKED", revision=record["guard"]["revision"] + 1)
    return after


def test_old_reader_consumes_bridge_and_rejects_metadata(source, monkeypatch):
    manager = source[0]
    from test_installation_consistency import plant
    card = card_for(manager)
    original = manager.read()
    after = reservation(original, card)
    i.authorize_control_write(i.WriteIntent.V2_UPGRADE_RESERVE, original, after)
    assert u.bridge(after, card)
    # Execute unmodified historical method body, not a new-code approximation.
    raw = subprocess.check_output(["git", "show", "7c11833e8d8de0623ac722bf0002cac07450d965:console/console_runtime/installation.py"])
    module = ast.parse(raw)
    cls = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "Installation")
    read = copy.deepcopy(next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "read"))
    read.name = "old_read"
    structural = copy.deepcopy(next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == "validate_control_record_structure"))
    namespace = dict(vars(i))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[structural, read], type_ignores=[])), "exact_old_reader.py", "exec"), namespace)
    plant(manager, after)
    assert namespace["old_read"](manager) == after
    after["pending"]["retirement"]["upgrade_card_digest"] = u.control_digest(card)
    plant(manager, after)
    with pytest.raises(i.InstallationError, match="CONTROL_RETIREMENT_INVALID"):
        namespace["old_read"](manager)


@pytest.mark.parametrize("field", ["nonce", "authorization_ref", "first_request", "release_order", "source_control_sha256", "carrier"])
def test_bridge_is_bound_to_every_card_member(source, field):
    manager = source[0]
    card = card_for(manager)
    after = reservation(manager.read(), card)
    changed = copy.deepcopy(card)
    changed[field] = {"different": True} if isinstance(changed[field], dict) else str(changed[field]) + "different"
    assert u.operation(changed) != u.operation(card)
    assert not u.bridge(after, changed)


@pytest.mark.parametrize("attack", ["history", "current", "controller", "production", "revision", "mode", "pending_cleared"])
def test_bridge_cannot_claim_changed_source(source, attack):
    manager = source[0]
    card = card_for(manager)
    record = reservation(manager.read(), card)
    if attack == "history": record["rollout_completion"]["boot"] = "FORGED"
    elif attack == "current": record["current"]["selection_id"] = "e" * 32
    elif attack in ("controller", "production"): record["guard"][attack]["injected"] = True
    elif attack == "revision": record["guard"]["revision"] = 0
    elif attack == "mode": record["guard"]["mode"] = "RECOVERY_REQUIRED"
    else: record["pending"] = None
    assert not u.bridge(record, card)


def test_reservation_requires_physical_authority_before_write(source):
    manager = source[0]
    card = card_for(manager)
    before = (manager.root / i.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(i.InstallationError, match="UPGRADE_PRIVATE_AUTHORITY_REQUIRED"):
            manager.save(reservation(manager.read(), card), intent=i.WriteIntent.V2_UPGRADE_RESERVE,
                         expected_control_sha256=hashlib.sha256(before).hexdigest())
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize("field", ["pending", "restart_policy", "mode", "history", "first_request"])
def test_source_support_domain_is_closed(source, field):
    manager = source[0]
    card = card_for(manager)
    if field == "pending": card["source_record"]["pending"] = {"kind": "business"}
    elif field == "restart_policy": card["source_record"]["restart_policy"] = {"enabled": True}
    elif field == "mode": card["source_record"]["guard"]["mode"] = "WRITE_BLOCKED"
    elif field == "history": del card["source_record"]["rollout_completion"]
    else: card["first_request"]["receipt_id"] = card["source_record"]["rollout_completion"]["receipt_id"]
    with pytest.raises(i.InstallationError):
        u.validate_card(card)


def test_shared_physical_receipt_proof_has_unchanged_old_result(source):
    manager = source[0]
    record = manager.read()
    c = record["rollout_completion"]
    permit = {"receipt_id": c["receipt_id"], "expected_request_fingerprint": c["request_fingerprint"],
              "before_store_token": {"store_file_identity": i.first_write_token(record["guard"]["production"]["path"])["store_file_identity"]}}
    proof = i.finalization.committed_receipt(manager, record, permit)
    assert proof == {key: c[key] for key in ("candidate_id", "project_id", "canonical_refs")}


@pytest.fixture
def upgrade_ready(source, monkeypatch):
    """Synthetic OS/artifact preparation; real writer/Gateway/Canonical thereafter.

    This unit fixture is not the required unmodified-old-artifact acceptance.
    """
    from test_installation_consistency import plant
    from test_receipt_gateway import make_receipt
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    manager, path, gateway, _, canonical = source
    card = card_for(manager)
    receipt = make_receipt(gateway, task_id="DISTINCT-UPGRADE-FIRST")
    normalized, _ = normalize_receipt(receipt)
    card["first_request"] = {"receipt_id": normalized["receipt_id"],
        "request_fingerprint": hashlib.sha256(canonical_json(normalized).encode()).hexdigest()}
    record = manager.read()
    target = u.target_selection(card, record["current"]["task_identity"])
    record["current"] = target
    record["guard"]["controller"] = copy.deepcopy(target)
    record["guard"]["generation"]["controller_artifact"] = copy.deepcopy(target["artifact"])
    record["upgrade"] = {"version": u.VERSION, "card": card, "card_digest": u.control_digest(card),
        "operation_id": u.operation(card), "stage": "READ_READY", "target": target,
        "generation": copy.deepcopy(record["guard"]["generation"]), "tunnel": {},
        "attempt": {"incarnation": "b" * 32, "number": 1, "boot": "boot-before"},
        "first_write": None, "completion": None}
    record["pending"] = u.pending_for(record["upgrade"])
    record["guard"]["mode"] = "WRITE_BLOCKED"
    record["guard"]["revision"] += 1
    plant(manager, record)
    monkeypatch.setattr(i.Installation, "_carrier", lambda self, controller: None)
    monkeypatch.setattr(u, "require_runtime", lambda manager, record, **kw: {"incarnation": record["upgrade"]["attempt"]["incarnation"]})
    # Real predecessor proof, terminal proof, admission locks, save and ingestion
    # are deliberately not mocked. Only the established OS fixture is extended.
    return manager, path, gateway, receipt, canonical, card


def upgrade_first(fixture):
    manager, path, gateway, receipt, canonical, card = fixture
    u.admit(manager, card)
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    assert manager.first_write_effect(manager.read()) == "ATTEMPT_BOUND_PRODUCT_EFFECT"
    return result


def test_upgrade_new_actual_terminal_and_ordinary_write(upgrade_ready, monkeypatch):
    from test_rollout_finalization import exact
    from test_receipt_gateway import make_receipt
    manager, path, gateway, receipt, canonical, card = upgrade_ready
    old = copy.deepcopy(manager.read()["rollout_completion"])
    first = upgrade_first(upgrade_ready)
    exact(gateway, first, canonical)
    result = u.finalize(manager, card)
    assert result["status"] == "UPGRADE_FINALIZED"
    record = manager.read()
    assert record["rollout_completion"] == old and record["pending"] is None
    assert u.terminal_history(manager, record) == record["upgrade"]["completion"]
    assert record["upgrade"]["completion"]["success"]["receipt_id"] != old["receipt_id"]
    ordinary = gateway.submit_engineering_receipt(make_receipt(gateway, task_id="AFTER-UPGRADE"), transport="CLI")
    assert ordinary["ingestion_status"] == "ACCEPTED", ordinary
    exact(gateway, ordinary, canonical)
    raw = (manager.root / i.RECORD).read_bytes()
    assert u.finalize(manager, card)["status"] == "ALREADY_FINALIZED"
    assert (manager.root / i.RECORD).read_bytes() == raw
    manager.block_writes()
    contained = (manager.root / i.RECORD).read_bytes()
    assert u.finalize(manager, card)["current_write_mode"] == "WRITE_BLOCKED"
    assert (manager.root / i.RECORD).read_bytes() == contained


@pytest.mark.parametrize("cut", ["before", "after"])
def test_finalize_interruption_reenters_without_second_receipt(upgrade_ready, monkeypatch, cut):
    manager, _, gateway, receipt, _, card = upgrade_ready
    first = upgrade_first(upgrade_ready)
    original = manager.save
    def crash(value, **kwargs):
        if kwargs["intent"] == i.WriteIntent.V2_UPGRADE_FINALIZE:
            if cut == "after": original(value, **kwargs)
            raise RuntimeError("ISOLATED_TERMINAL_CUT")
        return original(value, **kwargs)
    monkeypatch.setattr(manager, "save", crash)
    with pytest.raises(RuntimeError, match="ISOLATED_TERMINAL_CUT"):
        u.finalize(manager, card)
    monkeypatch.setattr(manager, "save", original)
    assert u.finalize(manager, card)["status"] == ("UPGRADE_FINALIZED" if cut == "before" else "ALREADY_FINALIZED")
    assert len(gateway.write_loop.store.by_receipt_id(first["receipt_id"])) == 1


def test_unrelated_receipt_and_late_scope_are_denied(upgrade_ready):
    from test_receipt_gateway import make_receipt
    manager, _, gateway, _, _, card = upgrade_ready
    u.admit(manager, card)
    wrong = gateway.submit_engineering_receipt(make_receipt(gateway, task_id="WRONG-UPGRADE-RECEIPT"), transport="CLI")
    assert wrong["ingestion_status"] == "REJECTED"
    manager.block_writes()
    raw = (manager.root / i.RECORD).read_bytes()
    assert manager.read()["upgrade"]["stage"] == "REVOKED"
    manager.block_writes(expected_rollout_operation_id=u.operation(card))
    assert (manager.root / i.RECORD).read_bytes() == raw


def test_new_terminal_enrol_and_old_completion_only_refusal(upgrade_ready, monkeypatch):
    from console_runtime import restart_policy as p
    from test_installation_consistency import plant
    manager, _, _, _, _, card = upgrade_ready
    upgrade_first(upgrade_ready)
    u.finalize(manager, card)
    completed = manager.read()
    tasks = {x["name"]: {"identity": x["identity"], "enabled": True}
             for x in completed["guard"]["generation"]["tasks"].values()}
    monkeypatch.setattr(manager.scheduler, "observe", lambda name: tasks.get(name))
    old_only = copy.deepcopy(completed)
    del old_only["upgrade"]
    plant(manager, old_only)
    with pytest.raises(i.InstallationError, match="RESTART_TERMINAL_BINDING_CHANGED"):
        p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))
    plant(manager, completed)
    assert p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))["status"] == "ENROLLED"
    enrolled = manager.read()
    assert enrolled["restart_policy"]["binding"]["completion"] == u.digest(completed["upgrade"]["completion"])
    assert enrolled["rollout_completion"] == card["source_record"]["rollout_completion"]
    assert p.terminal_history(manager, enrolled) == completed["upgrade"]["completion"]


@pytest.mark.parametrize("attack", ["card", "old_completion", "new_completion", "target", "pending", "guard", "token"])
def test_active_upgrade_fields_cannot_be_smuggled(upgrade_ready, attack):
    manager = upgrade_ready[0]
    before = manager.read()
    after = u.revised(before, stage="REVOKED")
    after["guard"]["mode"] = "WRITE_BLOCKED"
    after["pending"] = u.stop_pending(before)
    if attack == "card": after["upgrade"]["card"]["authorization_ref"] = "REPLACED"
    elif attack == "old_completion": after["rollout_completion"]["boot"] = "REPLACED"
    elif attack == "new_completion": after["upgrade"]["completion"] = {"forged": True}
    elif attack == "target": after["current"]["selection_id"] = "e" * 32
    elif attack == "pending": after["pending"] = None
    elif attack == "guard": after["guard"]["mode"] = "V2_WRITABLE"
    else: after["upgrade"]["first_write"] = {"forged": True}
    with pytest.raises(i.InstallationError):
        i.authorize_control_write(i.WriteIntent.V2_UPGRADE_REVOKE, before, after)


def test_exact_forward_taxonomy_and_manifest():
    root = Path(__file__).resolve().parents[2]
    directory = root / "tests/fixtures/c4"
    manifest = json.loads((directory / "committed-v2-upgrade-manifest-v1.json").read_bytes())
    for item in manifest["files"]:
        assert hashlib.sha256((directory / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    overlay = json.loads((directory / "committed-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
    names = [x.name for x in i.RUNTIME_WRITE_INTENTS]
    assert names[:63] == overlay["target_members_in_order"]
    assert names[:49] == overlay["base_members_in_order"]
    assert names[49:63] == list(u.INTENTS) == overlay["added_members"]
    successor = json.loads((directory / "tasks-ready-successor-forward-taxonomy-v1.json").read_bytes())
    assert names[:65] == successor["target_members_in_order"]
    assert len(names[:65]) == 65
    assert successor["target"] == {**i.RUNTIME_TAXONOMY_TARGET, "production": 62, "enum_members": 65}
    for name in u.INTENTS:
        assert i._WRITE_INTENT_POLICY[getattr(i.WriteIntent, name)][0]["projection"] == u.PROJECTIONS[name]


@pytest.mark.parametrize("file_id", [9007199254740992, 16607023626281763, 18446744073709551615])
def test_native_historical_file_identity_is_lossless_and_type_bound(file_id):
    from runtime.jcs import JcsNumberDomainError
    card = {"source_record": {"rollout_handoff": {"proof": {
        "store_token": {"store_file_identity": [42, file_id]}}}}}
    with pytest.raises(JcsNumberDomainError):
        u.digest(card)
    original = u.control_digest(card)
    assert u.control_digest(json.loads(json.dumps(card))) == original
    changed = copy.deepcopy(card)
    slot = changed["source_record"]["rollout_handoff"]["proof"]["store_token"]
    slot["store_file_identity"][1] = file_id + 1
    assert u.control_digest(changed) != original
    slot["store_file_identity"][1] = str(file_id)
    assert u.control_digest(changed) != original
    assert u.operation(card) == original[:32]


def test_native_history_commitment_rejects_non_json_numbers():
    with pytest.raises(ValueError):
        u.control_digest({"historical": float("nan")})


def test_role_and_management_readiness_never_borrow_controller_ownership(tmp_path, monkeypatch):
    from types import SimpleNamespace, MethodType
    manager = SimpleNamespace(root=tmp_path)
    manager.observe_v2 = MethodType(i.Installation.observe_v2, manager)
    record = {"upgrade": {"attempt": {"incarnation": "x"}, "operation_id": "op"}}
    runtime = {"incarnation": "x"};intent = {"operation_id": "op", "status": "LAUNCH_COMPLETE"}
    monkeypatch.setattr(i, "read_record", lambda p: runtime if p.name == i.RUNTIME_RECORD_V2 else intent)
    monkeypatch.setattr(i, "launch_matches", lambda *args: True)
    calls = []
    def observe(m, r, *, launch_readiness=False):
        calls.append(launch_readiness)
        assert intent["status"] == "LAUNCH_COMPLETE" or launch_readiness
        return {"status": "RUNNING"}
    monkeypatch.setattr(i, "observe_controller_child", observe)
    assert u.require_runtime(manager, record) == runtime
    assert calls == [False]
    # The only pending-launch call must prove the retained controller owner.
    manager._runtime_owner = object();manager._controller_identity = object()
    checked = []
    manager._retained_owner = lambda *args: checked.append(args)
    intent["status"] = "LAUNCH_PENDING"
    assert u.require_runtime(manager, record, launch_readiness=True) == runtime
    assert checked == [(manager._runtime_owner, manager._controller_identity)]
    assert calls == [False, True]


def test_b4a_inspectable_policy_names_upgrade_history_class():
    from console_runtime import restart_policy
    for name in restart_policy.INTENTS:
        entry = i._WRITE_INTENT_POLICY[getattr(i.WriteIntent, name)][0]
        assert "V2_UPGRADE" in entry["sources"]
        assert "V2_UPGRADE" in entry["target"]


def test_old_retirement_extra_containment_cannot_be_consumed(source):
    manager = source[0]
    card = card_for(manager)
    reserved = reservation(manager.read(), card)
    u.source_retirement_boundary(reserved, card, {"runtime": {"fixture": True}})
    reserved["guard"]["revision"] += 1
    u.source_retirement_boundary(reserved, card, {"runtime": None})
    with pytest.raises(i.InstallationError, match="UPGRADE_SOURCE_AUTHORITY_AMBIGUOUS"):
        u.source_retirement_boundary(reserved, card, {"runtime": {"fixture": True}})
    reserved["guard"]["revision"] += 1
    assert not u.bridge(reserved, card)
    with pytest.raises(i.InstallationError, match="UPGRADE_RESERVATION_CHANGED"):
        u.source_retirement_boundary(reserved, card, {"runtime": None})


@pytest.mark.parametrize("state", ["dead", "live", "reused"])
def test_independent_manager_proves_old_controller_death_without_owner_field(tmp_path, monkeypatch, state):
    from types import SimpleNamespace
    from console_runtime.same_selection_recovery import require_dead_child
    manager = SimpleNamespace(root=tmp_path)
    owner = {"pid": 12345, "creation_time": 134348450285000000,
             "executable": str(tmp_path / "pythonw.exe"), "owner_sid": "S-1-5-21-FIXTURE"}
    record = {"current": {"port": 19373, "selection_id": "a" * 32,
                          "artifact": {"archive_sha256": "b" * 64}}}
    intent = {"selection_id": record["current"]["selection_id"],
              "application_artifact": record["current"]["artifact"], "controller_identity": owner}
    monkeypatch.setattr(i, "read_record", lambda path: intent if path.name == i.LAUNCH_INTENT else None)
    monkeypatch.setattr(i.windows, "listener_pids", lambda port: [])
    class Handle:
        def __init__(self, pid): assert pid == owner["pid"]
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def identity(self): return {**owner, "creation_time": 1} if state == "reused" else owner
        def exited(self): return state == "dead"
    monkeypatch.setattr(i.windows, "ProcessHandle", Handle)
    if state == "dead":
        assert require_dead_child(manager, record)[i.LAUNCH_INTENT] == intent
    else:
        with pytest.raises(i.InstallationError, match="RESTART_PID_REUSED" if state == "reused" else "RESTART_OLD_CONTROLLER_ALIVE"):
            require_dead_child(manager, record)


def test_zero_effect_request_resumes_same_operation_and_real_receipt(upgrade_ready, monkeypatch):
    manager, path, gateway, receipt, canonical, card = upgrade_ready
    u.admit(manager, card)
    original = gateway.write_loop.intake_agent_report
    def fail_before_candidate(*args, **kwargs):
        raise RuntimeError("ISOLATED_BEFORE_CANDIDATE_EFFECT")
    monkeypatch.setattr(gateway.write_loop, "intake_agent_report", fail_before_candidate)
    with pytest.raises(RuntimeError, match="ISOLATED_BEFORE_CANDIDATE_EFFECT"):
        gateway.submit_engineering_receipt(receipt, transport="CLI")
    interrupted = manager.read()
    assert interrupted["guard"]["mode"] == "WRITE_BLOCKED"
    assert manager.first_write_effect(interrupted) == "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT"
    operation_id = interrupted["pending"]["id"]
    old_attempt = interrupted["upgrade"]["first_write"]["bound_attempt_id"]
    tasks = {x["name"]: {"identity": x["identity"], "enabled": True,
        "state": 4, "instances": [{"engine_pid": 42}]} for x in interrupted["guard"]["generation"]["tasks"].values()}
    monkeypatch.setattr(manager.scheduler, "observe", lambda name: tasks.get(name))
    monkeypatch.setattr(manager.scheduler, "enable", lambda *args: None)
    # This fixture supplies synthetic tasks; native task XML/identity is covered
    # by the separate private-artifact chain. Keep receipt and control writers real.
    monkeypatch.setattr(u, "assert_target_tasks", lambda *args, **kwargs: None)
    assert u.resume(manager, card)["mutation_performed"] is True
    ready = manager.read()
    assert ready["pending"]["id"] == operation_id
    assert ready["upgrade"]["first_write"]["bound_attempt_id"] is None
    assert ready["upgrade"]["stage"] == "ADMISSION_OPEN"
    monkeypatch.setattr(gateway.write_loop, "intake_agent_report", original)
    result = gateway.submit_engineering_receipt(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    assert manager.read()["upgrade"]["first_write"]["bound_attempt_id"] != old_attempt
    assert u.finalize(manager, card)["status"] == "UPGRADE_FINALIZED"
    terminal_bytes = (manager.root / i.RECORD).read_bytes()
    assert u.resume(manager, card)["mutation_performed"] is False
    assert (manager.root / i.RECORD).read_bytes() == terminal_bytes
    from test_rollout_finalization import exact
    exact(gateway, result, canonical)
