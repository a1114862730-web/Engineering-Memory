"""Personal OS-account delegation: real CLI, durable authority and control writer."""
import contextlib
import copy
import hashlib
import io
import json
import sys
import types
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import installation as i, normal_owner_authority as a
from console_runtime import owner_forward_permit as p, normal_target_handoff as h
from test_management_owner_admission import personal_world
from mca_test_environment import source_environment, private_case_root, bind_fixture_scheduler


@pytest.fixture(autouse=True)
def explicit_source_environment(monkeypatch):
    with source_environment(monkeypatch) as environment:
        yield environment


def cli(root, action, **kw):
    import os
    import time
    binding = p.source_lab_environment()
    scoped = binding is not None and Path(root).is_relative_to(binding.root)
    control = Path(root) / i.RECORD
    before = hashlib.sha256(control.read_bytes()).hexdigest() if scoped and control.is_file() else None
    argv = [action, "--control-root", str(root)]
    for k, v in kw.items():
        if v is True:
            argv.append("--" + k.replace("_", "-"))
        elif v is not False and v is not None:
            argv.extend(["--" + k.replace("_", "-"), str(v)])
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        code = i.main(argv)
    result = json.loads(stream.getvalue())
    if os.environ.get("NV_EVIDENCE_LOG"):
        after = hashlib.sha256(control.read_bytes()).hexdigest() if scoped and control.is_file() else None
        log = Path(os.environ["NV_EVIDENCE_LOG"]).with_name("OWNER_CALLS.jsonl")
        with log.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"action": action, "root": str(root), "utc_epoch": time.time(),
                "before_control_sha256": before, "after_control_sha256": after,
                "code": code, "result": result}) + "\n")
    return code, result


@pytest.fixture
def world(tmp_path, monkeypatch):
    manager, card, _ = personal_world(tmp_path, monkeypatch)
    bind_fixture_scheduler(monkeypatch, manager)
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card), encoding="utf-8")
    return manager, card, path


@pytest.fixture
def shared_personal(tmp_path, monkeypatch):
    """Explicit integration prerequisite, not a portable unit/world provider.

    These four fixed-e821 issuer tests retain their real artifact requirements.
    Unit card/route/lifetime tests use carrier_interface_world instead. Missing
    integration inputs fail visibly; no skip or qualification substitute exists.
    """
    import os
    required = ("MCA_TARGET_ROOT", "MCA_SOURCE_MANIFEST", "MCA_TEST_ROOT")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        pytest.fail("FIXED_E821_INTEGRATION_PREREQUISITE: " + ",".join(missing))
    manager, card, _ = personal_world(tmp_path, monkeypatch)
    path = private_case_root() / "card.json"
    path.write_text(json.dumps(card), encoding="utf-8")
    return manager, card, path


def approve(world, *, mode="PERSONAL_LOCAL", forward=False, seconds=3600):
    manager, card, path = world
    code, _ = cli(manager.root, "owner-policy-init", owner_mode=mode)
    assert code == 0
    code, grant = cli(manager.root, "owner-task-approve", execution_card=path,
                      allow_no_effect_forward=forward, first_use_seconds=seconds)
    return code, grant


def effect(world, task, phase="RESERVE_SOURCE"):
    return cli(world[0].root, "owner-task-continue", owner_task_id=task,
               owner_phase=phase)


def test_actual_account_cli_and_idempotent_continuation(world):
    manager, card, path = world
    before = (manager.root / i.RECORD).read_bytes()
    code, grant = approve(world)
    assert code == 0 and grant["owner_sid"] == a.host.current_sid()
    assert grant["issuer"]["kind"] == "OS_ACCOUNT_DELEGATED_LOCAL_EXECUTOR"
    assert grant["issuer"]["fresh_human_click_claimed"] is False
    code, result = effect(world, grant["task_id"])
    assert code == 0 and result["effect_status"] == "KNOWN_COMMITTED"
    after = (manager.root / i.RECORD).read_bytes()
    assert after != before and manager.read()["pending"]["id"] == grant["operation_id"]
    code, duplicate = effect(world, grant["task_id"])
    assert code == 0 and duplicate["mutation_performed"] is False
    assert (manager.root / i.RECORD).read_bytes() == after
    request = {"schema": a.REQUEST, "task_id": grant["task_id"], "effect": "RESERVE_SOURCE"}
    assert p.verify_production_permit(request, manager=manager)["status"] == "PERSONAL_DURABLE_TASK_VERIFIED"
    assert p.consume_production_permit(request, manager=manager)["mutation_performed"] is False


def test_first_window_not_renewed_by_repeat_approval(world, monkeypatch):
    manager, _, path = world
    code, grant = approve(world, seconds=1)
    assert code == 0
    monkeypatch.setattr(a, "time", types.SimpleNamespace(time=lambda: grant["issued_at"] + 7200))
    before = (manager.root / i.RECORD).read_bytes()
    code, repeated = cli(manager.root, "owner-task-approve", execution_card=path)
    assert code == 0 and repeated["first_use_expires_at"] == grant["first_use_expires_at"]
    code, denied = effect(world, grant["task_id"])
    assert code == 2 and denied["reason_code"] == "PERSONAL_FIRST_USE_EXPIRED"
    assert (manager.root / i.RECORD).read_bytes() == before


def test_bound_operation_continues_after_first_window(world, monkeypatch):
    code, grant = approve(world)
    assert code == 0 and effect(world, grant["task_id"])[0] == 0
    monkeypatch.setattr(a, "time", types.SimpleNamespace(time=lambda: grant["issued_at"] + 7200))
    code, bound = effect(world, grant["task_id"], "BIND_TARGET")
    assert code == 0 and bound["effect_status"] == "KNOWN_COMMITTED"
    current = world[0].read()
    assert current["current"]["artifact"]["archive_sha256"] == h.TARGET["archive_sha256"]
    assert current["pending"]["kind"] == "rollout"
    before = (world[0].root / i.RECORD).read_bytes()
    assert effect(world, grant["task_id"], "BIND_TARGET")[1]["mutation_performed"] is False
    assert (world[0].root / i.RECORD).read_bytes() == before


def test_revocation_preserves_committed_effect(world):
    _, grant = approve(world)
    assert effect(world, grant["task_id"])[0] == 0
    before = (world[0].root / i.RECORD).read_bytes()
    assert cli(world[0].root, "owner-task-revoke", owner_task_id=grant["task_id"])[0] == 0
    code, denied = effect(world, grant["task_id"], "BIND_TARGET")
    assert code == 2 and denied["reason_code"] == "PERSONAL_TASK_REVOKED"
    assert (world[0].root / i.RECORD).read_bytes() == before


def test_enterprise_and_request_flag_do_not_downgrade(world):
    before = (world[0].root / i.RECORD).read_bytes()
    code, denied = approve(world, mode="ENTERPRISE")
    assert code == 2 and denied["reason_code"] == "ENTERPRISE_OWNER_AUTHORITY_NOT_IMPLEMENTED"
    code, denied = cli(world[0].root, "owner-task-continue", owner_task_id="a"*32,
                       owner_mode="PERSONAL_LOCAL")
    assert code == 2 and denied["reason_code"] == "OWNER_MODE_IS_INSTALLATION_POLICY"
    assert (world[0].root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize("case", ["target", "owner", "scope", "physical_policy", "stored_task"])
def test_changed_bindings_reject(world, case):
    manager, card, path = world
    before = (manager.root / i.RECORD).read_bytes()
    if case in ("target", "owner"):
        changed = copy.deepcopy(card)
        if case == "target":
            changed["target_artifact"]["archive_sha256"] = "0" * 64
        else:
            changed["owner_sid"] = "a-different-account"
        path.write_text(json.dumps(changed), encoding="utf-8")
        code, result = approve(world)
        assert code == 2
    else:
        code, grant = approve(world)
        assert code == 0
        if case == "scope":
            with a.LocalAuthority(manager).locked() as store:
                store.db.execute("UPDATE tasks SET body=? WHERE id=?",
                                 (json.dumps({**grant, "effects": []}), grant["task_id"]))
        elif case == "stored_task":
            with a.LocalAuthority(manager).locked() as store:
                store.db.execute("UPDATE tasks SET digest=? WHERE id=?", ("0"*64, grant["task_id"]))
        else:
            policy_path = manager.root / "personal-owner/policy.json"
            policy = json.loads(policy_path.read_bytes())
            policy["physical_identity"]["file_id"] = "changed"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
        code, result = effect(world, grant["task_id"])
        assert code == 2
    assert (manager.root / i.RECORD).read_bytes() == before


def burn_before_control(world, monkeypatch):
    manager, _, _ = world
    code, grant = approve(world, forward=True)
    assert code == 0
    original = i.atomic_record
    def cut(path, value, **kw):
        if Path(path) == manager.root / i.RECORD:
            raise RuntimeError("TEST_BEFORE_CONTROL_PUBLICATION")
        return original(path, value, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(i, "atomic_record", cut)
        assert effect(world, grant["task_id"])[0] == 2
    return grant


def test_explicit_forward_retains_burned_history(world, monkeypatch):
    manager, card, path = world
    before = (manager.root / i.RECORD).read_bytes()
    old = burn_before_control(world, monkeypatch)
    assert (manager.root / i.RECORD).read_bytes() == before
    assert effect(world, old["task_id"])[1]["reason_code"] == "PERSONAL_CONSUMED_USE_INSPECT_ONLY"
    new_card = copy.deepcopy(card)
    new_card["nonce"] = "e" * 32
    path.write_text(json.dumps(new_card), encoding="utf-8")
    code, new = cli(manager.root, "owner-task-forward", owner_task_id=old["task_id"],
                    execution_card=path)
    assert code == 0 and new["parent_task_id"] == old["task_id"]
    assert new["operation_id"] != old["operation_id"]
    assert effect(world, new["task_id"])[0] == 0
    with a.LocalAuthority(manager).locked() as store:
        assert store.use(old["task_id"], "RESERVE_SOURCE") is not None
        assert store.db.execute("SELECT revoked FROM tasks WHERE id=?", (old["task_id"],)).fetchone()[0] == 1


def test_unknown_keeps_burned_and_never_retries(world, monkeypatch):
    manager, card, path = world
    old = burn_before_control(world, monkeypatch)
    control = manager.root / i.RECORD
    # Explicit attack injection, not an alleged effect of the product method.
    control.write_bytes(control.read_bytes() + b" ")
    injected = control.read_bytes()
    code, observed = cli(manager.root, "owner-task-inspect", owner_task_id=old["task_id"])
    assert code == 0 and observed["effect_status"] == "UNKNOWN"
    changed = copy.deepcopy(card); changed["nonce"] = "e" * 32
    path.write_text(json.dumps(changed), encoding="utf-8")
    code, denied = cli(manager.root, "owner-task-forward", owner_task_id=old["task_id"],
                       execution_card=path)
    assert code == 2 and denied["reason_code"] == "PERSONAL_FORWARD_EFFECT_NOT_PROVEN"
    assert control.read_bytes() == injected


def test_public_production_and_synthetic_issuer_remain_closed(world):
    code, grant = approve(world)
    assert code == 0
    with pytest.raises(p.OwnerPermitError, match="V2_OWNER_ISSUER_NOT_QUALIFIED"):
        p.consume_production_permit({"schema": a.REQUEST, "task_id": grant["task_id"],
                                     "effect": "RESERVE_SOURCE"})
    with pytest.raises(i.InstallationError, match="PERSONAL_DURABLE_TASK_CONTEXT_REQUIRED"):
        h.lab_reserve(world[0], world[1])
    assert world[0].read()["pending"] is None


# R1 worlds intentionally need no target tree, Task service, carrier or business.
@pytest.fixture
def policy_world(tmp_path):
    root = private_case_root() / "control"
    root.mkdir()
    (root / i.RECORD).write_bytes(a.encoded({
        "version": "EMH_INSTALLATION_SELECTION_V1", "owner_sid": a.host.current_sid(),
        "current": None, "pending": None, "release_floor": 0}))
    return i.Installation(root, scheduler=object())


def policy_expected(manager, mode="PERSONAL_LOCAL"):
    return {"schema": a.POLICY, "mode": mode, "owner_sid": a.host.current_sid(),
            "installation": str(manager.root), "physical_identity": a.physical(manager.root),
            "deployment": "MCA03_ISOLATED_DEVELOPMENT_ONLY"}


def seed_history(manager):
    import sqlite3
    policy = policy_expected(manager)
    task = {"schema": a.TASK, "task_id": "a"*32, "policy_digest": a.digest(policy),
            "owner_sid": a.host.current_sid()}
    use = {"task_id": "a"*32, "effect": "RESERVE_SOURCE", "history": "synthetic-burned-use"}
    db = sqlite3.connect(manager.root / "personal-owner/tasks.sqlite", isolation_level=None)
    try:
        db.execute("INSERT INTO tasks VALUES (?,?,?,1)", (task["task_id"], json.dumps(task), a.digest(task)))
        db.execute("INSERT INTO uses VALUES (?,?,?,?)", (task["task_id"], "RESERVE_SOURCE", json.dumps(use), a.digest(use)))
        db.execute("INSERT INTO starts VALUES (?,?,?)", (task["task_id"], "BIND_TARGET", "0"*64))
    finally:
        db.close()
    return task, use


def policy_files(folder):
    # Native fence metadata is expected to change when acquired; authority and
    # history payloads, including backups of injected damage, must not change.
    return {p.name: p.read_bytes() for p in folder.iterdir()
            if p.is_file() and p.name != "writer.lock"}


@pytest.mark.parametrize("legacy", [False, True])
def test_policy_matching_ready_preserves_nonempty_history(policy_world, legacy):
    import sqlite3
    manager = policy_world
    if legacy:
        # Explicit original three-table fixture; no issued authority is claimed.
        folder = manager.root / "personal-owner"
        folder.mkdir()
        (folder / "policy.json").write_bytes(a.encoded(policy_expected(manager)))
        db = sqlite3.connect(folder / "tasks.sqlite", isolation_level=None)
        try:
            for table in ("tasks", "uses", "starts"):
                db.execute("CREATE TABLE " + table + " (" + a._STORE_SQL[table] + ")")
        finally:
            db.close()
    else:
        a.initialize_policy(manager, "PERSONAL_LOCAL")
    task, use = seed_history(manager)
    folder = manager.root / "personal-owner"
    before = {p.name: p.read_bytes() for p in (folder / "tasks.sqlite", folder / "policy.json")}
    control = (manager.root / i.RECORD).read_bytes()
    result = a.initialize_policy(manager, "PERSONAL_LOCAL")
    assert result["status"] == "ISOLATED_INSTALLATION_POLICY_READY"
    with a.LocalAuthority(manager).locked() as store:
        assert store.task(task["task_id"], allow_revoked=True) == task
        assert store.use(task["task_id"], "RESERVE_SOURCE") == use
        assert store.db.execute("SELECT revoked FROM tasks").fetchall() == [(1,)]
        assert store.db.execute("SELECT before_sha FROM starts").fetchall() == [("0"*64,)]
    assert all((folder / name).read_bytes() == raw for name, raw in before.items())
    assert (manager.root / i.RECORD).read_bytes() == control


@pytest.mark.parametrize("damage", ["missing", "corrupt", "schema", "missing_policy"])
def test_policy_damaged_published_history_is_never_reset(policy_world, damage):
    import sqlite3
    manager = policy_world
    a.initialize_policy(manager, "PERSONAL_LOCAL")
    seed_history(manager)
    folder = manager.root / "personal-owner"
    dbpath = folder / "tasks.sqlite"
    # Preserve the full synthetic pre-injection history; only this test damages it.
    (folder / "history-before-injection.bin").write_bytes(dbpath.read_bytes())
    if damage == "missing":
        dbpath.rename(folder / "missing-store-preserved.sqlite")
    elif damage == "corrupt":
        dbpath.write_bytes(b"TEST-INJECTED-CORRUPTION")
    elif damage == "schema":
        db = sqlite3.connect(dbpath, isolation_level=None)
        try:
            db.execute("DROP TABLE uses")
        finally:
            db.close()
    else:
        (folder / "policy.json").rename(folder / "policy-preserved.json")
    injected = policy_files(folder)
    with pytest.raises(i.InstallationError):
        a.initialize_policy(manager, "PERSONAL_LOCAL")
    assert policy_files(folder) == injected


@pytest.mark.parametrize("change", ["mode", "owner", "physical"])
def test_policy_changed_identity_never_reinitializes(policy_world, change):
    manager = policy_world
    a.initialize_policy(manager, "PERSONAL_LOCAL")
    folder = manager.root / "personal-owner"
    mode = "ENTERPRISE" if change == "mode" else "PERSONAL_LOCAL"
    if change == "owner":
        control = json.loads((manager.root / i.RECORD).read_bytes())
        control["owner_sid"] = "S-1-5-21-1-2-3-1001"
        (manager.root / i.RECORD).write_bytes(a.encoded(control))
    elif change == "physical":
        path = folder / "policy.json"
        policy = json.loads(path.read_bytes())
        policy["physical_identity"]["file_id"] = "wrong"
        path.write_bytes(a.encoded(policy))
    before = policy_files(folder)
    with pytest.raises(i.InstallationError):
        a.initialize_policy(manager, mode)
    assert policy_files(folder) == before


@pytest.mark.parametrize("case", ["other_mode", "unexpected_schema", "history", "corrupt"])
def test_policy_unfinished_preparation_has_strict_scope(policy_world, case):
    import sqlite3
    manager = policy_world
    folder = manager.root / "personal-owner"
    folder.mkdir()
    stage = folder / ("tasks." + a.digest(policy_expected(manager)) + ".preparing.sqlite")
    if case == "corrupt":
        stage.write_bytes(b"CORRUPT-PREPARATION-IS-NOT-EMPTY")
    else:
        db = sqlite3.connect(stage, isolation_level=None)
        try:
            if case == "unexpected_schema":
                db.execute("CREATE TABLE unexpected (value TEXT)")
            elif case == "history":
                db.execute("CREATE TABLE tasks (" + a._STORE_SQL["tasks"] + ")")
                db.execute("INSERT INTO tasks VALUES ('old','{}','retained',1)")
        finally:
            db.close()
    raw = stage.read_bytes()
    with pytest.raises(i.InstallationError):
        a.initialize_policy(manager, "ENTERPRISE" if case == "other_mode" else "PERSONAL_LOCAL")
    assert stage.read_bytes() == raw and not (folder / "policy.json").exists()
    assert not (folder / "tasks.sqlite").exists()


def test_policy_empty_final_database_has_no_implicit_new_history(policy_world):
    manager = policy_world
    folder = manager.root / "personal-owner"
    folder.mkdir()
    path = folder / "tasks.sqlite"
    path.write_bytes(b"")
    with pytest.raises(i.InstallationError, match="PERSONAL_OWNER_STORE_WITHOUT_POLICY"):
        a.initialize_policy(manager, "PERSONAL_LOCAL")
    assert path.read_bytes() == b"" and not (folder / "policy.json").exists()


def test_policy_actual_cli_repeat_is_ready(policy_world, monkeypatch):
    # Only the Host Scheduler constructor is replaced; actual CLI/read/SID/ACL/locks remain.
    monkeypatch.setattr(i.windows, "Scheduler", lambda: object())
    code, first = cli(policy_world.root, "owner-policy-init", owner_mode="PERSONAL_LOCAL")
    assert code == 0 and first["status"] == "ISOLATED_INSTALLATION_POLICY_CREATED"
    code, second = cli(policy_world.root, "owner-policy-init", owner_mode="PERSONAL_LOCAL")
    assert code == 0 and second["status"] == "ISOLATED_INSTALLATION_POLICY_READY"
    code, denied = cli(policy_world.root, "owner-policy-init", owner_mode="ENTERPRISE")
    assert code == 2 and denied["reason_code"] == "OWNER_MODE_ALREADY_CONFIGURED"


def test_carrier_local_actions_have_no_scheduler_or_cache_setup(policy_world, monkeypatch):
    hits=[]
    def forbidden(*args,**kw):
        hits.append(True)
        raise RuntimeError('HIDDEN_HOST_SETUP')
    monkeypatch.setattr(i.windows,'Scheduler',forbidden)
    monkeypatch.setattr(a.host,'ensure_cache_context',forbidden)
    control=(policy_world.root/i.RECORD).read_bytes()
    code,created=cli(policy_world.root,'owner-policy-init',owner_mode='PERSONAL_LOCAL')
    assert code==0 and created['status']=='ISOLATED_INSTALLATION_POLICY_CREATED'
    seed_history(policy_world)
    assert cli(policy_world.root,'owner-task-revoke',owner_task_id='a'*32)[0]==0
    assert cli(policy_world.root,'owner-task-inspect',owner_task_id='b'*32)[1]['reason_code']=='PERSONAL_TASK_NOT_FOUND'
    assert cli(policy_world.root,'owner-policy-init',owner_mode='PERSONAL_LOCAL')[1]['status']=='ISOLATED_INSTALLATION_POLICY_READY'
    assert hits==[] and (policy_world.root/i.RECORD).read_bytes()==control


def test_carrier_explicit_root_does_not_select_trust_by_flag(monkeypatch):
    hits=[]
    monkeypatch.setattr(i.windows,'Scheduler',lambda: hits.append(True))
    code,result=cli(a.ROOT.parent/'UNQUALIFIED-OUTSIDE','owner-task-inspect',owner_task_id='a'*32)
    assert code==2 and result['reason_code']=='PERSONAL_QUALIFIED_MANAGEMENT_REQUIRED'
    assert hits==[]


def _carrier_source_grant(shared_personal,nonce,*,forward=False):
    manager,original,path=shared_personal
    if not (manager.root/'personal-owner/policy.json').exists():
        assert cli(manager.root,'owner-policy-init',owner_mode='PERSONAL_LOCAL')[0]==0
    card=copy.deepcopy(original);card['nonce']=nonce*32
    file=path.with_name('card-'+nonce+'.json');file.write_text(json.dumps(card),encoding='utf-8')
    code,grant=cli(manager.root,'owner-task-approve',execution_card=file,allow_no_effect_forward=forward)
    assert code==0 and grant['owner_sid']==a.host.current_sid()
    return card,file,grant


def test_carrier_actual_local_issuer_inspect_and_revoke(shared_personal,monkeypatch):
    manager,_,_=shared_personal;before=(manager.root/i.RECORD).read_bytes();hits=[]
    def forbidden(*args,**kw):
        hits.append(True);raise RuntimeError('HIDDEN_HOST_SETUP')
    monkeypatch.setattr(i.windows,'Scheduler',forbidden)
    monkeypatch.setattr(a.host,'ensure_cache_context',forbidden)
    card,path,grant=_carrier_source_grant(shared_personal,'1')
    code,observed=cli(manager.root,'owner-task-inspect',owner_task_id=grant['task_id'])
    assert code==0 and observed['effect_status']=='NO_EFFECT_PROVEN' and not observed['use_registered']
    assert cli(manager.root,'owner-task-revoke',owner_task_id=grant['task_id'])[0]==0
    code,denied=cli(manager.root,'owner-task-continue',owner_task_id=grant['task_id'])
    assert code==2 and denied['reason_code']=='PERSONAL_TASK_REVOKED'
    assert hits==[] and (manager.root/i.RECORD).read_bytes()==before


def test_carrier_first_window_refuses_before_host_dependency(shared_personal,monkeypatch):
    manager,_,_=shared_personal;before=(manager.root/i.RECORD).read_bytes()
    card,path,grant=_carrier_source_grant(shared_personal,'2')
    monkeypatch.setattr(a,'time',types.SimpleNamespace(time=lambda:grant['first_use_expires_at']+1))
    monkeypatch.setattr(a.host,'ensure_cache_context',lambda *args,**kw: (_ for _ in ()).throw(RuntimeError('HOST_BEFORE_EXPIRY')))
    code,denied=cli(manager.root,'owner-task-continue',owner_task_id=grant['task_id'])
    assert code==2 and denied['reason_code']=='PERSONAL_FIRST_USE_EXPIRED'
    assert (manager.root/i.RECORD).read_bytes()==before


def _carrier_burn_fixture(manager,card,grant):
    # Synthetic durable-use preimage, not a new crash/atomicity claim.
    binding={'task_id':grant['task_id'],'effect':'RESERVE_SOURCE','operation_id':grant['operation_id'],
             'card_digest':a.digest(card),'before_sha256':hashlib.sha256((manager.root/i.RECORD).read_bytes()).hexdigest(),
             'after_sha256':'f'*64}
    # The product card commitment uses its existing control JSON representation.
    binding['card_digest']=h.u.control_digest(card)
    with a.LocalAuthority(manager).locked() as store:
        store.db.execute('INSERT INTO uses VALUES (?,?,?,?)',(grant['task_id'],'RESERVE_SOURCE',json.dumps(binding),a.digest(binding)))


def test_carrier_forward_keeps_actual_local_grant_and_use(shared_personal):
    manager,_,_=shared_personal;before=(manager.root/i.RECORD).read_bytes()
    card,path,grant=_carrier_source_grant(shared_personal,'3',forward=True)
    _carrier_burn_fixture(manager,card,grant)
    next_card=copy.deepcopy(card);next_card['nonce']='4'*32
    path=path.with_name('forward-4.json');path.write_text(json.dumps(next_card),encoding='utf-8')
    code,new=cli(manager.root,'owner-task-forward',owner_task_id=grant['task_id'],execution_card=path)
    assert code==0 and new['parent_task_id']==grant['task_id'] and new['operation_id']!=grant['operation_id']
    with a.LocalAuthority(manager).locked() as store:
        assert store.use(grant['task_id'],'RESERVE_SOURCE') is not None
        assert store.db.execute('SELECT revoked FROM tasks WHERE id=?',(grant['task_id'],)).fetchone()==(1,)
    assert (manager.root/i.RECORD).read_bytes()==before


def test_carrier_unknown_forward_never_reissues(shared_personal):
    manager,_,_=shared_personal
    card,path,grant=_carrier_source_grant(shared_personal,'5',forward=True)
    _carrier_burn_fixture(manager,card,grant)
    control=manager.root/i.RECORD
    control.write_bytes(control.read_bytes()+b' ')  # Explicit test injection, retained.
    injected=control.read_bytes()
    changed=copy.deepcopy(card);changed['nonce']='6'*32
    path=path.with_name('forward-6.json');path.write_text(json.dumps(changed),encoding='utf-8')
    code,observed=cli(manager.root,'owner-task-inspect',owner_task_id=grant['task_id'])
    assert code==0 and observed['effect_status']=='UNKNOWN'
    code,denied=cli(manager.root,'owner-task-forward',owner_task_id=grant['task_id'],execution_card=path)
    assert code==2 and denied['reason_code']=='PERSONAL_FORWARD_EFFECT_NOT_PROVEN'
    assert control.read_bytes()==injected


@pytest.fixture
def carrier_scope_model(tmp_path, monkeypatch):
    """Native pins/qualified precondition are models; original hook/context run.

    No image, control or task is made production-qualified by this fixture.
    """
    from test_management_owner_admission import make_managed_carrier_card
    from console_runtime import management_system_images as images, rollout_handoff as handoff
    card = make_managed_carrier_card(tmp_path)
    manager = types.SimpleNamespace(root=tmp_path)
    state = {"live":[], "events":[], "refuse":False, "entry_refuse":False, "recheck_refuse":False}
    class Pins:
        def __init__(self, root, manifest_sha256):
            self.root, self.manifest = Path(root), manifest_sha256
            state["events"].append("construct")
        def __enter__(self):
            state["live"].append(self)
            try:
                self.check()
                return self
            except BaseException:
                self.__exit__()
                raise
        def __exit__(self, *args):
            state["live"].remove(self)
            state["events"].append("close")
        def check(self):
            state["events"].append("check")
            if (state["refuse"] or state["entry_refuse"]
                    or state["recheck_refuse"] and state["events"].count("check") == 2):
                raise i.InstallationError("MODELED_IMAGE_REFUSAL")
            return {"model_only":True,"private_carrier_qualified":False}
    def precondition(actual_manager, actual_card, *, child):
        assert actual_manager is manager and actual_card == card and child is True
        state["events"].append("qualified_precondition_model")
        return {"model_only":True,"private_carrier_qualified":False}
    monkeypatch.setattr(images, "Admission", Pins)
    monkeypatch.setattr(h, "qualify_personal_management", precondition)
    def forbidden(*args, **kwargs):
        raise RuntimeError("UNEXPECTED_SCHEDULER_OR_CACHE")
    monkeypatch.setattr(i.windows, "Scheduler", forbidden)
    monkeypatch.setattr(a.host, "ensure_cache_context", forbidden)
    return manager, card, state, handoff


@pytest.mark.parametrize("outcome", ["success", "body_error", "late_refusal", "entry_refusal", "initial_recheck_refusal"])
def test_carrier_operation_holds_original_image_hook_and_cleans_up(carrier_scope_model, outcome):
    manager, card, state, handoff = carrier_scope_model
    previous_management, previous_images = a._MANAGEMENT.get(), handoff._IMAGES.get()
    state["entry_refuse"] = outcome == "entry_refusal"
    state["recheck_refuse"] = outcome == "initial_recheck_refusal"
    effect = []
    def operation():
        with a.management_scope(manager, card):
            assert len(state["live"]) == 1
            pins = state["live"][0]
            assert pins.root == manager.root / "artifacts" / card["management_carrier"]["archive_sha256"]
            assert pins.manifest == card["management_carrier"]["manifest_sha256"]
            assert handoff._IMAGES.get() is pins
            a.require_management_card(manager, card)
            if outcome == "body_error":
                raise RuntimeError("MODELED_OPERATION_ERROR")
            state["refuse"] = outcome == "late_refusal"
            before = state["events"].count("check")
            handoff.verify_execution_images()  # original final-write boundary
            assert state["events"].count("check") == before + 1
            effect.append("SIMULATED_EFFECT_ONLY")
    try:
        if outcome in ("late_refusal", "entry_refusal", "initial_recheck_refusal"):
            with pytest.raises(i.InstallationError, match="MODELED_IMAGE_REFUSAL"):
                operation()
        elif outcome == "body_error":
            with pytest.raises(RuntimeError, match="MODELED_OPERATION_ERROR"):
                operation()
        else:
            operation()
        assert effect == (["SIMULATED_EFFECT_ONLY"] if outcome == "success" else [])
    finally:
        assert state["live"] == [] and state["events"][-1] == "close"
        assert a._MANAGEMENT.get() is previous_management
        assert handoff._IMAGES.get() is previous_images


def test_carrier_nested_operation_restores_outer_context(carrier_scope_model):
    manager, card, state, handoff = carrier_scope_model
    with a.management_scope(manager, card):
        outer = handoff._IMAGES.get()
        bound = a._MANAGEMENT.get()
        with a.management_scope(manager, card):
            assert len(state["live"]) == 2 and handoff._IMAGES.get() is not outer
            handoff.verify_execution_images()
        assert state["live"] == [outer] and handoff._IMAGES.get() is outer
        assert a._MANAGEMENT.get() is bound
        handoff.verify_execution_images()
    assert state["live"] == []


def test_carrier_qualification_refusal_creates_no_scope(carrier_scope_model, monkeypatch):
    manager, card, state, handoff = carrier_scope_model
    def refused(*args, **kwargs):
        raise i.InstallationError("QUALIFICATION_REFUSED_MODEL")
    monkeypatch.setattr(h, "qualify_personal_management", refused)
    before = a._MANAGEMENT.get(), handoff._IMAGES.get()
    with pytest.raises(i.InstallationError, match="QUALIFICATION_REFUSED_MODEL"):
        with a.management_scope(manager, card):
            pytest.fail("REFUSED_OPERATION_REACHED")
    assert state["events"] == [] and state["live"] == []
    assert (a._MANAGEMENT.get(), handoff._IMAGES.get()) == before


def test_carrier_context_binding_failure_closes_pins(carrier_scope_model, monkeypatch):
    manager, card, state, handoff = carrier_scope_model
    before = a._MANAGEMENT.get(), handoff._IMAGES.get()
    def refused(*args, **kwargs):
        raise RuntimeError("PHYSICAL_BINDING_REFUSED_MODEL")
    monkeypatch.setattr(a, "physical", refused)
    with pytest.raises(RuntimeError, match="PHYSICAL_BINDING_REFUSED_MODEL"):
        with a.management_scope(manager, card):
            pytest.fail("REFUSED_CONTEXT_REACHED")
    assert state["live"] == [] and state["events"][-1] == "close"
    assert (a._MANAGEMENT.get(), handoff._IMAGES.get()) == before


def test_carrier_scope_uses_qualified_card_snapshot(carrier_scope_model):
    manager, card, state, handoff = carrier_scope_model
    expected = copy.deepcopy(card)
    with a.management_scope(manager, card):
        card["management_carrier"]["archive_sha256"] = "0"*64
        a.require_management_card(manager, expected)
        with pytest.raises(i.InstallationError, match="PERSONAL_MANAGEMENT_CARD_CHANGED"):
            a.require_management_card(manager, card)
        assert handoff._IMAGES.get().root == manager.root / "artifacts" / expected["management_carrier"]["archive_sha256"]
    assert state["live"] == []


def test_carrier_loaded_source_identity(record_testsuite_property):
    """Bind ordinary-entry evidence to this checkout, never an external plugin."""
    from console_runtime import rollout_handoff, management_system_images, selected_artifact_recovery
    root = Path(__file__).resolve().parents[2]
    for module in (a, h, i, h.u, rollout_handoff, management_system_images, selected_artifact_recovery):
        path = Path(module.__file__).resolve()
        assert path == root / "console/console_runtime" / (module.__name__.rsplit(".", 1)[-1] + ".py")
        record_testsuite_property(module.__name__, json.dumps({"path":str(path),
            "sha256":hashlib.sha256(path.read_bytes()).hexdigest()}, sort_keys=True))
