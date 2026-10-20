"""No-effect handoff: real store, journal, lock, policy, CAS and control writer.

OS lifecycle and artifact qualification fixtures are explicit in this unit suite;
the separate packaged resident experiment must prove those combined boundaries.
"""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import sys
from pathlib import Path

import pytest
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'tests' / 'runtime')]
from console_runtime import installation as i
from console_runtime import rollout_handoff as h
from console_runtime import rollout_finalization as f
from test_rollout_finalization import world
from test_installation_consistency import plant


def materialized_fixture_target(manager, archive_label, monkeypatch):
    """Real members/manifest for a declared synthetic archive, never a real ZIP."""
    from test_launcher_observation_compatibility import publish_tree
    if len(archive_label) != 64 or any(c not in '0123456789abcdef' for c in archive_label):
        raise RuntimeError('LC20_SYNTHETIC_ARCHIVE_LABEL_INVALID')
    target = manager.root / 'artifacts' / archive_label
    if target.exists():
        raise RuntimeError('LC20_HANDOFF_TARGET_PREEXISTS')
    payload = {'python.exe': b'synthetic interpreter, never executed',
        'pythonw.exe': b'synthetic interpreter, never executed',
        'console/emh.py': b'# synthetic CLI, never executed\n',
        'console/console_runtime/gateway_lifecycle.py': b'# synthetic lifecycle, never executed\n',
        'console/console_runtime/installation.py': Path(i.__file__).read_bytes()}
    for name, raw in payload.items():
        member = target / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(raw)
    # The original target_manifest helper now delegates real verification, so
    # bind its successor's actual manifest before constructing the test card.
    target_manifest_sha256 = publish_tree(target, 'LC20-no-effect-target')['manifest_sha256']
    original_assert_acl = i.windows.assert_acl
    def target_acl(path, **kwargs):
        value = Path(path).resolve()
        own = target.resolve()
        if not (value.is_relative_to(own) or own.is_relative_to(value)):
            return original_assert_acl(path, **kwargs)
    # Preserve the declared synthetic OS-owner layer for this successor only;
    # other paths retain the previous provider and all hash/read-pin checks run.
    monkeypatch.setattr(i.windows, 'assert_acl', target_acl)
    return {'archive_sha256': archive_label, 'manifest_sha256': target_manifest_sha256}


@pytest.fixture
def handoff_world(world, monkeypatch):
    manager,path,gateway,receipt,canonical = world
    record=manager.read()
    target_artifact = materialized_fixture_target(manager, 'd' * 64, monkeypatch)
    # Explicit OS rows for every recovery task; identity admission itself is
    # real. Older tests supplied only the task used by the finalization fixture.
    tasks = {name:None if identity is None else {"identity":identity,
             "enabled":False,"state":1,"instances":[]}
             for name,identity in h.task_compat.expected_tasks(record).items()}
    monkeypatch.setattr(manager.scheduler,'observe',lambda name:copy.deepcopy(tasks.get(name)))
    new=copy.deepcopy(receipt); new['task_id']='NEW-HANDOFF-FIRST'
    card={'schema':h.CARD_VERSION,'carrier':{**target_artifact,
        'source_root':str(Path(__file__).resolve().parents[2])},
        'project_id':receipt['project_id'],'authorization_ref':'ISOLATED_OWNER_RULING',
        'old_control_sha256':i.artifacts.digest_file(manager.root/i.RECORD),
        'old_revision':record['guard']['revision'],'old_operation_id':record['pending']['id'],
        'new_operation_id':'f'*32,'old_receipt':receipt,'new_receipt':new,
        'canonical_revision':gateway.health(project_id=receipt['project_id'])['canonical_revision']}
    monkeypatch.setattr(h,'qualify',lambda *a,**k:{'fixture':'artifact-only'})
    # No final transition/proof is mocked. Only stopped host facts for prepare.
    monkeypatch.setattr(h,'retire_old',lambda *a:None)
    monkeypatch.setattr(manager,'_assert_no_runtime_owner',lambda:None)
    monkeypatch.setattr(manager,'_writer_cohort',lambda record:[])
    monkeypatch.setattr(manager,'_verify_stores',lambda selection:None)
    return world,card


def test_fence_is_durable_and_does_not_grant_writes(handoff_world,monkeypatch):
    world,card=handoff_world; manager,path,*_=world
    monkeypatch.setattr(h,'retire_old',lambda *a:(_ for _ in ()).throw(RuntimeError('AFTER_FENCE')))
    with pytest.raises(RuntimeError,match='AFTER_FENCE'):
        h.execute(manager,card,'b'*64)
    record=manager.read()
    assert record['rollout_handoff']['status']=='FENCED'
    assert record['pending']['id']==card['old_operation_id']
    assert record['pending']['stage']=='containment'
    assert record['guard']['mode']=='WRITE_BLOCKED'
    assert record['rollout_handoff']['proof']['status']=='NO_EFFECT_PROVEN'
    assert path.read_bytes()==b''
    with pytest.raises(i.InstallationError):i.candidate_mutation_context(path)


@pytest.mark.parametrize('attack',['raw_digest','operation','fingerprint','store','attempt','receipt','generation_boot'])
def test_refuse_without_exact_absence_proof(handoff_world,monkeypatch,attack):
    world,card=handoff_world; manager,path,*_=world
    if attack=='raw_digest': card['old_control_sha256']='0'*64
    elif attack=='operation': card['old_operation_id']='1'*32
    elif attack=='fingerprint': card['old_receipt']['task_id']='WRONG-FIRST'
    elif attack=='store': path.write_bytes(b'unknown')
    elif attack in ('attempt','receipt'):
        r=manager.read(); r['pending']['retirement']['first_write'][
            'bound_attempt_id' if attack=='attempt' else 'receipt_id']='existing-effect'
        plant(manager,r); card['old_control_sha256']=i.artifacts.digest_file(manager.root/i.RECORD)
    else:monkeypatch.setattr(i.windows,'boot_identity',lambda:'different')
    before=(manager.root/i.RECORD).read_bytes()
    with pytest.raises(Exception):h.execute(manager,card,'b'*64)
    assert (manager.root/i.RECORD).read_bytes()==before


def test_active_first_request_lease_prevents_handoff(handoff_world):
    world,card=handoff_world; manager,*_=world
    with f.lifetime(manager):
        with pytest.raises(i.InstallationError,match='FIRST_WRITE_ATTEMPT_ALREADY_BOUND'):
            h.execute(manager,card,'b'*64)


def test_handcrafted_handoff_cannot_use_control_writer(handoff_world):
    world,card=handoff_world; manager,*_=world
    before=(manager.root/i.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(i.InstallationError):
            manager.save(manager.read(),intent=i.WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE,
                         expected_control_sha256=card['old_control_sha256'])
    assert (manager.root/i.RECORD).read_bytes()==before


def test_stale_finally_does_not_close_different_operation(handoff_world):
    world,card=handoff_world; manager,*_=world
    before=(manager.root/i.RECORD).read_bytes()
    result=manager.block_writes(expected_rollout_operation_id='0'*32)
    assert result['status']=='STALE_REQUEST_SCOPE'
    assert (manager.root/i.RECORD).read_bytes()==before


def target_manifest(manager,monkeypatch):
    artifact_contract=copy.deepcopy(manager.read()['guard']['generation']['artifact_contract'])
    artifact_contract['source']['commit']='3'*40
    artifact_contract=i.generations.build_artifact_contract(
        source=artifact_contract['source'], files=[member for role in artifact_contract['carriers'].values()
            for member in role['members']], application_identity={'fixture':True})
    original_verify_directory = i.artifacts.verify_directory
    def fixture_manifest(*args, **kwargs):
        manifest = original_verify_directory(*args, **kwargs)
        # Only this generation field is modeled; producer files, application
        # identity, manifest/hash validation and read pins remain real.
        return {**manifest, 'production_generation_contract': artifact_contract}
    monkeypatch.setattr(i.artifacts,'verify_directory',fixture_manifest)
    # Build the host contract with the real product method; only manifest bytes
    # and OS task observations are synthetic in this unit test.
    manager._generation_contract=i.Installation._generation_contract.__get__(manager)


def test_prepare_and_exact_replay_are_blocked_and_idempotent(handoff_world,monkeypatch):
    world,card=handoff_world; manager,path,*_=world
    target_manifest(manager,monkeypatch)
    result=h.execute(manager,card,'b'*64)
    assert result['status']=='HANDOFF_PREPARED'
    record=manager.read()
    assert record['pending']['id']==card['new_operation_id']
    assert record['guard']['mode']=='WRITE_BLOCKED'
    assert record['pending']['stage']=='cold_recovered'
    assert record['current']==record['rollout_handoff']['old_current']
    raw=(manager.root/i.RECORD).read_bytes()
    assert h.execute(manager,card,'b'*64)['mutation_performed'] is False
    assert (manager.root/i.RECORD).read_bytes()==raw
    with pytest.raises(i.InstallationError,match='HANDOFF_OLD_REQUEST_REVOKED'):
        with i.gateway_attempt_scope(path,{'audit_id':'late'},
                record['rollout_handoff']['proof']['request_fingerprint'],
                record['rollout_handoff']['proof']['receipt_id']):
            pytest.fail('revoked request admitted')


@pytest.mark.parametrize('edge',['before_fence','after_fence','before_prepare','after_prepare'])
def test_interruption_and_response_loss_resume(handoff_world,monkeypatch,edge):
    world,card=handoff_world; manager,*_=world
    target_manifest(manager,monkeypatch)
    original=manager.save
    writes=[]
    def interrupted(value,*,intent,**kwargs):
        is_fence=intent==i.WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE
        boundary='fence' if is_fence else 'prepare'
        if edge=='before_'+boundary:
            raise RuntimeError('ISOLATED_INTERRUPTION')
        result=original(value,intent=intent,**kwargs)
        writes.append(intent.name)
        if edge=='after_'+boundary:
            raise RuntimeError('ISOLATED_INTERRUPTION')
        return result
    monkeypatch.setattr(manager,'save',interrupted)
    with pytest.raises(RuntimeError,match='ISOLATED_INTERRUPTION'):
        h.execute(manager,card,'b'*64)
    state=manager.read()
    if edge=='before_fence':
        assert state['pending']['stage']=='first_write_admission_open'
    else:
        assert state['guard']['mode']=='WRITE_BLOCKED'
        assert state['pending'] is not None
    monkeypatch.setattr(manager,'save',original)
    fresh=i.Installation(manager.root,scheduler=manager.scheduler)
    # OS fixture adapters are bound to this new coordinator, not its proof/writer.
    for name in ('_verify','_verify_stores','_assert_no_runtime_owner','_writer_cohort','observe_v2'):
        monkeypatch.setattr(fresh,name,getattr(manager,name))
    result=h.execute(fresh,card,'b'*64)
    assert result['status'] in ('HANDOFF_PREPARED','HANDOFF_ALREADY_PREPARED')
    assert fresh.read()['guard']['mode']=='WRITE_BLOCKED'
    assert fresh.read()['pending']['id']==card['new_operation_id']


def test_concurrent_handoff_cannot_enter_while_first_scope_owned(handoff_world):
    world,card=handoff_world; manager,*_=world
    before=(manager.root/i.RECORD).read_bytes()
    with f.lifetime(manager):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(i.InstallationError,match='FIRST_WRITE_ATTEMPT_ALREADY_BOUND'):
                pool.submit(h.execute,manager,card,'b'*64).result()
    assert (manager.root/i.RECORD).read_bytes()==before


def test_known_rejection_audit_preserved_but_intent_blocks(handoff_world,monkeypatch):
    world,card=handoff_world; manager,path,gateway,*_=world
    target_manifest(manager,monkeypatch)
    old,_=h.receipt_binding(card['old_receipt'])
    from console_runtime.audit import GatewayAudit
    audit=GatewayAudit(i._roots(manager.read()['current']).runtime_root)
    args=dict(action='receipt.submit',project={},scope={},input_reference='receipt:'+old['receipt_id'],
        policy={},canonical_before={'revision':card['canonical_revision']},
        canonical_after={'revision':card['canonical_revision']},
        result={'canonical_write':False,'ingestion_status':'REJECTED'})
    audit.record(**args)
    prior=audit.path.read_bytes()
    assert h.execute(manager,card,'b'*64)['status']=='HANDOFF_PREPARED'
    assert audit.path.read_bytes()==prior


def test_unknown_audit_intent_refused(handoff_world):
    world,card=handoff_world; manager,*_=world
    old,_=h.receipt_binding(card['old_receipt'])
    from console_runtime.audit import GatewayAudit
    audit=GatewayAudit(i._roots(manager.read()['current']).runtime_root)
    audit.begin(action='receipt.submit',project={},scope={},input_reference='receipt:'+old['receipt_id'],
        policy={},canonical_before={'revision':card['canonical_revision']})
    before=(manager.root/i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError,match='HANDOFF_EFFECT_UNKNOWN'):
        h.execute(manager,card,'b'*64)
    assert (manager.root/i.RECORD).read_bytes()==before


OLD_BOOT = '20260926052347.500000+480'
NEW_BOOT = '20260926113114.500000+480'


@pytest.fixture
def reboot_world(handoff_world, monkeypatch):
    world,card = handoff_world
    manager,*_ = world
    record = manager.read()
    record['pending']['retirement']['boot_after'] = OLD_BOOT
    plant(manager, record)
    card['old_control_sha256'] = i.artifacts.digest_file(manager.root/i.RECORD)
    monkeypatch.setattr(i.windows, 'boot_identity', lambda: NEW_BOOT)
    observe = manager.scheduler.observe
    gateway = record['guard']['generation']['tasks']['gateway']
    def stopped(name):
        row = observe(name)
        if name == gateway['name']:
            row = dict(row, identity=gateway['identity'], state=3, instances=[])
        return row
    monkeypatch.setattr(manager.scheduler, 'observe', stopped)
    target_manifest(manager, monkeypatch)
    return world,card


def stale_runtime(manager):
    record = manager.read()
    inc = 'a'*32
    from datetime import datetime, timezone
    delta = h.boot_time(OLD_BOOT) - datetime(1601,1,1,tzinfo=timezone.utc)
    stamp = (delta.days*86400+delta.seconds)*10000000+delta.microseconds*10+10000000
    def process(pid, selection):
        return dict(pid=pid, creation_time=stamp, owner_sid=record['owner_sid'],
                    executable=str(Path(selection['roots']['install_root'])/'pythonw.exe'))
    owner = process(9999001, record['guard']['controller'])
    child = process(9999002, record['current'])
    runtime = dict(version=i.VERSION_V2, controller=owner, application=child, incarnation=inc,
        control_root=str(manager.root), selection_id=record['current']['selection_id'],
        launch_control_revision=record['guard']['revision'],
        controller_artifact=record['guard']['controller']['artifact'],
        application_artifact=record['current']['artifact'])
    intent = dict(operation_id=record['pending']['id'], selection_id=runtime['selection_id'],
        application_artifact=runtime['application_artifact'], launch_incarnation=inc,
        expected_child_spec=i.child_launch_spec(record['current'],manager.root,inc),
        controller_identity=owner,control_revision=runtime['launch_control_revision'],status='LAUNCH_COMPLETE')
    values = {i.RUNTIME_RECORD_V2:runtime, i.LAUNCH_INTENT:intent,
        i.RUNTIME_RECORD:dict(version=i.VERSION,selection_id=runtime['selection_id'],incarnation=inc,process=child)}
    for name,value in values.items():i.atomic_record(manager.root/name,value)
    return values


def test_cross_boot_absence_is_durable_not_success(reboot_world):
    world,card = reboot_world;manager,path,*_=world
    assert h.execute(manager,card,'b'*64)['status']=='HANDOFF_PREPARED'
    record=manager.read(); marker=record['rollout_handoff']
    assert marker['version']==h.CROSS_BOOT_VERSION
    assert marker['proof']['old_boot']==OLD_BOOT
    assert marker['proof']['boot']==NEW_BOOT
    assert marker['proof']['termination']=='OLD_BOOT_ENDED_WITH_NO_EFFECT'
    assert marker['old_pending']['retirement']['first_write']['bound_attempt_id'] is None
    assert record['guard']['mode']=='WRITE_BLOCKED'
    assert record['pending']['id']!=marker['old_pending']['id']
    assert path.read_bytes()==b''
    with pytest.raises(i.InstallationError):i.candidate_mutation_context(path)
    assert h.execute(manager,card,'b'*64)['mutation_performed'] is False


@pytest.mark.parametrize('attack', ['unknown_boot','earlier_boot','active_task','listener',
    'owner_lock','attempt','store','unknown_audit','stale_owner','stale_executable','new_boot_process'])
def test_cross_boot_never_substitutes_for_absence(reboot_world,monkeypatch,attack):
    world,card=reboot_world;manager,path,*_=world
    lock=None
    if attack=='unknown_boot':monkeypatch.setattr(i.windows,'boot_identity',lambda:'unknown')
    elif attack=='earlier_boot':monkeypatch.setattr(i.windows,'boot_identity',lambda:'20260925000000.000000+480')
    elif attack=='active_task':
        original=manager.scheduler.observe
        monkeypatch.setattr(manager.scheduler,'observe',lambda name:dict(original(name),state=4) if original(name) else None)
    elif attack=='listener':monkeypatch.setattr(i.windows,'listener_pids',lambda p:[9876])
    elif attack=='owner_lock':
        lock=i.WriterLock(str(manager.root/'runtime-owner'));lock.acquire()
    elif attack=='attempt':
        r=manager.read();r['pending']['retirement']['first_write']['bound_attempt_id']='started'
        plant(manager,r);card['old_control_sha256']=i.artifacts.digest_file(manager.root/i.RECORD)
    elif attack=='store':path.write_bytes(b'unknown effect')
    elif attack=='unknown_audit':
        from console_runtime.audit import GatewayAudit
        old,_=h.receipt_binding(card['old_receipt'])
        GatewayAudit(i._roots(manager.read()['current']).runtime_root).begin(action='receipt.submit',
            project={},scope={},input_reference='receipt:'+old['receipt_id'],policy={},canonical_before={})
    else:
        values=stale_runtime(manager); runtime=values[i.RUNTIME_RECORD_V2]
        if attack=='stale_owner':runtime['application']['owner_sid']='unbound-owner'
        elif attack=='stale_executable':runtime['application']['executable']=str(manager.root/'wrong.exe')
        else:runtime['application']['creation_time']+=86400*10000000
        # Keep the relationship coherent so the identity/time check is attacked.
        values[i.RUNTIME_RECORD]['process']=runtime['application']
        for name,value in values.items():i.atomic_record(manager.root/name,value)
    before=(manager.root/i.RECORD).read_bytes()
    try:
        with pytest.raises(i.InstallationError):h.execute(manager,card,'b'*64)
    finally:
        if lock:lock.release()
    assert (manager.root/i.RECORD).read_bytes()==before


@pytest.mark.parametrize('edge',['before_fence','after_fence','before_prepare','after_prepare'])
def test_cross_boot_interruption_is_resumable(reboot_world,monkeypatch,edge):
    world,card=reboot_world;manager,*_=world
    original=manager.save
    def interrupted(value,*,intent,**kwargs):
        boundary='fence' if intent==i.WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE else 'prepare'
        if edge=='before_'+boundary:raise RuntimeError('INTERRUPT')
        result=original(value,intent=intent,**kwargs)
        if edge=='after_'+boundary:raise RuntimeError('INTERRUPT')
        return result
    monkeypatch.setattr(manager,'save',interrupted)
    with pytest.raises(RuntimeError,match='INTERRUPT'):h.execute(manager,card,'b'*64)
    monkeypatch.setattr(manager,'save',original)
    assert h.execute(manager,card,'b'*64)['status'] in ('HANDOFF_PREPARED','HANDOFF_ALREADY_PREPARED')
    assert manager.read()['guard']['mode']=='WRITE_BLOCKED'


def test_fenced_stale_records_allow_partial_retirement_not_replacement(reboot_world,monkeypatch):
    world,card=reboot_world;manager,*_=world
    values=stale_runtime(manager)
    monkeypatch.setattr(h,'retire_old',lambda *a:(_ for _ in ()).throw(RuntimeError('AFTER_FENCE')))
    with pytest.raises(RuntimeError,match='AFTER_FENCE'):h.execute(manager,card,'b'*64)
    record=manager.read()
    # Reused PIDs are never queried by the ended-boot proof.
    monkeypatch.setattr(i.windows,'ProcessHandle',lambda *a,**k:pytest.fail('PID reuse queried'))
    assert h.cross_boot_retirement_proven(manager,record)
    (manager.root/i.RUNTIME_RECORD).unlink()
    assert h.cross_boot_retirement_proven(manager,record)
    (manager.root/i.RUNTIME_RECORD_V2).unlink()
    assert h.cross_boot_retirement_proven(manager,record)
    values[i.LAUNCH_INTENT]['operation_id']='c'*32
    i.atomic_record(manager.root/i.LAUNCH_INTENT,values[i.LAUNCH_INTENT])
    with pytest.raises(i.InstallationError,match='IDENTITY_CHANGED'):
        h.cross_boot_retirement_proven(manager,record)


def test_second_boot_during_fenced_resume_refused(reboot_world,monkeypatch):
    world,card=reboot_world;manager,*_=world
    monkeypatch.setattr(h,'retire_old',lambda *a:(_ for _ in ()).throw(RuntimeError('AFTER_FENCE')))
    with pytest.raises(RuntimeError):h.execute(manager,card,'b'*64)
    monkeypatch.setattr(h,'retire_old',lambda *a:None)
    monkeypatch.setattr(i.windows,'boot_identity',lambda:'20260927000000.000000+480')
    before=(manager.root/i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError,match='HANDOFF_BOOT_CHANGED'):h.execute(manager,card,'b'*64)
    assert (manager.root/i.RECORD).read_bytes()==before

@pytest.mark.parametrize('spelling', ['SYSTEMROOT','SystemRoot','systemroot'])
@pytest.mark.parametrize('preflight', [False, True])
def test_launcher_native_system_path_not_environment_claim(tmp_path,monkeypatch,spelling,preflight):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from console_runtime import management_system_images as images
    source=ROOT
    monkeypatch.setattr(h.carrier,'_clean_source',lambda *a,**kw:source)
    monkeypatch.setattr(h.sys,'executable',str(source/'.venv/Scripts/python.exe'))
    monkeypatch.setattr(h,'qualify',lambda *a,**kw:None)
    monkeypatch.setattr(h.shutil,'which',lambda name:str(tmp_path/'trusted-git/git.exe'))
    monkeypatch.setattr(h.windows,'path_guard',lambda p:nullcontext())
    monkeypatch.setattr(h.windows,'dependency_file_guard',lambda p:nullcontext())
    native=tmp_path/'native-system'
    monkeypatch.setattr(images,'system_directory',lambda:native)
    monkeypatch.setattr(h.os,'environ',{spelling:'UNTRUSTED_CALLER_VALUE','REAL_HOST_FIELD':'preserve',
                                      'PYTHONPATH':'must-not-inherit','PATH':'untrusted'})
    card=tmp_path/'card.json';card.write_text(json.dumps({'carrier':{'archive_sha256':'d'*64}}))
    manager=SimpleNamespace(root=tmp_path,read=lambda:{})
    seen={}
    def child(argv,**kwargs):
        seen.update(argv=argv,**kwargs)
        return SimpleNamespace(returncode=0, stdout='{"status":"HANDOFF_PREPARED"}', stderr='')
    monkeypatch.setattr(h.subprocess,'run',child)
    assert h.launch(manager,card,preflight=preflight)==0
    assert seen['env'][spelling]=='UNTRUSTED_CALLER_VALUE'
    assert seen['env']['REAL_HOST_FIELD']=='preserve'
    assert seen['env']['PATH']==str(tmp_path/'trusted-git')+h.os.pathsep+str(native)
    assert 'PYTHONPATH' not in seen['env']
    assert seen['argv'][1:3]==['-I','-B']
    assert seen['argv'][5] == ('no-effect-rollout-handoff-preflight' if preflight else 'no-effect-rollout-handoff')
    assert seen['argv'][-1]==i.artifacts.digest_file(card)
    assert seen['stdout'] == h.subprocess.PIPE and seen['stderr'] == h.subprocess.PIPE
