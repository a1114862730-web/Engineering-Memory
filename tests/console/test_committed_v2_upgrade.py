"""Upgrade authority boundaries, preserving real approved receipt history."""
import ast
import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path
import pytest
from test_management_owner_admission import carrier_interface_world


def _history_git(*args):
    """Only read existing historical objects; an isolated source copy needs no .git."""
    if not args or args[0] not in ("show", "archive"):
        raise RuntimeError("READ_ONLY_HISTORY_OPERATION_REQUIRED")
    root = os.environ.get("EMH_TEST_GIT_OBJECT_ROOT")
    command = ["git"]
    if root:
        if not Path(root).is_absolute() or not (Path(root) / ".git").exists():
            raise RuntimeError("READ_ONLY_HISTORY_OBJECT_ROOT_INVALID")
        command += ["-C", root]
    return subprocess.check_output([*command, *args])


def test_carrier_old_normal_qualification_still_reads_original_route():
    from console_runtime import normal_owner_authority as personal
    from types import SimpleNamespace
    hits=[]
    def read():
        hits.append('legacy-read');raise RuntimeError('LEGACY_QUALIFICATION_ROUTE')
    assert personal._ACTIVE.get() is None
    with pytest.raises(RuntimeError,match='LEGACY_QUALIFICATION_ROUTE'):
        u.qualify(SimpleNamespace(read=read),{'schema':u.NORMAL_CARD_VERSION},child=False)
    assert hits==['legacy-read']


@pytest.mark.parametrize('management_bound',[False,True])
def test_carrier_private_context_model_cannot_bypass_real_runtime(carrier_interface_world,management_bound):
    """Context structure is modeled; actual qualification must still refuse."""
    from console_runtime import normal_owner_authority as personal, normal_target_handoff as h
    from types import SimpleNamespace
    manager,card=carrier_interface_world
    task={'task_id':'a'*32,'card':card,'card_digest':u.control_digest(card),'effects':['RESERVE_SOURCE']}
    store=SimpleNamespace(manager=manager,held=True,task=lambda _id:task)
    execution=i._execution_identity()
    active=personal._ACTIVE.set((store,task,'RESERVE_SOURCE',execution))
    bound=None
    if management_bound:
        bound=personal._MANAGEMENT.set({'manager':manager,'card':card,'execution':execution,'physical':personal.physical(manager.root),
            'proof':{'model_only':True,'not_qualified':True}})
    try:
        with pytest.raises(i.InstallationError,match='PERSONAL_PRIVATE_MANAGEMENT_RUNTIME_REQUIRED' if management_bound else 'PERSONAL_MANAGEMENT_CONTEXT_CHANGED'):
            u.qualify(manager,h.normal_projection(card),child=True)
    finally:
        personal._ACTIVE.reset(active)
        if bound is not None:personal._MANAGEMENT.reset(bound)


def test_carrier_projection_model_is_bound_to_full_card(carrier_interface_world):
    from console_runtime import normal_owner_authority as personal,normal_target_handoff as handoff
    from types import SimpleNamespace
    manager,card=carrier_interface_world
    task={'task_id':'a'*32,'card':card,'card_digest':u.control_digest(card),'effects':['RESERVE_SOURCE']}
    execution=i._execution_identity();store=SimpleNamespace(manager=manager,held=True,task=lambda _id:task)
    active=personal._ACTIVE.set((store,task,'RESERVE_SOURCE',execution))
    bound=personal._MANAGEMENT.set({'manager':manager,'card':card,'execution':execution,'physical':personal.physical(manager.root),'proof':{'model_only':True}})
    try:
        projected=handoff.normal_projection(card);projected['nonce']='0'*32
        with pytest.raises(i.InstallationError,match='PERSONAL_MANAGEMENT_PROJECTION_CHANGED'):
            u.qualify(manager,projected,child=True)
    finally:
        personal._ACTIVE.reset(active);personal._MANAGEMENT.reset(bound)
import sys
ROOT = Path(__file__).resolve().parents[2]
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
    raw = _history_git("show", "7c11833e8d8de0623ac722bf0002cac07450d965:console/console_runtime/installation.py")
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

class NormalScheduler:
    """Synthetic Task service only. Product XML identities and transitions are real."""
    def __init__(self):
        self.tasks, self.calls = {}, []

    def plan(self, xml):
        return {"identity": hashlib.sha256(xml.encode()).hexdigest()}

    def observe(self, name):
        return copy.deepcopy(self.tasks.get(name))

    def register(self, name, xml, expected_identity=None):
        import xml.etree.ElementTree as ET
        if (self.tasks.get(name) or {}).get("identity") != expected_identity:
            raise i.InstallationError("TASK_OWNERSHIP_CONFLICT")
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        actions = []
        for action in ET.fromstring(xml).findall("t:Actions/t:Exec", ns):
            actions.append({"path": action.findtext("t:Command", namespaces=ns),
                "arguments": i.windows.split_command('"placeholder" ' + action.findtext("t:Arguments", "", ns))[1:]})
        self.calls.append(("register", name))
        self.tasks[name] = {"identity": self.plan(xml)["identity"], "enabled": False,
                            "state": 3, "instances": [], "xml": xml, "actions": actions}

    def enable(self, name, identity, enabled):
        if (self.tasks.get(name) or {}).get("identity") != identity:
            raise i.InstallationError("TASK_OWNERSHIP_CONFLICT")
        self.calls.append(("enable", name))
        self.tasks[name]["enabled"] = enabled

    def start(self, name, identity):
        assert self.tasks[name]["identity"] == identity and self.tasks[name]["enabled"]
        self.calls.append(("start", name))
        self.tasks[name].update(state=4, instances=[{"engine_pid": 700 + len(self.calls)}])


def normal_card_world(world, tunnel, monkeypatch):
    """Real NORMAL authority, two real Receipts, manifests and history; OS carrier is a fixture."""
    import shutil
    manager, roots, gateway = world
    source = manager.read()
    old = Path(source["current"]["roots"]["install_root"])
    target_hash = hashlib.sha256(b"isolated-normal-target").hexdigest()
    target = manager.root / "artifacts" / target_hash
    shutil.copytree(old, target)
    manifest = json.loads((target / "runtime-manifest.json").read_bytes())
    manifest["source"] = {"repository": "Engineering-Memory", "commit": "e" * 40, "tree": "f" * 40}
    manifest["production_generation_contract"] = i.generations.build_artifact_contract(
        source=manifest["source"], files=manifest["files"], application_identity=manifest["application_identity"])
    raw = json.dumps(manifest, sort_keys=True).encode()
    (target / "runtime-manifest.json").write_bytes(raw)
    scheduler = NormalScheduler()
    scheduler.tasks[source["current"]["task_name"]] = {
        "identity": source["current"]["task_identity"], "enabled": True, "state": 3, "instances": []}
    manager.scheduler = scheduler
    monkeypatch.setattr(i.windows, "Scheduler", lambda: scheduler)
    # Only the private executable/module/image qualification is substituted. The
    # actual source artifact directory, NORMAL proof, writer and history are not.
    monkeypatch.setattr(u, "qualify", lambda *_a, **_k: {"qualification": "ISOLATED_CARRIER_SUBSTITUTE"})
    from tools.sqlite_restore_lab import receipt_for
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    receipt = receipt_for("normal-target-first")
    normalized, _ = normalize_receipt(receipt)
    card = {"schema": u.NORMAL_CARD_VERSION, "nonce": "d" * 32, "owner_sid": source["owner_sid"],
        "control_root": str(manager.root), "source_control_sha256": i.artifacts.digest_file(manager.root / i.RECORD),
        "source_record": source, "carrier": {"source_root": str(ROOT), "source_commit": "e" * 40,
            "source_tree": "f" * 40, "archive_path": str(manager.root / "synthetic.zip"),
            "archive_sha256": target_hash, "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "descriptor_path": str(manager.root / "synthetic-descriptor.json"), "descriptor_sha256": "d" * 64},
        "release_order": source["release_floor"] + 1,
        "first_request": {"receipt_id": normalized["receipt_id"],
            "request_fingerprint": hashlib.sha256(canonical_json(normalized).encode()).hexdigest()},
        "authorization_ref": "ISOLATED_NORMAL_VERTICAL_SLICE",
        "normal_source": u.normal_source_plan(manager, tunnel)}
    return card, receipt


def prepare_normal_runtime(world, tunnel, monkeypatch):
    card, receipt = normal_card_world(world, tunnel, monkeypatch)
    manager = world[0]
    u.reserve(manager, card)
    u.retire_and_bind(manager, card)
    u.migrate_tasks(manager, card)
    return card, receipt


@pytest.fixture
def normal_source_world(tmp_path, monkeypatch):
    from test_setup_first_write import forward_world
    world, tunnel = forward_world(tmp_path, monkeypatch)
    card, receipt = normal_card_world(world, tunnel, monkeypatch)
    return world, tunnel, card, receipt


def test_normal_reserve_is_atomic_and_consumes_only_bound_local_authority(normal_source_world):
    world, _, card, _ = normal_source_world
    manager = world[0]
    old = manager.read()
    assert manager.scheduler.observe(old["current"]["task_name"])["enabled"]
    assert u.preflight(manager, card)["mutation_performed"] is False
    u.reserve(manager, card)
    new = manager.read()
    assert u.bridge(new, card) and "local_write" not in new["guard"]
    assert new["current"] == old["current"] and new["guard"]["production"] == old["guard"]["production"]
    assert new["guard"]["mode"] == "WRITE_BLOCKED" and new["pending"]["retirement"] == {}
    assert "rollout_completion" not in new and "generation" not in new["guard"]
    assert card["source_record"]["guard"]["local_write"] == old["guard"]["local_write"]


@pytest.mark.parametrize("attack", ["owner", "nonce", "history", "old_request", "roles", "runtime"])
def test_normal_card_or_source_change_is_zero_write(normal_source_world, attack):
    world, _, card, _ = normal_source_world
    manager = world[0]
    before = (manager.root / i.RECORD).read_bytes()
    card = copy.deepcopy(card)
    if attack == "owner": card["owner_sid"] = "foreign-owner"
    elif attack == "nonce": card["nonce"] = card["source_record"]["guard"]["local_write"]["operation_id"]
    elif attack == "history": card["normal_source"]["history"]["prefix"]["digest"] = "e" * 64
    elif attack == "old_request":
        old = card["normal_source"]["history"]["candidates"][0]
        card["first_request"] = {k: old[k] for k in ("receipt_id", "request_fingerprint")}
    elif attack == "roles": card["normal_source"]["roles"]["console"]["name"] = "foreign-task"
    else: card["normal_source"]["runtime"]["status"] = "UNKNOWN"
    with pytest.raises(i.InstallationError):
        u.reserve(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


def test_normal_retirement_requires_disabled_tasks_and_absent_roles(normal_source_world):
    world, _, card, _ = normal_source_world
    manager = world[0]
    u.reserve(manager, card)
    with pytest.raises(i.InstallationError, match="UPGRADE_SOURCE_TASK_NOT_RETIRED"):
        u.assert_retired(manager, manager.read(), card)
    u.retire_and_bind(manager, card)
    assert manager.read()["upgrade"]["stage"] == "TARGET_BOUND"
    assert not manager.scheduler.observe(card["source_record"]["current"]["task_name"])["enabled"]
    manager.scheduler.tasks[i.CONSOLE_TASK] = {"identity": "f" * 64, "enabled": False, "state": 3, "instances": []}
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match="UPGRADE_TASK_EFFECT_UNKNOWN"):
        u.migrate_tasks(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


def test_normal_real_d9_reader_and_manager_consume_reservation_without_revival(normal_source_world, tmp_path):
    """Execute the complete frozen d9 package; only its OS Task/identity observations are synthetic."""
    import io, tarfile, os
    world, _, card, _ = normal_source_world
    manager = world[0]
    u.reserve(manager, card)
    source = tmp_path / "d9"
    source.mkdir()
    archive = _history_git("archive", "d9d42ec77a143a1d6b1c5add3d684323baa3a2ac",
                          "console/console_runtime", "runtime", "ingestion", "schema")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for item in tar.getmembers():
            assert (source / item.name).resolve().is_relative_to(source.resolve())
        tar.extractall(source, filter="data")
    driver = source / "old-manager-test.py"
    driver.write_text("""import contextlib,json,pathlib,sys,hashlib
from console_runtime import installation as old
root=pathlib.Path(sys.argv[1])
raw=json.loads((root/old.RECORD).read_bytes())
old.windows.current_sid=lambda:raw['owner_sid']
old.windows.path_guard=lambda *_a,**_k:contextlib.nullcontext()
old.windows.listener_pids=lambda _p:[]
class Tasks:
 def __init__(self): self.row={'identity':raw['current']['task_identity'],'enabled':True,'state':3,'instances':[]}
 def observe(self,name): return dict(self.row)
 def enable(self,name,identity,value):
  if identity!=self.row['identity']: raise RuntimeError('TASK_IDENTITY_CHANGED')
  self.row['enabled']=value
manager=old.Installation(root,scheduler=Tasks())
observed=manager.read()
result=manager._resume_v2(timeout=1,expected_operation_id=observed['pending']['id'])
after=manager.read()
print(json.dumps({'result':result,'pending':after['pending'],'mode':after['guard']['mode'],
 'module':old.__file__,'source_hash':hashlib.sha256(pathlib.Path(old.__file__).read_bytes()).hexdigest()}))
""", encoding="utf-8")
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
    env.update(PYTHONPATH=str(source / "console") + os.pathsep + str(source),
               PYTHONDONTWRITEBYTECODE="1", TMP=str(tmp_path), TEMP=str(tmp_path))
    run = subprocess.run([sys.executable, "-B", str(driver), str(manager.root)], cwd=source,
                         env=env, capture_output=True, text=True, timeout=25)
    assert run.returncode == 0, run.stderr
    evidence = json.loads(run.stdout)
    assert Path(evidence["module"]).resolve() == source / "console/console_runtime/installation.py"
    assert evidence["source_hash"] == "df3f29a0312ae2d41b2b2146050281eeca08ad4c1fe57e8ce8e498c48be855e2"
    assert evidence["result"]["status"] == "INSTALLED_STOPPED"
    assert evidence["pending"] is None and evidence["mode"] == "WRITE_BLOCKED"
    before = (manager.root / i.RECORD).read_bytes()
    assert u.status(manager, card)["status"] == "BLOCKED"
    for action in (u.reserve, u.resume, u.retire_and_bind):
        with pytest.raises(i.InstallationError):
            action(manager, card)
        assert (manager.root / i.RECORD).read_bytes() == before
    assert "local_write" not in manager.read()["guard"] and "upgrade" not in manager.read()


@pytest.mark.parametrize("cut", ["before", "after"])
def test_normal_reserve_response_loss_reads_same_operation(normal_source_world, monkeypatch, cut):
    world, _, card, _ = normal_source_world
    manager = world[0]
    save = manager.save
    def interrupted(record, **kw):
        if kw["intent"] == i.WriteIntent.V2_NORMAL_UPGRADE_RESERVE:
            if cut == "after": save(record, **kw)
            raise RuntimeError("NORMAL_RESERVE_RESPONSE_LOSS")
        return save(record, **kw)
    monkeypatch.setattr(manager, "save", interrupted)
    with pytest.raises(RuntimeError, match="NORMAL_RESERVE_RESPONSE_LOSS"):
        u.reserve(manager, card)
    monkeypatch.setattr(manager, "save", save)
    if cut == "before":
        assert manager.read() == card["source_record"]
        u.reserve(manager, card)
    assert u.bridge(manager.read(), card)
    assert manager.read()["pending"]["id"] == u.operation(card)


def test_normal_history_survives_append_and_compaction(normal_source_world, monkeypatch):
    from tools.sqlite_restore_lab import receipt_for
    from console_runtime import candidate_store as stores
    world, _, card, _ = normal_source_world
    manager, roots, gateway = world
    monkeypatch.setattr(stores, "_COMPACTION_DELTA_RECORDS", 1)
    result = gateway.receipts.submit(receipt_for("normal-later-business"), transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED"
    assert u.source_history(manager, card) == card["normal_source"]["history"]
    assert stores.CandidateStore(roots.candidate_store_path, read_only=True).all()
    assert u.source_history(manager, card) == card["normal_source"]["history"]
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match="NORMAL_UPGRADE_SOURCE_PROOF_CHANGED"):
        u.reserve(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


from test_setup_first_write import forward_runtime


@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_normal_vertical_actual_controller_gateway_terminal_and_ordinary_history(forward_runtime, monkeypatch):
    from test_setup_first_write import _full_readback
    from tools.sqlite_restore_lab import receipt_for
    from console_runtime import candidate_store as stores
    f = forward_runtime
    manager, roots, gateway = f["world"]
    card, receipt = f["normal_card"]
    source_history = copy.deepcopy(card["normal_source"]["history"])
    assert u.resume(manager, card)["status"] == "ADMISSION_OPEN"
    result = gateway.receipts.submit(receipt, transport="CLI")
    _full_readback(roots, gateway, result)
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    assert u.finalize(manager, card)["status"] == "UPGRADE_FINALIZED"
    completed = manager.read()
    assert completed["upgrade"]["version"] == u.NORMAL_VERSION and "rollout_completion" not in completed
    assert completed["pending"] is None and completed["guard"]["mode"] == "V2_WRITABLE"
    assert u.terminal_history(manager, completed) == completed["upgrade"]["completion"]
    original = (manager.root / i.RECORD).read_bytes()
    assert u.finalize(manager, card)["status"] == "ALREADY_FINALIZED"
    assert (manager.root / i.RECORD).read_bytes() == original
    before_store = i.first_write_token(str(roots.candidate_store_path))
    monkeypatch.setattr(stores, "_COMPACTION_DELTA_RECORDS", 1)
    ordinary = gateway.receipts.submit(receipt_for("after-normal-upgrade"), transport="CLI")
    _full_readback(roots, gateway, ordinary)
    assert i.first_write_token(str(roots.candidate_store_path))["store_file_identity"] != before_store["store_file_identity"]
    assert u.source_history(manager, card) == source_history
    assert u.terminal_history(manager, manager.read()) == completed["upgrade"]["completion"]
    assert u.supported_source(manager.read()) == manager.read()
    # A real NORMAL descendant is the next source. Read qualification still
    # consumes the original semantic history after current-store compaction.
    import shutil
    next_card = card_for(manager)
    next_card["nonce"] = "9" * 32
    next_root = manager.root / "artifacts" / next_card["carrier"]["archive_sha256"]
    shutil.copytree(roots.install_root, next_root)
    manifest = json.loads((next_root / "runtime-manifest.json").read_bytes())
    manifest["source"] = {"repository": "Engineering-Memory", "commit": "1" * 40, "tree": "2" * 40}
    manifest["production_generation_contract"] = i.generations.build_artifact_contract(
        source=manifest["source"], files=manifest["files"], application_identity=manifest["application_identity"])
    raw = json.dumps(manifest, sort_keys=True).encode()
    (next_root / "runtime-manifest.json").write_bytes(raw)
    next_card["carrier"]["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
    assert u.preflight(manager, next_card)["status"] == "UPGRADE_PREFLIGHT_PASS"
    for previous in (source_history["candidates"][0], card["first_request"],
                     {"receipt_id": ordinary["receipt_id"], "request_fingerprint": "c" * 64}):
        replay = copy.deepcopy(next_card)
        replay["first_request"] = {k: previous[k] for k in ("receipt_id", "request_fingerprint")}
        before = (manager.root / i.RECORD).read_bytes()
        with pytest.raises(i.InstallationError, match="UPGRADE_NEW_REQUEST_REQUIRED"):
            u.preflight(manager, replay)
        assert (manager.root / i.RECORD).read_bytes() == before
    manager.block_writes()
    before = (manager.root / i.RECORD).read_bytes()
    assert u.finalize(manager, card)["current_write_mode"] == "WRITE_BLOCKED"
    assert (manager.root / i.RECORD).read_bytes() == before

def normal_running_observations(manager, monkeypatch):
    """Real source observation predicate; runtime files and Windows processes are OS inputs."""
    source = manager.read()
    selected = source["current"]
    owner = {"pid": 101, "creation_time": 1001,
        "executable": str(i._roots(selected).install_root / "pythonw.exe"), "owner_sid": source["owner_sid"]}
    child = {**owner, "pid": 102, "creation_time": 1002}
    incarnation = "e" * 32
    runtime = {"version": i.VERSION_V2, "controller": owner, "application": child,
        "incarnation": incarnation, "control_root": str(manager.root),
        "selection_id": selected["selection_id"], "launch_control_revision": 1,
        "controller_artifact": selected["artifact"], "application_artifact": selected["artifact"]}
    intent = {"operation_id": "f" * 32, "selection_id": selected["selection_id"],
        "application_artifact": selected["artifact"], "launch_incarnation": incarnation,
        "expected_child_spec": i.child_launch_spec(selected, manager.root, incarnation),
        "controller_identity": owner, "control_revision": 1, "status": "LAUNCH_COMPLETE"}
    legacy = {"version": i.VERSION, "selection_id": selected["selection_id"],
              "incarnation": incarnation, "process": child}
    for name, value in ((i.RUNTIME_RECORD_V2, runtime), (i.LAUNCH_INTENT, intent), (i.RUNTIME_RECORD, legacy)):
        i.atomic_record(manager.root / name, value)
    spec = i.controller_launch_spec(selected, manager.root)
    manager.scheduler.tasks[selected["task_name"]].update(state=4, instances=[{"engine_pid": 101}],
        actions=[{"path": spec[0], "arguments": spec[1:]}])
    alive = [True]
    class Process:
        def __init__(self, pid): self.pid, self.sid = pid, source["owner_sid"]
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def exited(self): return not alive[0]
        def identity(self): return copy.deepcopy(owner if self.pid == 101 else child)
    monkeypatch.setattr(i.windows, "ProcessHandle", Process)
    monkeypatch.setattr(i.windows, "listener_pids", lambda _p: [102] if alive[0] else [])
    monkeypatch.setattr(i.windows, "process_details", lambda pid: {
        "parent_pid": 999 if pid == 101 else 101,
        "argv": spec if pid == 101 else i.child_launch_spec(selected, manager.root, incarnation)})
    return alive


def test_normal_running_source_bound_cooperative_retirement(normal_source_world, monkeypatch):
    world, _, card, _ = normal_source_world
    manager = world[0]
    alive = normal_running_observations(manager, monkeypatch)
    assert manager.observe_v2(manager.read())["status"] == "RUNNING"
    card = copy.deepcopy(card)
    card["normal_source"]["runtime"] = u.normal_observation(manager, manager.read())
    u.reserve(manager, card)
    assert manager.read()["pending"]["retirement"]["incarnation"] == card["normal_source"]["runtime"]["incarnation"]
    original = manager.scheduler.enable
    def cooperative_exit(name, identity, value):
        original(name, identity, value)
        if name == card["source_record"]["current"]["task_name"] and value is False:
            assert u.bridge(manager.read(), card)
            alive[0] = False
            manager.scheduler.tasks[name].update(state=3, instances=[])
            for file in (i.RUNTIME_RECORD_V2, i.RUNTIME_RECORD, i.LAUNCH_INTENT):
                (manager.root / file).unlink()
    monkeypatch.setattr(manager.scheduler, "enable", cooperative_exit)
    u.retire_and_bind(manager, card)
    assert manager.read()["upgrade"]["stage"] == "TARGET_BOUND"


@pytest.mark.parametrize("attack", ["task", "late-reader", "runtime-owner", "pending", "retirement"])
def test_normal_retirement_drift_never_binds(normal_source_world, monkeypatch, attack):
    world, _, card, _ = normal_source_world
    manager = world[0]
    u.reserve(manager, card)
    if attack == "task":
        manager.scheduler.tasks[card["source_record"]["current"]["task_name"]]["identity"] = "f" * 64
    elif attack == "late-reader":
        manager.scheduler.tasks[i.CONSOLE_TASK] = {"identity": "f" * 64, "enabled": False, "state": 3, "instances": []}
    elif attack == "runtime-owner":
        monkeypatch.setattr(manager, "_assert_no_runtime_owner", lambda: u.error("RUNTIME_OWNER_STILL_ACTIVE"))
    else:
        from test_installation_consistency import plant
        record = manager.read()
        if attack == "pending": record["pending"] = None
        else: record["pending"]["retirement"] = {"process": {
            "pid": 102, "creation_time": 1002, "executable": str(manager.root / "foreign.exe"),
            "owner_sid": record["owner_sid"]}, "incarnation": "a" * 32}
        plant(manager, record)
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError):
        u.retire_and_bind(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize("cut", ["before", "after"])
def test_normal_task_response_loss_has_no_duplicate_effect(normal_source_world, monkeypatch, cut):
    world, _, card, _ = normal_source_world
    manager = world[0]
    u.reserve(manager, card)
    u.retire_and_bind(manager, card)
    register = manager.scheduler.register
    hit = []
    def lost(name, xml, expected_identity=None):
        if not hit:
            hit.append(name)
            if cut == "after": register(name, xml, expected_identity)
            raise RuntimeError("NORMAL_TASK_RESPONSE_LOSS")
        return register(name, xml, expected_identity)
    monkeypatch.setattr(manager.scheduler, "register", lost)
    with pytest.raises(RuntimeError, match="NORMAL_TASK_RESPONSE_LOSS"):
        u.migrate_tasks(manager, card)
    monkeypatch.setattr(manager.scheduler, "register", register)
    u.migrate_tasks(manager, card)
    assert manager.read()["upgrade"]["stage"] == "TASKS_READY"
    assert len([c for c in manager.scheduler.calls if c == ("register", hit[0])]) == 1


@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
@pytest.mark.parametrize("cut", ["before", "after"])
def test_normal_terminal_response_loss_preserves_one_effect(forward_runtime, monkeypatch, cut):
    manager, roots, gateway = forward_runtime["world"]
    card, receipt = forward_runtime["normal_card"]
    u.resume(manager, card)
    result = gateway.receipts.submit(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    assert manager.first_write_effect(manager.read()) == "ATTEMPT_BOUND_PRODUCT_EFFECT"
    save = manager.save
    def lost(record, **kw):
        if kw["intent"] == i.WriteIntent.V2_UPGRADE_FINALIZE:
            if cut == "after": save(record, **kw)
            raise RuntimeError("NORMAL_TERMINAL_RESPONSE_LOSS")
        return save(record, **kw)
    monkeypatch.setattr(manager, "save", lost)
    with pytest.raises(RuntimeError, match="NORMAL_TERMINAL_RESPONSE_LOSS"):
        u.finalize(manager, card)
    monkeypatch.setattr(manager, "save", save)
    assert u.finalize(manager, card)["status"] == ("UPGRADE_FINALIZED" if cut == "before" else "ALREADY_FINALIZED")
    assert len(gateway.write_loop.store.by_receipt_id(result["receipt_id"])) == 1
    assert u.verify(manager, card)["mutation_performed"] is False


@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_normal_wrong_request_revocation_and_late_finalizer(forward_runtime):
    from tools.sqlite_restore_lab import receipt_for
    manager, roots, gateway = forward_runtime["world"]
    card, receipt = forward_runtime["normal_card"]
    u.resume(manager, card)
    assert gateway.receipts.submit(receipt_for("foreign-normal-first"), transport="CLI")["ingestion_status"] == "REJECTED"
    manager.block_writes()
    before = (manager.root / i.RECORD).read_bytes()
    assert u.resume(manager, card)["status"] == "REVOKED"
    with pytest.raises(i.InstallationError):
        u.finalize(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_normal_restart_enrol_uses_actual_new_terminal(forward_runtime):
    from console_runtime import restart_policy as p
    manager, roots, gateway = forward_runtime["world"]
    card, receipt = forward_runtime["normal_card"]
    u.resume(manager, card)
    assert gateway.receipts.submit(receipt, transport="CLI")["ingestion_status"] == "ACCEPTED"
    u.finalize(manager, card)
    completed = manager.read()
    assert p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))["status"] == "ENROLLED"
    assert p.terminal_history(manager, manager.read()) == completed["upgrade"]["completion"]

def test_normal_planner_and_executor_share_v2_transfer_refusal(normal_source_world):
    world, _, card, _ = normal_source_world
    manager = world[0]
    s = manager.read()["current"]
    proposal = dict(archive=card["carrier"]["archive_path"],
        archive_sha256=card["carrier"]["archive_sha256"],
        manifest_sha256=card["carrier"]["manifest_sha256"], layout=s["layout"],
        data_root=s["roots"]["data_root"], run_root=s["roots"]["runtime_root"],
        config_root=s["roots"]["config_root"], release_order=card["release_order"],
        replaces=s["artifact"]["archive_sha256"])
    plan = manager.plan_transfer(**proposal)
    assert plan["status"] == "BLOCKED" and plan["reason_code"] == "V2_APPLICATION_SELECTION_REQUIRED"
    assert plan["installation_mutation"] is False
    with pytest.raises(i.InstallationError, match="V2_APPLICATION_SELECTION_REQUIRED"):
        manager.select(**proposal)
    assert u.preflight(manager, card)["status"] == "UPGRADE_PREFLIGHT_PASS"


def test_normal_forward_taxonomy_is_exact_and_preserves_predecessor():
    value = json.loads((ROOT / "tests/fixtures/c4/normal-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
    names = [x.name for x in i.RUNTIME_WRITE_INTENTS]
    assert value["target_members_in_order"] == names[:73]
    assert value["base_members_in_order"] == names[:71]
    assert names[71:73] == value["added_members"] == list(u.NORMAL_INTENTS)
    assert names[73:] == ["V2_NORMAL_COMPAT_BIND"]
    assert value["target"] == {**i.RUNTIME_TAXONOMY_TARGET, "production": 70, "enum_members": 73}
    assert i._WRITE_INTENT_POLICY[i.WriteIntent.V2_NORMAL_UPGRADE_RESERVE][0]["sources"] == ("V2_SETUP_WRITABLE",)
    assert i._WRITE_INTENT_POLICY[i.WriteIntent.V2_NORMAL_UPGRADE_BIND][0]["sources"] == ("V2_LEGACY_PENDING",)


# Exact correction oracle: real flows over declared OS/carrier fixtures.
import os
from test_setup_first_write import forward_runtime

def _correction_sha(raw):
    return hashlib.sha256(raw).hexdigest()

def _correction_snapshot(manager, roots):
    files = {}
    for p in sorted(manager.root.rglob("*")):
        if p.is_file() and not p.name.endswith((".lock", ".lck")) and "writer" not in p.name.lower():
            files[p.relative_to(manager.root).as_posix()] = {
                "bytes": p.stat().st_size, "sha256": _correction_sha(p.read_bytes())}
    for base, prefix in ((roots.data_root, "DATA"), (roots.run_root, "RUN"), (roots.config_root, "CONFIG")):
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.name.endswith((".lock", ".lck")) and "writer" not in p.name.lower():
                files[prefix + "/" + p.relative_to(base).as_posix()] = {
                    "bytes": p.stat().st_size, "sha256": _correction_sha(p.read_bytes())}
    return {"files": files, "control_sha256": _correction_sha((manager.root / i.RECORD).read_bytes()),
            "tasks": copy.deepcopy(manager.scheduler.tasks), "scheduler_calls": list(manager.scheduler.calls)}

def _correction_complete(forward_runtime):
    manager, roots, gateway = forward_runtime["world"]
    card, receipt = forward_runtime["normal_card"]
    u.resume(manager, card)
    result = gateway.receipts.submit(receipt, transport="CLI")
    assert result["ingestion_status"] == "ACCEPTED", result
    finalized = u.finalize(manager, card)
    assert finalized["status"] == "UPGRADE_FINALIZED", finalized
    assert not forward_runtime["errors"], forward_runtime["errors"]
    return manager, roots, card, result

def _correction_case(request, manager, roots, card, before, injected, injection):
    out = None
    exc = None
    try:
        out = u.verify(manager, card)
    except Exception as e:
        exc = {"type": type(e).__name__, "code": getattr(e, "code", None)}
    after = _correction_snapshot(manager, roots)
    evidence = {"test_id": request.node.nodeid, "phase": os.environ.get("EMH_CORRECTION_PHASE"),
        "source": {"path": u.__file__, "sha256": _correction_sha(Path(u.__file__).read_bytes())},
        "oracle": "direct verify return; current success requires history+artifact+runtime+write+stable",
        "injection": injection, "before_injection": before, "after_injection_before_verify": injected,
        "actual_return": out, "actual_exception": exc, "after_verify": after,
        "os_substitutes": ["synthetic Task/process/listener/ACL/native dependency/carrier inputs"],
        "real_layers": ["Installation.save/authorize/transition/CAS/lock", "real manifests/runtime records",
                        "real Receipt/Candidate/Canonical/history/convergence"],
        "excluded_transient_files": "writer locks and .lock/.lck; control/runtime/business are included",
        "not_covered": ["Native", "release", "old d9 recovery", "full second upgrade", "R6"]}
    folder = os.environ.get("EMH_CORRECTION_EVIDENCE")
    if folder:
        p = Path(folder) / ("CASE-" + _correction_sha(request.node.nodeid.encode())[:16] + ".json")
        p.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return out, exc, after

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_verify_correction_V01_healthy(forward_runtime, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, before, "NONE")
    assert exc is None
    assert result["verified_ok"] is True
    assert result["status"] == "UPGRADE_VERIFIED"
    assert result["verification_scope"] == "CURRENT_OBSERVATION"
    assert result["history"]["status"] == "HISTORY_VERIFIED"
    assert result["artifact"]["status"] == "CURRENT_ARTIFACT_VERIFIED"
    assert result["runtime"]["status"] == "CURRENT_RUNTIME_CONVERGED"
    assert result["write_surface"]["status"] == "CURRENT_WRITE_READY"
    assert result["snapshot"]["status"] == "STABLE"
    assert after == before

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_verify_correction_V02_stopped(forward_runtime, monkeypatch, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    task = manager.scheduler.tasks[manager.read()["current"]["task_name"]]
    task.update(state=3, instances=[])
    for name in (i.RUNTIME_RECORD_V2, i.RUNTIME_RECORD, i.LAUNCH_INTENT):
        (manager.root / name).unlink(missing_ok=True)
    monkeypatch.setattr(i.windows, "listener_pids", lambda _port: [])
    injected = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, injected,
                                        "Synthetic service stop: Task stopped/no instances; actual isolated runtime files removed")
    assert exc is None
    assert result["status"] != "UPGRADE_VERIFIED", "Stopped runtime must not be overall success"
    assert result["verified_ok"] is False
    assert result["history"]["status"] == "HISTORY_VERIFIED"
    assert result["runtime"]["status"] == "CURRENT_RUNTIME_NOT_CONVERGED"
    assert result["runtime"]["runtime_status"] == "INSTALLED_STOPPED"
    assert after == injected

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_verify_correction_V03_write_blocked(forward_runtime, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    manager.block_writes()
    injected = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, injected,
                                        "Explicit synthetic operator block_writes BEFORE verify; not a verify effect")
    assert exc is None
    assert result["status"] != "UPGRADE_VERIFIED", "Historical proof is not current write permission"
    assert result["verified_ok"] is False
    assert result["history"]["status"] == "HISTORY_VERIFIED"
    assert result["write_surface"]["status"] == "CURRENT_WRITE_BLOCKED"
    assert result["current_write_mode"] == "WRITE_BLOCKED"
    assert after == injected

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
@pytest.mark.parametrize("fault", ["task_identity", "runtime_incarnation"])
def test_verify_correction_V04_identity(forward_runtime, fault, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    if fault == "task_identity":
        manager.scheduler.tasks[i.CONSOLE_TASK]["identity"] = "9" * 64
    else:
        path = manager.root / i.RUNTIME_RECORD_V2
        raw = json.loads(path.read_bytes()); raw["incarnation"] = "9" * 32
        path.write_bytes(json.dumps(raw).encode())
    injected = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, injected, fault)
    assert exc is None
    assert result["status"] != "UPGRADE_VERIFIED", "Identity drift must not be overall success"
    assert result["verified_ok"] is False
    assert result["history"]["status"] == "HISTORY_VERIFIED"
    assert result["runtime"]["status"] == "CURRENT_RUNTIME_NOT_CONVERGED"
    assert after == injected

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
@pytest.mark.parametrize("fault", ["timeout", "missing_evidence", "task_observer_error"])
def test_verify_correction_V05_observer(forward_runtime, fault, monkeypatch, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    if fault == "timeout":
        def unavailable(*_a, **_kw): raise TimeoutError("synthetic observation timeout")
        monkeypatch.setattr(manager, "production_generation_status", unavailable)
    elif fault == "missing_evidence":
        monkeypatch.setattr(manager, "production_generation_status", lambda *_a, **_kw: {})
    else:
        observe = manager.scheduler.observe
        def unavailable(name):
            if name == i.CONSOLE_TASK: raise OSError("synthetic Task observer refusal")
            return observe(name)
        monkeypatch.setattr(manager.scheduler, "observe", unavailable)
    injected = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, injected, fault)
    assert exc is None
    assert result["status"] != "UPGRADE_VERIFIED", "Observer failure/missing evidence must not be success"
    assert result["verified_ok"] is False
    assert result["status"] == "UPGRADE_VERIFICATION_UNKNOWN"
    assert result["runtime"]["status"] == "UNKNOWN"
    assert result["history"]["status"] == "HISTORY_VERIFIED"
    assert after == injected

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
@pytest.mark.parametrize("fault", ["artifact", "history"])
def test_verify_correction_V06_corruption(forward_runtime, fault, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    path = (roots.install_root / "console/console_runtime/installation.py" if fault == "artifact"
            else roots.canonical_root / "events.jsonl")
    path.write_bytes(path.read_bytes() + b"CORRECTION_EXPLICIT_CORRUPTION")
    injected = _correction_snapshot(manager, roots)
    result, exc, after = _correction_case(request, manager, roots, card, before, injected, fault)
    assert result is None
    assert exc is not None
    assert exc["type"] in ("ArtifactVerificationError", "InstallationError", "JournalCorrupted", "JournalIntegrityError")
    assert after == injected

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
@pytest.mark.parametrize("fault", ["raw_control", "runtime_identity", "task_instance"])
def test_verify_correction_V07_changes_during_observation(forward_runtime, fault, monkeypatch, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    actual_observer = manager.observe_v2
    fired = []
    def changed(*a, **kw):
        value = actual_observer(*a, **kw)
        if not fired:
            if fault == "raw_control":
                path = manager.root / i.RECORD
                path.write_bytes(path.read_bytes() + b" ")
            elif fault == "runtime_identity":
                path = manager.root / i.RUNTIME_RECORD_V2
                raw = json.loads(path.read_bytes()); raw["incarnation"] = "9" * 32
                path.write_bytes(json.dumps(raw).encode())
            else:
                manager.scheduler.tasks[i.CONSOLE_TASK]["instances"][0]["engine_pid"] += 1
            fired.append(_correction_snapshot(manager, roots))
        return value
    monkeypatch.setattr(manager, "observe_v2", changed)
    injection = {"kind": fault, "window": "after real observation, during verify", "fired": fired}
    result, exc, after = _correction_case(request, manager, roots, card, before, before, injection)
    assert exc is None
    assert fired, "verify must actually perform the observation"
    assert result["verified_ok"] is False
    assert result["status"] == "UPGRADE_VERIFICATION_UNKNOWN"
    assert result["snapshot"]["status"] == "CHANGED"
    assert after == fired[-1], "Only explicit injected change is permitted"

@pytest.mark.parametrize("forward_runtime", ["normal-upgrade"], indirect=True)
def test_verify_correction_V08_repeat_no_effect(forward_runtime, request):
    manager, roots, card, _ = _correction_complete(forward_runtime)
    before = _correction_snapshot(manager, roots)
    outputs = []
    for _ in range(3):
        result, exc, after = _correction_case(request, manager, roots, card, before, before, "REPEATED_READ_ONLY")
        assert exc is None
        outputs.append(result)
        assert result["verified_ok"] is True
        assert result["mutation_performed"] is False
        assert after == before
    assert all(x["operation_id"] == outputs[0]["operation_id"] for x in outputs)


@pytest.mark.parametrize("branch", ["reserve", "bind"])
def test_normal_real_writer_positive(normal_source_world, branch):
    manager = normal_source_world[0][0]
    card = normal_source_world[2]
    original = (manager.root / i.RECORD).read_bytes()
    u.reserve(manager, card)
    reserved = (manager.root / i.RECORD).read_bytes()
    assert reserved != original
    assert u.bridge(manager.read(), card)
    if branch == "bind":
        u.retire_and_bind(manager, card)
        assert manager.read()["upgrade"]["stage"] == "TARGET_BOUND"
    evidence = {"branch": branch, "intent": "V2_NORMAL_UPGRADE_" + branch.upper(),
        "original_control_sha256": hashlib.sha256(original).hexdigest(),
        "reserved_control_sha256": hashlib.sha256(reserved).hexdigest(),
        "final_control_sha256": hashlib.sha256((manager.root / i.RECORD).read_bytes()).hexdigest(),
        "source": {"installation": i.__file__, "upgrade": u.__file__}}
    folder = os.environ.get("EMH_CORRECTION_EVIDENCE")
    if folder:
        (Path(folder) / ("NORMAL-" + branch + ".json")).write_text(
            json.dumps(evidence, indent=2), encoding="utf-8")

def _seam_status_tree(root):
    # Read-only SQLite connections may remove auxiliary WAL/SHM leaves.
    # Bind every durable control, Task fixture, journal and business file.
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()
            and not p.name.endswith(("-wal", "-shm"))}


def _seam_status_evidence(request, manager, before, result=None, error=None):
    module = Path(u.__file__).resolve()
    after = _seam_status_tree(manager.root.parent)
    value = {"test_id": request.node.name,
             "loaded_module": str(module),
             "loaded_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
             "control_root": str(manager.root.resolve()),
             "injected_state_before_call": before,
             "after_call": after, "return": result, "exception_code": error,
             "durable_bytes_unchanged": before == after,
             "substitutions": "Existing upgrade_ready/world OS, Scheduler, carrier and generation fixtures; actual status/validate/card/first-effect/control/Receipt/Canonical code"}
    request.node.user_properties.append(("seam_evidence", json.dumps(value)))
    return after


@pytest.mark.parametrize("stage", ["COMPLETE", "REVOKED"])
def test_seam_S01_S02_terminal_status_has_no_recovery_action(
        upgrade_ready, monkeypatch, request, stage):
    manager, _, _, _, _, card = upgrade_ready
    if stage == "COMPLETE":
        upgrade_first(upgrade_ready)
        assert u.finalize(manager, card)["status"] == "UPGRADE_FINALIZED"
    else:
        # Revocation is legal while the operation is active. Blocking an
        # already COMPLETE operation preserves its historical terminal stage.
        manager.block_writes()  # Explicit test injection, before observation.
    assert manager.read()["upgrade"]["stage"] == stage
    before = _seam_status_tree(manager.root.parent)
    def forbidden(*args, **kwargs):
        raise RuntimeError("STATUS_MUST_NOT_MUTATE")
    monkeypatch.setattr(manager, "save", forbidden)
    for name in ("start", "enable", "register"):
        monkeypatch.setattr(manager.scheduler, name, forbidden, raising=False)
    result = u.status(manager, card)
    after = _seam_status_evidence(request, manager, before, result)
    assert after == before
    assert result["status"] == stage
    assert result["operation_id"] == u.operation(card)
    assert result["first_write_effect"] == "TERMINAL_OR_REVOKED"
    assert result["mutation_performed"] is False
    assert result["next_action"] is None


@pytest.mark.parametrize("stage", ["READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND"])
def test_seam_S03_nonterminal_status_keeps_existing_action(
        upgrade_ready, request, stage):
    manager, _, _, _, _, card = upgrade_ready
    if stage == "ADMISSION_OPEN":
        u.admit(manager, card)
    elif stage == "ATTEMPT_BOUND":
        upgrade_first(upgrade_ready)
    before = _seam_status_tree(manager.root.parent)
    result = u.status(manager, card)
    after = _seam_status_evidence(request, manager, before, result)
    assert before == after and result["mutation_performed"] is False
    assert result["status"] == stage
    assert result["next_action"] == (
        "upgrade-finalize" if stage == "ATTEMPT_BOUND" else "upgrade-resume")


@pytest.mark.parametrize("reserved", [False, True])
def test_seam_S03_normal_reservation_and_diagnostic_are_preserved(
        normal_source_world, request, reserved):
    world, _, card, _ = normal_source_world
    manager = world[0]
    if reserved:
        u.reserve(manager, card)
    before = _seam_status_tree(manager.root.parent)
    result = u.status(manager, card)
    after = _seam_status_evidence(request, manager, before, result)
    assert before == after and result["mutation_performed"] is False
    assert result["next_action"] == (
        "upgrade-resume" if reserved else "INDEPENDENT_EFFECT_RECONCILIATION")
    assert result["status"] == ("SOURCE_RETIREMENT_RESERVED" if reserved else "BLOCKED")


@pytest.mark.parametrize("corruption", ["wrong_card", "missing_completion"])
def test_seam_S03_terminal_action_does_not_hide_invalid_identity(
        upgrade_ready, request, corruption):
    from test_installation_consistency import plant
    manager, _, _, _, _, card = upgrade_ready
    upgrade_first(upgrade_ready)
    u.finalize(manager, card)
    if corruption == "wrong_card":
        card = copy.deepcopy(card)
        card["nonce"] = "e" * 32
        expected = "UPGRADE_OPERATION_NOT_FOUND"
    else:
        image = manager.read()
        image["upgrade"]["completion"] = None
        plant(manager, image)  # Explicit corrupt input image, never a product effect.
        expected = "UPGRADE_COMPLETION_INVALID"
    before = _seam_status_tree(manager.root.parent)
    with pytest.raises(i.InstallationError) as error:
        u.status(manager, card)
    after = _seam_status_evidence(request, manager, before, error=error.value.code)
    assert error.value.code == expected
    assert after == before
