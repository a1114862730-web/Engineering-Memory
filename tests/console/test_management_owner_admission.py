"""Admission interfaces only. No Installation, Scheduler or production grant."""
import copy
import hashlib
import json
import os
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import owner_forward_permit as p, normal_target_handoff as h
from console_runtime import committed_upgrade as u, installation as i
from mca_test_environment import source_environment, private_case_root, source_rows


@pytest.fixture(autouse=True)
def explicit_source_environment(monkeypatch):
    with source_environment(monkeypatch) as environment:
        yield environment


def make_managed_carrier_card(root):
    """Self-contained structural model; no files, qualification or grant exist."""
    root = Path(root).resolve()
    selected = {"selection_id":"d"*32, "artifact":{"archive_sha256":"a"*64,"manifest_sha256":"c"*64},
        "layout":"split_setup", "roots":{k:str(root/v) for k,v in {
            "install_root":"artifacts/"+"a"*64,"resource_root":"artifacts/"+"a"*64,
            "data_root":"state/data","runtime_root":"state/run","config_root":"state/config"}.items()},
        "task_name":"STRUCTURAL-ONLY", "task_identity":"d"*64,"port":19191,
        "delegation_mode":"MANUAL","projection_restore":False,"release_order":5,
        "locator_path":str(root/'locator.json')}
    source = {"version":i.VERSION_V2,"owner_sid":i.windows.current_sid(),"current":selected,
        "pending":None,"release_floor":5,"guard":{"controller":copy.deepcopy(selected),
            "production":i.production_binding(selected),"mode":"V2_WRITABLE","revision":1,"operation":None}}
    source["guard"]["local_write"] = {"schema":i.SETUP_WRITE_SCHEMA,"operation_id":"3"*32,
        "source_control_sha256":"1"*64,"selection_sha256":i.artifacts.digest_bytes(i._canonical_record_bytes(selected)),
        "root_identities":{k:[1,2] for k in ("control","install_root","resource_root","data_root","runtime_root","config_root")},
        "initial_state":{"project_id":"project:sandbox-alpha","room_id":"STRUCTURAL-ONLY",
            "canonical_revision":"STRUCTURAL-ONLY","event_count":1,"candidate_present":False,
            "candidate_count":0,"head_sha256":"d"*64,"genesis_event_digest":"e"*64}}
    return {"schema":h.MANAGED_PERSONAL_SCHEMA,"scope":"PERSONAL_LOCAL_QUALIFIED_MANAGEMENT",
        "nonce":"4"*32,"owner_sid":source["owner_sid"],"control_root":str(root),
        "source_control_sha256":hashlib.sha256(i._canonical_record_bytes(source)).hexdigest(),"source_record":source,
        "management_carrier":{"source_root":str(Path(__file__).resolve().parents[2]),
            "source_commit":"1"*40,"source_tree":"2"*40,"archive_path":str(root/'NOT-BUILT-MANAGER.zip'),
            "archive_sha256":"f"*64,"manifest_sha256":"e"*64,
            "descriptor_path":str(root/'NOT-BUILT-MANAGER.json'),"descriptor_sha256":"c"*64},
        "target_artifact":{**h.TARGET,"source_root":str(root/'NOT-MATERIALIZED-E821'),
            "archive_path":str(root/'FROZEN-E821-NOT-PRESENT.zip'),
            "descriptor_path":str(root/'FROZEN-E821-NOT-PRESENT.json')},
        "release_order":6,"authorization_ref":"STRUCTURAL-MODEL-NOT-AUTHORITY",
        "first_request":{"receipt_id":"EFR-"+"5"*32,"request_fingerprint":"b"*64},
        "normal_source":{"history":{"candidates":[]},"roles":{
            "gateway":{"name":selected["task_name"],"identity":selected["task_identity"]},
            "console":{"name":i.CONSOLE_TASK,"identity":None},"tunnel":{"name":i.TUNNEL_TASK,"identity":None}},
            "legacy_tasks":{},"tunnel":{},"runtime":{"status":"INSTALLED_STOPPED"}},
        "store_transition":{"before_sha256":"6"*64,"after_sha256":"7"*64}}


@pytest.fixture
def carrier_interface_world(tmp_path):
    from types import SimpleNamespace
    return SimpleNamespace(root=tmp_path), make_managed_carrier_card(tmp_path)


def test_carrier_versioned_management_card_is_target_separate(tmp_path):
    card = make_managed_carrier_card(tmp_path)
    result = h.validate_card(card)
    projected = h.normal_projection(result)
    assert projected['carrier'] == result['target_artifact']
    assert projected['carrier']['archive_sha256'] == h.TARGET['archive_sha256']
    assert result['management_carrier']['archive_sha256'] != projected['carrier']['archive_sha256']
    assert h.operation(card) == u.operation(projected)


@pytest.mark.parametrize('change',['self_qualified','same_archive','bad_commit','scope','target','same_root','unc_source','unc_target','unc_descriptor'])
def test_carrier_versioned_binding_rejects_bad_models(change, tmp_path):
    card = make_managed_carrier_card(tmp_path)
    if change=='self_qualified':card['management_carrier']['qualification']='PRODUCTION_QUALIFIED'
    elif change=='same_archive':card['management_carrier']['archive_sha256']=h.TARGET['archive_sha256']
    elif change=='bad_commit':card['management_carrier']['source_commit']='not-a-commit'
    elif change=='scope':card['scope']='PERSONAL_LOCAL_ISOLATED'
    elif change=='target':card['target_artifact']['archive_sha256']='0'*64
    elif change=='same_root':card['management_carrier']['source_root']=card['target_artifact']['source_root']
    elif change=='unc_source':card['management_carrier']['source_root']='\\\\untrusted.invalid\\share'
    elif change=='unc_target':card['target_artifact']['archive_path']='\\\\untrusted.invalid\\share'
    else:card['target_artifact']['descriptor_path']='\\\\untrusted.invalid\\share'
    with pytest.raises(i.InstallationError):h.validate_card(card)


def test_carrier_source_interpreter_cannot_claim_private_qualification(monkeypatch, tmp_path):
    from console_runtime import selected_artifact_recovery as carrier
    from types import SimpleNamespace
    card=make_managed_carrier_card(tmp_path);hits=[]
    def reached(*args,**kwargs):
        hits.append(True)
        raise RuntimeError('UNEXPECTED_SOURCE_QUALIFIER_CALL')
    monkeypatch.setattr(carrier,'qualify_carrier',reached)
    manager=SimpleNamespace(root=Path(card['control_root']),read=lambda: (_ for _ in ()).throw(RuntimeError('READ_BEFORE_LOADER_GATE')))
    with pytest.raises(i.InstallationError,match='PERSONAL_PRIVATE_MANAGEMENT_RUNTIME_REQUIRED'):
        h.qualify_personal_management(manager,card,child=True)
    assert hits==[]


@pytest.mark.parametrize('entry',['validate_card','preflight','verify','status','reserve','resume','retire_and_bind','finalize','admit'])
def test_carrier_managed_card_does_not_enter_public_upgrade(entry, tmp_path):
    card=make_managed_carrier_card(tmp_path)
    with pytest.raises(i.InstallationError,match='PERSONAL_MANAGEMENT_LOCAL_ENTRY_REQUIRED'):
        if entry=='validate_card':getattr(u,entry)(card)
        else:getattr(u,entry)(None,card)


def personal_world(tmp_path, monkeypatch):
    """Real OS account/issuer/writer; only source carrier and Task service are fixtures."""
    from console_runtime import windows_installation as host
    from test_setup_first_write import forward_world
    import test_setup_first_write as fixture
    from test_committed_v2_upgrade import normal_card_world
    import shutil
    tmp_path = private_case_root()
    actual_sid = host.current_sid()
    class BoundPatch:
        def setattr(self, obj, key, value, *a, **kw):
            if obj is i.windows and key in ("current_sid", "assert_acl", "path_guard"):
                return
            if obj is i.generations and key == "_assert_protected_dependency_path":
                return
            monkeypatch.setattr(obj, key, value, *a, **kw)
        def setenv(self, *a, **kw):
            monkeypatch.setenv(*a, **kw)
    bounded = BoundPatch()
    original_save = i.Installation.save
    original_setup = fixture.initialize_setup_state
    def genesis(manager, value, **kw):
        if kw.get("intent") == i.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH:
            value = copy.deepcopy(value)
            value["owner_sid"] = actual_sid
            value["release_floor"] = value["current"]["release_order"] = 5
        return original_save(manager, value, **kw)
    def public_fixture_identity(*a, **kw):
        kw["credential"] = "MCA03-PUBLIC-SYNTHETIC-PIPELINE-FIXTURE-NOT-A-REAL-CREDENTIAL"
        return original_setup(*a, **kw)
    i.Installation.save = genesis
    fixture.initialize_setup_state = public_fixture_identity
    try:
        world, tunnel = forward_world(tmp_path, bounded, business=True)
    finally:
        i.Installation.save = original_save
        fixture.initialize_setup_state = original_setup
    manager, roots, gateway = world
    # An absolute public locator, not a key provisioned by this test.
    tunnel["runtime_key_file"] = str(tmp_path / "PUBLIC-NONSECRET-TUNNEL-REFERENCE")
    normal, receipt = normal_card_world(world, tunnel, bounded)
    target = manager.root / "artifacts" / h.TARGET["archive_sha256"]
    shutil.copytree(Path(os.environ["MCA_TARGET_ROOT"]), target, copy_function=shutil.copyfile)
    from console_runtime import candidate_store_maintenance as maintenance
    source = Path(__file__).resolve().parents[2]
    rows = source_rows(source)
    manifest = tmp_path / "management-source.json"
    manifest.write_text(json.dumps(rows), encoding="utf-8")
    archive = Path("C:/Users/Administrator/EMH-G14-Qualified-20261007/NRB2/output/emh-private-runtime-windows-x64-cp311.zip")
    raw = roots.candidate_store_path.read_bytes()
    card = {k: v for k, v in normal.items() if k != "carrier"}
    card.update(schema=h.PERSONAL_SCHEMA, scope="PERSONAL_LOCAL_ISOLATED",
        store_transition={"before_sha256": hashlib.sha256(raw).hexdigest(),
                          "after_sha256": hashlib.sha256(maintenance.flatten_bytes(raw)).hexdigest()},
        management_carrier={"source_root": str(source), "source_manifest": str(manifest),
            "source_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "qualification": "PERSONAL_SOURCE_ONLY_NOT_RELEASE"},
        target_artifact={**h.TARGET, "source_root": str(target), "archive_path": str(archive),
                         "descriptor_path": str(archive.with_suffix(".artifact.json"))})
    return manager, card, world


def proposal():
    return {"schema": p.NORMAL_REQUEST_SCHEMA, "qualification": p.PRODUCTION_QUALIFIED,
        "issuer_ref": "unqualified-test-issuer", "grant_id": "a" * 32,
        "owner": {"identity": "synthetic-owner", "approval_ref": "test-only-not-authority"},
        "installation": {"control_root": str(Path(os.environ['MCA_TEST_ROOT'])/'control'),
                         "physical_identity": {"device": "1", "file_id": "2"}},
        "source": {"control_sha256": "b" * 64, "artifact": {"archive_sha256": "c" * 64,
                   "manifest_sha256": "d" * 64, "release_order": 5}, "mode": "V2_WRITABLE",
                   "pending": None, "operation_id": None},
        "target": {"archive_sha256": h.TARGET['archive_sha256'],
                   "manifest_sha256": h.TARGET['manifest_sha256'], "release_order": 6},
        "management": {"archive_sha256": "e" * 64, "manifest_sha256": "f" * 64,
                       "descriptor_sha256": "1" * 64, "source_commit": "2" * 40,
                       "source_tree": "3" * 40, "qualification_ref": "self-claim", "verifier_ref": "self-claim"},
        "operation": {"id": "4" * 32, "kind": p.NORMAL_OPERATION_KIND},
        "effects": sorted(p.NORMAL_EFFECTS), "validity": {"not_before": 1, "expires_at": 100},
        "first_request": {"receipt_id": "EFR-TEST", "request_fingerprint": "5" * 64}}


def test_shape_is_copy_not_authority():
    x=proposal(); before=copy.deepcopy(x); y=p.validate_normal_production_intent(x)
    y['owner']['identity']='changed'
    assert x == before
    assert not any(k in y for k in ('authorized','eligible','authority_issued'))


@pytest.mark.parametrize('entry', ['issue_production_permit','verify_production_permit',
                                  'consume_production_permit','inspect_production_permit'])
@pytest.mark.parametrize('qualification,code', [(p.LAB_QUALIFIED,'LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY'),
                                               (p.PRODUCTION_QUALIFIED,'V2_OWNER_ISSUER_NOT_QUALIFIED')])
def test_issuer_never_self_qualifies(entry,qualification,code):
    x=proposal();x['qualification']=qualification
    with pytest.raises(p.OwnerPermitError,match=code):getattr(p,entry)(x)


@pytest.mark.parametrize('entry',['validate_card','preflight','verify','status','reserve',
                                  'resume','retire_and_bind','finalize','admit'])
def test_all_upgrade_entries_fail_before_manager(entry):
    with pytest.raises(i.InstallationError,match='V2_OWNER_ISSUER_NOT_QUALIFIED'):
        if entry=='validate_card':u.validate_card(proposal())
        else:getattr(u,entry)(None,proposal())


@pytest.mark.parametrize('case', ['owner','root','raw','target','management','effect','expired',
                                 'revoked','unknown','old_writer','consumed','V1_confirmation'])
def test_untrusted_or_stale_proposals_never_authorize(case):
    x=proposal()
    if case=='owner':x['owner']['identity']='another-owner'
    elif case=='root':x['installation']['physical_identity']['file_id']='999'
    elif case=='raw':x['source']['control_sha256']='6'*64
    elif case=='target':x['target']['archive_sha256']='7'*64
    elif case=='management':x['management']['archive_sha256']=x['target']['archive_sha256']
    elif case=='effect':x['effects']=['UNBOUNDED_EFFECT']
    elif case=='expired':x['validity']={'not_before':0,'expires_at':1}
    else:x[case]=True
    # This proves closed admission, not a qualified backend's revocation logic.
    with pytest.raises(p.OwnerPermitError):p.consume_production_permit(x)


def test_a2_cannot_be_normal_source():
    x=proposal();x['source']['mode']='WRITE_BLOCKED'
    with pytest.raises(p.OwnerPermitError,match='NORMAL_OWNER_SOURCE_NOT_SUPPORTED'):
        p.validate_normal_production_intent(x)


def test_management_identity_only():
    manifest=Path(os.environ['MCA_SOURCE_MANIFEST']);root=Path(__file__).resolve().parents[2]
    result=h.inspect_management_source(root,manifest,hashlib.sha256(manifest.read_bytes()).hexdigest(),
                                      os.environ['MCA_TARGET_ROOT'])
    assert result['status']=='MANAGEMENT_SOURCE_IDENTIFIED_PRODUCTION_UNQUALIFIED'
    assert result['production_execution_authorized'] is False
    assert result['authority_issued'] is False and result['effect_performed'] is False


@pytest.mark.parametrize('case',['same_root','bad_manifest','missing_member','bad_bytes','traversal','duplicate'])
def test_management_negatives(case):
    root=Path(__file__).resolve().parents[2];original=Path(os.environ['MCA_SOURCE_MANIFEST'])
    target=Path(os.environ['MCA_TARGET_ROOT']);rows=json.loads(original.read_bytes())
    if case=='same_root':target=root
    elif case=='missing_member':rows=rows[:1]
    elif case=='bad_bytes':rows[0]['sha256']='0'*64
    elif case=='traversal':rows[0]['path']='../outside'
    elif case=='duplicate':rows.append(rows[0])
    path=Path(os.environ['MCA_TEST_ROOT'])/(case+'.json');path.write_text(json.dumps(rows),encoding='utf-8')
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    if case=='bad_manifest':digest='0'*64
    with pytest.raises((i.InstallationError,i.artifacts.ArtifactVerificationError)):
        h.inspect_management_source(root,path,digest,target)


def test_no_production_callback_or_environment_switch(monkeypatch):
    monkeypatch.setenv('EMH_OWNER_AUTHORIZED','true')
    monkeypatch.setenv('EMH_PRODUCTION_QUALIFIED','true')
    with pytest.raises(i.InstallationError,match='V2_OWNER_ISSUER_NOT_QUALIFIED'):
        h.production_request(None,proposal())


class DurableLabIssuer:
    """Synthetic SQLite issuance/use adapter, never installed as a product backend."""
    def __init__(self, path):
        import sqlite3
        self.db=sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.execute('CREATE TABLE IF NOT EXISTS grant_state (id TEXT PRIMARY KEY, witness TEXT)')
    def issue(self, request, *, confirmed_owner):
        if confirmed_owner != request['owner']['identity']:
            raise p.OwnerPermitError('SYNTHETIC_OWNER_CONFIRMATION_MISMATCH')
        witness={'source_ref':request['issuer_ref'],'qualification':p.LAB_QUALIFIED,
                 'grant_id':request['grant_id'],'grant_digest':p.jcs_sha256_hex(request),
                 'owner_identity':confirmed_owner,'approval_ref':request['owner']['approval_ref'],
                 'validity':request['validity'],'state':'ISSUED','consumed_operation_id':None,
                 'observed_at':50,'source_epoch':1}
        self.db.execute('INSERT INTO grant_state VALUES (?,?)',(request['grant_id'],json.dumps(witness)))
    def inspect(self, request):
        row=self.db.execute('SELECT witness FROM grant_state WHERE id=?',(request['grant_id'],)).fetchone()
        if not row:raise p.OwnerPermitError('LAB_ISSUANCE_WITNESS_NOT_FOUND')
        return json.loads(row[0])
    def set_witness(self,request,change):
        value=self.inspect(request);value.update(change)
        self.db.execute('UPDATE grant_state SET witness=? WHERE id=?',(json.dumps(value),request['grant_id']))
    def consume(self,request,observer,*,lose_response=False):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            result=p.verify_normal_lab_admission(request,self,observer)
            if not result['eligible_for_lab_consumption']:raise RuntimeError('NOT_ELIGIBLE')
            self.set_witness(request,{'state':'CONSUMED','consumed_operation_id':request['operation']['id'],
                                      'source_epoch':result['source_epoch']+1})
            self.db.execute('COMMIT')
        except Exception:
            if self.db.in_transaction:self.db.execute('ROLLBACK')
            raise
        if lose_response:raise TimeoutError('SYNTHETIC_COMMIT_RESPONSE_LOST')
        return result
    def close(self):self.db.close()


class NormalObserver:
    def __init__(self,request):
        self.value={k:copy.deepcopy(request[k]) for k in (*p._BINDINGS,'management','first_request')}
        self.value.update(source_epoch=1,safety={'history_intact':True,'old_writers_fenced':True,
                          'revoked_or_contained':False,'effects_state':'NO_EFFECT_PROVEN'})
    def snapshot(self):return copy.deepcopy(self.value)


def normal_lab_world(name):
    request=proposal();request['qualification']=p.LAB_QUALIFIED
    db=Path(os.environ['MCA_TEST_ROOT'])/(name+'.sqlite')
    issuer=DurableLabIssuer(db)
    issuer.issue(request,confirmed_owner='synthetic-owner')
    return request,issuer,NormalObserver(request),db


def test_normal_durable_interface_and_lost_response():
    request,issuer,observer,db=normal_lab_world('durable')
    try:
        initial=issuer.inspect(request)
        observation=p.verify_normal_lab_admission(request,issuer,observer)
        assert observation['eligible_for_lab_consumption'] is True
        assert observation['production_execution_authorized'] is False
        assert issuer.inspect(request)==initial
        with pytest.raises(TimeoutError):issuer.consume(request,observer,lose_response=True)
    finally:issuer.close()
    reopened=DurableLabIssuer(db)
    try:
        with pytest.raises(p.OwnerPermitError,match='ALREADY_CONSUMED'):
            reopened.consume(request,observer)
        readback=p.verify_normal_lab_admission(request,reopened,observer,purpose='INSPECT')
        assert readback['use_status']=='CONSUMED' and readback['eligible_for_lab_consumption'] is False
        assert reopened.db.execute('SELECT COUNT(*) FROM grant_state').fetchone()[0]==1
        (Path(os.environ['MCA_TEST_ROOT'])/'durable-proof.json').write_text(json.dumps({
            'request':request,'readback':readback,'db':str(db),
            'scope':'Synthetic issuance/use row only, no product control or business effect'}),encoding='utf-8')
    finally:reopened.close()


@pytest.mark.parametrize('case',['owner','installation','source','target','management','first_request',
                                'revoked','expired','unknown','old_writer','history','epoch_flip',
                                'issuer_flip','observer_error','missing_issuance'])
def test_normal_interface_rejects_changed_evidence(case):
    request,issuer,observer,_=normal_lab_world('interface_'+case)
    original=issuer.inspect(request)
    try:
        if case in ('owner','installation','source','target','management','first_request'):
            observer.value[case]={}
        elif case=='revoked':issuer.set_witness(request,{'state':'REVOKED'})
        elif case=='expired':issuer.set_witness(request,{'observed_at':101})
        elif case=='unknown':observer.value['safety']['effects_state']='UNKNOWN'
        elif case=='old_writer':observer.value['safety']['old_writers_fenced']=False
        elif case=='history':observer.value['safety']['history_intact']=False
        elif case=='epoch_flip':
            def changing():
                observer.value['source_epoch']+=1
                return copy.deepcopy(observer.value)
            observer.snapshot=changing
        elif case=='issuer_flip':
            def issuer_change():
                value=issuer.inspect(request);issuer.set_witness(request,{'source_epoch':value['source_epoch']+1})
                return copy.deepcopy(observer.value)
            observer.snapshot=issuer_change
        elif case=='observer_error':
            def failure():raise OSError('synthetic observation unavailable')
            observer.snapshot=failure
        elif case=='missing_issuance':issuer.db.execute('DELETE FROM grant_state')
        before=issuer.db.execute('SELECT * FROM grant_state').fetchall()
        with pytest.raises(p.OwnerPermitError):issuer.consume(request,observer)
        # Injected changes are the before-image. Failed consumer transaction cannot add effects.
        assert issuer.db.execute('SELECT * FROM grant_state').fetchall()==before
    finally:issuer.close()


def test_normal_lab_proof_does_not_open_production():
    request,issuer,observer,_=normal_lab_world('not_production')
    try:
        assert p.verify_normal_lab_admission(request,issuer,observer)['eligible_for_lab_consumption']
        with pytest.raises(i.InstallationError,match='LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY'):
            h.production_request(None,request)
        claimed=copy.deepcopy(request);claimed['qualification']=p.PRODUCTION_QUALIFIED
        with pytest.raises(p.OwnerPermitError,match='V2_OWNER_ISSUER_NOT_QUALIFIED'):
            p.verify_normal_lab_admission(claimed,issuer,observer)
    finally:issuer.close()


def operation_world(name):
    root=Path(os.environ['MCA_TEST_ROOT'])/name
    root.mkdir()
    request=proposal(); request['qualification']=p.LAB_QUALIFIED
    stat=root.stat()
    request['installation']={'control_root':str(root),
        'physical_identity':{'device':str(stat.st_dev),'file_id':str(stat.st_ino)}}
    before=b'{"fixture":"synthetic observed bytes, NOT Installation control"}'
    request['source']['control_sha256']=hashlib.sha256(before).hexdigest()
    after=json.dumps({'pending':{'id':request['operation']['id'],'kind':'stop'},
                      'guard':{'mode':'WRITE_BLOCKED'}}).encode()
    issuer=DurableLabIssuer(root/'issuer.sqlite')
    issuer.issue(request,confirmed_owner='synthetic-owner')
    return root,request,issuer,NormalObserver(request),before,after,p.NormalLabOperationLedger(root)


def prepare_operation(world):
    _,request,issuer,observer,before,after,ledger=world
    return ledger.prepare(request,issuer,observer,before_sha=hashlib.sha256(before).hexdigest(),
                          after_bytes=after,card_digest='a'*64)


@pytest.mark.parametrize('cut',['before_registration','after_registration','response_lost','restart_repeat'])
def test_mca02_crash_classification(cut):
    world=operation_world('cut_'+cut)
    root,request,issuer,observer,before,after,ledger=world
    try:
        if cut!='before_registration':prepare_operation(world)
        observed=before if cut in ('before_registration','after_registration') else after
        expected='NO_EFFECT_PROVEN' if observed==before else 'KNOWN_COMMITTED'
        ledger.close(); ledger=p.NormalLabOperationLedger(root,read_only=True)
        result=ledger.inspect(request,lambda:observed)
        assert result['effect_status']==expected
        assert result['use_registered']==(cut!='before_registration')
        assert result['retry_write_authorized'] is False
        assert ledger.db.execute('SELECT COUNT(*) FROM uses').fetchone()[0]==(cut!='before_registration')
        (root/'interface-evidence.json').write_text(json.dumps({'cut':cut,'request':request,
            'before_sha256':hashlib.sha256(before).hexdigest(),'observed_hex':observed.hex(),
            'after_sha256':hashlib.sha256(after).hexdigest(),'result':result,
            'substitution':'observed control bytes supplied as synthetic interface input; no Installation commit',
            'product_control_commit_proven':False}),encoding='utf-8')
    finally:ledger.close();issuer.close()


@pytest.mark.parametrize('case',['raw','owner','physical','revoked','expired','unknown','old_writer','missing_effect'])
def test_mca02_prepare_rejects_without_use(case):
    world=operation_world('deny_'+case)
    _,request,issuer,observer,before,after,ledger=world
    try:
        if case=='raw':request['source']['control_sha256']='0'*64
        elif case=='owner':request['owner']['identity']='foreign'
        elif case=='physical':request['installation']['physical_identity']['file_id']='0'
        elif case=='revoked':issuer.set_witness(request,{'state':'REVOKED'})
        elif case=='expired':issuer.set_witness(request,{'observed_at':101})
        elif case=='unknown':observer.value['safety']['effects_state']='UNKNOWN'
        elif case=='old_writer':observer.value['safety']['old_writers_fenced']=False
        else:request['effects']=['BIND_TARGET']
        with pytest.raises(p.OwnerPermitError):prepare_operation(world)
        assert ledger.db.execute('SELECT COUNT(*) FROM uses').fetchone()[0]==0
    finally:ledger.close();issuer.close()


@pytest.mark.parametrize('case',['different_raw','changing_raw','unreadable','changed_envelope'])
def test_mca02_unknown_never_authorizes_retry(case):
    world=operation_world('unknown_'+case)
    _,request,issuer,observer,before,after,ledger=world
    try:
        prepare_operation(world)
        if case=='changed_envelope':request['owner']['approval_ref']='changed'
        seq=iter([before,after])
        def read():
            if case=='unreadable':raise OSError('fixture read unavailable')
            if case=='changing_raw':return next(seq)
            return b'unknown raw' if case=='different_raw' else before
        result=ledger.inspect(request,read)
        assert result['effect_status']=='UNKNOWN' and result['retry_write_authorized'] is False
        with pytest.raises(p.OwnerPermitError,match='USE_ALREADY_REGISTERED'):
            prepare_operation(world)
        assert ledger.db.execute('SELECT COUNT(*) FROM uses').fetchone()[0]==1
    finally:ledger.close();issuer.close()


def test_mca02_distinct_connection_replay_and_operation_collision():
    world=operation_world('replay');root,request,issuer,observer,before,after,ledger=world
    try:
        prepare_operation(world)
        other=p.NormalLabOperationLedger(root)
        try:
            with pytest.raises(p.OwnerPermitError,match='USE_ALREADY_REGISTERED'):
                other.prepare(request,issuer,observer,before_sha=hashlib.sha256(before).hexdigest(),
                              after_bytes=after,card_digest='a'*64)
            changed=copy.deepcopy(request);changed['grant_id']='b'*32
            with pytest.raises(p.OwnerPermitError,match='USE_ALREADY_REGISTERED'):
                other.prepare(changed,issuer,observer,before_sha=hashlib.sha256(before).hexdigest(),
                              after_bytes=after,card_digest='a'*64)
        finally:other.close()
    finally:ledger.close();issuer.close()


def test_mca02_hook_absent_preserves_old_path_and_forged_context_refuses():
    from types import SimpleNamespace
    manager=SimpleNamespace(root=Path(os.environ['MCA_TEST_ROOT']))
    assert h.prepare_owner_control_commit(manager,i.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,None,b'') is None
    token=h._OWNER_RESERVE.set((manager,{}, {},None,None,None,i._execution_identity()))
    try:
        with pytest.raises(i.InstallationError,match='NORMAL_OWNER_WRITER_CONTEXT_INVALID'):
            h.prepare_owner_control_commit(manager,i.WriteIntent.V2_NORMAL_UPGRADE_RESERVE,'a'*64,b'')
    finally:h._OWNER_RESERVE.reset(token)


def test_mca02_real_writer_still_requires_owned_lock():
    root=Path(os.environ['MCA_TEST_ROOT'])/'no_lock';root.mkdir()
    manager=i.Installation(root,scheduler=object())
    with pytest.raises(i.InstallationError,match='CONTROL_RECORD_WRITE_WITHOUT_LOCK'):
        manager.save({},intent=i.WriteIntent.V2_NORMAL_UPGRADE_RESERVE,expected_control_sha256='a'*64)
    assert not (root/i.RECORD).exists()


def test_mca02_real_writer_path_qualification():
    # Required positive integration precondition. Keep actual Host failure red.
    # No ACL changes, default Scheduler, control fabrication or guard replacement.
    root=Path(os.environ['MCA_TEST_ROOT'])/'real_writer';root.mkdir()
    manager=i.Installation(root,scheduler=object())
    with manager.locked(timeout=1):
        assert i._owned_control_lock(root) is not None


def test_mca02_file_lock_exclusion():
    from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
    root=Path(os.environ['MCA_TEST_ROOT'])/'file_lock';root.mkdir()
    first=WriterLock(str(root));second=WriterLock(str(root))
    first.acquire()
    try:
        with pytest.raises(WriterAlreadyActiveError):second.acquire()
    finally:first.release()


def test_mca02_single_writer_integration_order():
    import inspect
    source=inspect.getsource(i.Installation.save)
    assert source.index('authorize_control_write(')<source.index('prepare_owner_control_commit(')
    assert source.index('validate_control_record_structure(value)')<source.index('prepare_owner_control_commit(')
    assert source.index('prepare_owner_control_commit(')<source.index('atomic_record(')
    assert 'NORMAL_OWNER' not in i._WRITE_INTENT_DECLARATION


@pytest.mark.parametrize('change',[None,'source','target','operation','owner','raw','management','first_request'])
def test_mca02_binding_uses_actual_retained_card_shape(change):
    path=Path('D:/EMH-Isolated/R6-NORMAL-FIXED-E821-CARRIER-01/runs/C73fe0a5/world/control/normal-compat-operations/f35c59d645e0265fd521eeb44b11018f/card.json')
    raw=path.read_bytes();card=json.loads(raw)
    req=proposal();req['qualification']=p.LAB_QUALIFIED
    req['owner']['identity']=card['owner_sid']
    req['source']['control_sha256']=card['source_control_sha256']
    req['source']['artifact']={**card['source_record']['current']['artifact'],
                               'release_order':card['source_record']['current']['release_order']}
    req['target']={k:card['target_artifact'][k] for k in ('archive_sha256','manifest_sha256')}
    req['target']['release_order']=card['release_order']
    req['operation']['id']=h.operation(card)
    req['management']['manifest_sha256']=card['management_carrier']['source_manifest_sha256']
    req['first_request']=copy.deepcopy(card['first_request'])
    p.validate_normal_production_intent(req)
    if change=='source':req['source']['artifact']['archive_sha256']='0'*64
    elif change=='target':req['target']['archive_sha256']='0'*64
    elif change=='operation':req['operation']['id']='0'*32
    elif change=='owner':req['owner']['identity']='other'
    elif change=='raw':req['source']['control_sha256']='0'*64
    elif change=='management':req['management']['manifest_sha256']='0'*64
    elif change=='first_request':req['first_request']['request_fingerprint']='0'*64
    if change:
        with pytest.raises(i.InstallationError,match='NORMAL_OWNER_HANDOFF_BINDING_CHANGED'):
            h._owner_card_binding(card,req)
    else:assert h._owner_card_binding(card,req) is None
    assert path.read_bytes()==raw
