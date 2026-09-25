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


@pytest.fixture
def handoff_world(world, monkeypatch):
    manager,path,gateway,receipt,canonical = world
    record=manager.read()
    new=copy.deepcopy(receipt); new['task_id']='NEW-HANDOFF-FIRST'
    card={'schema':h.CARD_VERSION,'carrier':{'archive_sha256':'d'*64,'manifest_sha256':'e'*64,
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
    monkeypatch.setattr(i.artifacts,'verify_directory',lambda *a,**kw:{
        'production_generation_contract':artifact_contract})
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
