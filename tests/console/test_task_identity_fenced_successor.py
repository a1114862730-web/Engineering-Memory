"""Native Scheduler definitions plus real isolated control writer/locks/CAS.

No host tasks are registered. OS task observations in successor tests are
explicit fixtures; the packaged experiment separately exercises the real entry.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
from test_no_effect_rollout_handoff import handoff_world, target_manifest, materialized_fixture_target
from test_rollout_finalization import world
from console_runtime import installation as i
from console_runtime import rollout_handoff as h
from console_runtime import fenced_successor as s
from console_runtime import task_identity_compat as compat
from console_runtime import windows_installation as w
from console_runtime.gateway_lifecycle import _task_xml


def native_definition(tmp_path):
    scheduler = w.Scheduler()
    xml = _task_xml(user=w.current_sid(), pythonw=Path(sys._base_executable).with_name('pythonw.exe'),
                    arguments=['-I','-B','-c','pass'],working_directory=tmp_path)
    xml = re.sub(r'<WorkingDirectory>.*?</WorkingDirectory>', '', xml)
    definition = scheduler.service.NewTask(0)
    definition.XmlText = xml
    return scheduler, definition


def test_unconfigured_native_identity_is_cwd_independent(tmp_path, monkeypatch):
    scheduler, definition = native_definition(tmp_path)
    results=[]; legacy=[]
    for name in ('first','second','third'):
        directory=tmp_path/name;directory.mkdir();monkeypatch.chdir(directory)
        results.append(scheduler.describe(definition)['identity'])
        legacy.append(scheduler.describe(definition,_legacy_context=str(directory))['identity'])
    assert len(set(results)) == 1
    assert len(set(legacy)) == 3
    definition.Actions.Item(1).WorkingDirectory=''
    assert scheduler.describe(definition)['identity']==results[0]
    definition.Actions.Item(1).WorkingDirectory=str(tmp_path)
    assert scheduler.describe(definition)['identity']!=results[0]


def test_native_identity_in_independent_processes(tmp_path):
    scheduler,definition=native_definition(tmp_path)
    xml=tmp_path/'task.xml';xml.write_text(definition.XmlText,encoding='utf-8')
    console=Path(__file__).resolve().parents[2]/'console'
    code="import sys,pathlib;sys.path.insert(0,sys.argv[1]);from console_runtime.windows_installation import Scheduler;s=Scheduler();print(s.plan(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'))['identity'])"
    values=[]
    for name in ('observer-a','observer-b'):
        directory=tmp_path/name;directory.mkdir()
        values.append(subprocess.check_output([sys.executable,'-I','-B','-c',code,str(console),str(xml)],cwd=directory,text=True).strip())
    assert values==[scheduler.describe(definition)['identity']]*2


@pytest.mark.parametrize('value',['relative','C:relative',' ','C:\\ok\\ ', '%SystemRoot%\\Temp','\\rooted'])
def test_invalid_directory_cannot_acquire_observer_identity(value):
    with pytest.raises(w.WindowsInstallationError):w.task_path_key(value,optional=True)


@pytest.mark.parametrize('value',[None,''])
def test_missing_configuration_only_for_optional_directory(value):
    assert w.task_path_key(value,optional=True) is None
    with pytest.raises(w.WindowsInstallationError):w.task_path_key(value)


@pytest.fixture
def fenced(handoff_world, monkeypatch, tmp_path):
    world,old=handoff_world;manager,*_=world
    file=tmp_path/'old-card.json';file.write_text(json.dumps(old),encoding='utf-8')
    digest=i.artifacts.digest_file(file)
    retire=h.retire_old
    monkeypatch.setattr(h,'retire_old',lambda *a:(_ for _ in ()).throw(RuntimeError('FENCED_STOP')))
    with pytest.raises(RuntimeError,match='FENCED_STOP'):h.execute(manager,old,digest)
    monkeypatch.setattr(h,'retire_old',retire)
    target_manifest(manager,monkeypatch)
    target_artifact = materialized_fixture_target(manager, '6' * 64, monkeypatch)
    card=copy.deepcopy(old)
    card.update(schema=s.CARD_VERSION,predecessor_card=old,
        predecessor_card_file={'path':str(file),'sha256':digest},
        fenced_control_sha256=i.artifacts.digest_file(manager.root/i.RECORD),
        fenced_revision=manager.read()['guard']['revision'],identity_compatibility=[],
        target_artifact=target_artifact,
        new_operation_id='8'*32)
    card['carrier'].update(card['target_artifact'])
    card['new_receipt']['task_id']='EXPLICIT-SUCCESSOR-FIRST'
    return world,card,copy.deepcopy(manager.read())


def test_successor_preserves_fence_and_never_opens_write_window(fenced):
    world,card,before=fenced;manager,path,*_=world
    result=h.execute(manager,card,'a'*64)
    assert result['status']=='HANDOFF_PREPARED'
    after=manager.read()
    assert after['rollout_handoff']['predecessor']==before['rollout_handoff']
    assert after['pending']['id']==card['new_operation_id']
    assert after['guard']['mode']=='WRITE_BLOCKED'
    with pytest.raises(i.InstallationError):i.candidate_mutation_context(path)
    raw=(manager.root/i.RECORD).read_bytes()
    assert h.execute(manager,card,'a'*64)['mutation_performed'] is False
    assert (manager.root/i.RECORD).read_bytes()==raw
    with pytest.raises(i.InstallationError,match='REPLAY_BINDING_CHANGED'):
        h.execute(manager,card['predecessor_card'],before['rollout_handoff']['card_digest'])
    assert (manager.root/i.RECORD).read_bytes()==raw


@pytest.mark.parametrize('attack',['revision','digest','operation','old_card','target','old_request','task'])
def test_successor_wrong_bindings_refuse_before_effect(fenced,monkeypatch,attack):
    world,card,_=fenced;manager,path,*_=world
    if attack=='revision':card['fenced_revision']+=1
    elif attack=='digest':card['fenced_control_sha256']='0'*64
    elif attack=='operation':card['new_operation_id']=card['predecessor_card']['new_operation_id']
    elif attack=='old_card':card['predecessor_card']['authorization_ref']='wrong'
    elif attack=='target':card['target_artifact']['manifest_sha256']='0'*64
    elif attack=='old_request':card['new_receipt']=card['predecessor_card']['new_receipt']
    else:monkeypatch.setattr(manager.scheduler,'observe',lambda name:{'identity':'0'*64,'enabled':False,'instances':[],'state':1})
    raw=(manager.root/i.RECORD).read_bytes();store=path.read_bytes()
    with pytest.raises(i.InstallationError):h.execute(manager,card,'a'*64)
    assert (manager.root/i.RECORD).read_bytes()==raw and path.read_bytes()==store


@pytest.mark.parametrize('edge',['before_successor','after_successor','before_prepare','after_prepare'])
def test_successor_commit_crash_and_response_loss(fenced,monkeypatch,edge):
    world,card,before=fenced;manager,*_=world
    original=manager.save
    def save(value,*,intent,**kw):
        point='successor' if intent==i.WriteIntent.V2_FENCED_HANDOFF_SUCCESSOR else 'prepare'
        if edge=='before_'+point:raise RuntimeError('CRASH')
        result=original(value,intent=intent,**kw)
        if edge=='after_'+point:raise RuntimeError('CRASH')
        return result
    monkeypatch.setattr(manager,'save',save)
    with pytest.raises(RuntimeError,match='CRASH'):h.execute(manager,card,'a'*64)
    assert manager.read()['guard']['mode']=='WRITE_BLOCKED'
    assert manager.read()['pending'] is not None
    monkeypatch.setattr(manager,'save',original)
    assert h.execute(manager,card,'a'*64)['status'] in ('HANDOFF_PREPARED','HANDOFF_ALREADY_PREPARED')
    assert manager.read()['rollout_handoff']['predecessor']==before['rollout_handoff']


def test_preflight_pass_does_not_authorize_changed_task(fenced,monkeypatch):
    world,card,_=fenced;manager,*_=world
    s.check_binding(manager,manager.read(),card,'a'*64)
    raw=(manager.root/i.RECORD).read_bytes()
    original=manager.scheduler.observe
    def drift(name):
        row=original(name)
        return dict(row,identity='0'*64) if row else None
    monkeypatch.setattr(manager.scheduler,'observe',drift)
    with pytest.raises(i.InstallationError,match='TASK_IDENTITY_CHANGED'):
        h.execute(manager,card,'a'*64)
    assert (manager.root/i.RECORD).read_bytes()==raw


def test_successor_cannot_enter_concurrently_with_old_request(fenced):
    from concurrent.futures import ThreadPoolExecutor
    world,card,_=fenced;manager,*_=world
    raw=(manager.root/i.RECORD).read_bytes()
    with h.finalization.lifetime(manager),ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(i.InstallationError,match='FIRST_WRITE_ATTEMPT_ALREADY_BOUND'):
            pool.submit(h.execute,manager,card,'a'*64).result()
    assert (manager.root/i.RECORD).read_bytes()==raw


def test_no_effect_observation_is_readonly_and_not_a_writer_proof(fenced):
    world,card,_=fenced;manager,path,*_=world
    raw=(manager.root/i.RECORD).read_bytes()
    observed=h.observe_no_effect(manager,manager.read(),card)
    assert observed['status']=='NO_EFFECT_OBSERVED_NOT_AUTHORITY'
    with pytest.raises(i.InstallationError,match='ROLLOUT_COMPLETION_SCOPE_REQUIRED'):
        h.prove_no_effect(manager,manager.read(),card)
    assert (manager.root/i.RECORD).read_bytes()==raw
    # A stable but changed store must not produce a green preflight.
    path.write_bytes(b'unknown-effect')
    with pytest.raises(Exception):h.observe_no_effect(manager,manager.read(),card)
    assert (manager.root/i.RECORD).read_bytes()==raw


def test_compatibility_uses_full_native_configuration_and_recorded_context(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    # Temp fixture ancestry is not the production protected evidence carrier.
    # Only that OS ACL fixture is substituted; native task/hash checks are real.
    monkeypatch.setattr(w,'path_guard',lambda path:nullcontext())
    scheduler,definition=native_definition(tmp_path)
    task=SimpleNamespace(Definition=definition,GetSecurityDescriptor=lambda flags:scheduler.security_descriptor())
    monkeypatch.setattr(scheduler,'task',lambda name:task)
    root=tmp_path/'control';root.mkdir()
    event={'type':'event_msg','timestamp':'2026-09-25T21:21:55Z','payload':{'type':'item_completed',
        'item':{'type':'CommandExecution','status':'completed','exit_code':0,
            'command':['official-prepare'],'cwd':tmp_path.as_uri(),
            'stdout':json.dumps({'status':'GUARD_PREPARED','operation_id':'1'*32,'application_start':False,'task_mutation':False})}}}
    origin=tmp_path/'history.jsonl';origin.write_bytes(json.dumps(event).encode()+b'\n')
    pair=scheduler.identity_pair('TASK',str(tmp_path))
    witness={'version':compat.VERSION,'control_root':str(root),'old_operation_id':'1'*32,
        'fence_card_digest':'2'*64,'task_name':'TASK','legacy_identity':pair['legacy_identity'],
        'stable_identity':pair['stable_identity'],
        'origin':{'path':str(origin),'line':1,'sha256':i.artifacts.digest_file(origin)}}
    manager=SimpleNamespace(root=root,scheduler=scheduler)
    record={'rollout_handoff':{'old_pending':{'id':'1'*32},'card_digest':'2'*64}}
    assert compat.stable_expected(manager,record,'TASK',pair['legacy_identity'],[witness])==pair['stable_identity']
    definition.Actions.Item(1).Arguments='-I -B -c changed'
    with pytest.raises(i.InstallationError,match='CONFIGURATION_CHANGED'):
        compat.stable_expected(manager,record,'TASK',pair['legacy_identity'],[witness])
    definition.Actions.Item(1).Arguments='-I -B -c pass'
    for key,value in [('old_operation_id','3'*32),('fence_card_digest','4'*64),('control_root',str(tmp_path))]:
        bad=copy.deepcopy(witness);bad[key]=value
        with pytest.raises(i.InstallationError,match='BINDING_CHANGED'):
            compat.stable_expected(manager,record,'TASK',pair['legacy_identity'],[bad])
    origin.write_bytes(origin.read_bytes().replace(b'official-prepare',b'changed'))
    with pytest.raises(i.InstallationError,match='ORIGIN_CHANGED'):
        compat.stable_expected(manager,record,'TASK',pair['legacy_identity'],[witness])
