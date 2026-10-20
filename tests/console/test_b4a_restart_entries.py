"""Execute the real Console entry; only network/OS observation is replaced."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import pytest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import server, security, installation as i
from console_runtime import same_selection_recovery as r
from test_b4a_restart_policy import enrolled, start


class Permit:
    initial = False
    def __init__(self, fail_on=None):
        self.checks = 0
        self.fail_on = fail_on
    @contextmanager
    def guarded(self):
        self.checks += 1
        if self.checks == self.fail_on:
            raise i.InstallationError("RESTART_REVOKED")
        yield


@pytest.fixture
def console_entry(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("EMH_RUN_DIR", str(run))
    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(tmp_path / "canonical"))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(tmp_path / "readmodel"))
    effects = []
    monkeypatch.setattr(server, "_runtime_log_handlers", lambda: [])
    monkeypatch.setattr(server, "create_app", lambda **kw: effects.append("CREATE_APP") or object())
    monkeypatch.setattr(server, "load_or_create_token", lambda: pytest.fail("RECOVERY_CREATED_TOKEN"))
    import uvicorn
    class Socket:
        def close(self): effects.append("CLOSE_SOCKET")
    class Config:
        def __init__(self, *args, **kwargs): pass
        def bind_socket(self):
            effects.append("BIND")
            return Socket()
    class Server:
        def __init__(self, config): pass
        def run(self, **kwargs): effects.append("SERVE")
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    return run, effects, ["--no-static", "--run-dir", str(run), "--canonical-root", str(tmp_path / "canonical")]


@pytest.mark.parametrize("state", ["missing", "invalid", "valid"])
def test_real_server_recovery_never_creates_credential(console_entry, monkeypatch, state):
    run, effects, args = console_entry
    path = run / "write_token"
    if state != "missing": path.write_text("0" * 64 if state == "valid" else "not-valid", encoding="ascii")
    before = path.read_bytes() if path.exists() else None
    permit = Permit()
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: permit)
    if state == "valid":
        server.main(args)
        assert effects == ["CREATE_APP", "BIND", "SERVE", "CLOSE_SOCKET"]
    else:
        with pytest.raises(security.SecurityError, match="RESTART_EXISTING_CREDENTIAL_REQUIRED"):
            server.main(args)
        assert effects == [] and not (run / "console.pid").exists()
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("fail_on", [1, 2, 3])
def test_concurrent_revocation_blocks_next_entry_effect(console_entry, monkeypatch, fail_on):
    run, effects, args = console_entry
    (run / "write_token").write_text("0" * 64, encoding="ascii")
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: Permit(fail_on))
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        server.main(args)
    assert "BIND" not in effects and "SERVE" not in effects


def test_bad_context_never_initialization_fallback(console_entry, monkeypatch):
    run, effects, args = console_entry
    def refuse(*args, **kwargs): raise i.InstallationError("RESTART_ENTRY_ROOTS_MISMATCH")
    monkeypatch.setattr(server, "admit_entry", refuse)
    with pytest.raises(i.InstallationError, match="RESTART_ENTRY_ROOTS_MISMATCH"):
        server.main(args)
    assert effects == [] and not (run / "write_token").exists()


def test_source_initialization_retains_original_path(console_entry, monkeypatch):
    run, effects, args = console_entry
    monkeypatch.setattr(server, "admit_entry", lambda *a, **kw: None)
    monkeypatch.setattr(server, "load_or_create_token", lambda: effects.append("INITIALIZE"))
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: effects.append("SOURCE_SERVE"))
    server.main(args)
    assert effects == ["INITIALIZE", "CREATE_APP", "SOURCE_SERVE"]


def test_entry_permit_rejects_epoch_root_and_operation(monkeypatch):
    original = start(enrolled())
    manager = SimpleNamespace(root=Path("D:/isolated-b4a"), read=lambda: original)
    monkeypatch.setattr(r, "role_identity", lambda *a: None)
    permit = r.EntryPermit(manager, original, "console", False)
    assert permit.check() is original
    original["restart_policy"]["enabled"] = False
    original["restart_policy"]["epoch"] += 1
    original["restart_policy"]["revocation_reason"] = "STOP"
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        permit.check()


# Actual entry waiting and seal; Scheduler/process observations are synthetic.
from console_runtime import restart_policy as p
W = Path(__file__).resolve().parents[2]

@pytest.fixture
def world(monkeypatch, tmp_path, record_property):
    from test_launcher_observation_compatibility import publish_tree
    original_assert_acl = i.windows.assert_acl
    def fixture_acl(path, **kwargs):
        value = Path(path).resolve()
        own = tmp_path.resolve()
        if not (value.is_relative_to(own) or own.is_relative_to(value)):
            return original_assert_acl(path, **kwargs)
    # This is an OS-provider unit model; never alter host ACLs. The original
    # path traversal, manifest verification and native file read pin still run.
    monkeypatch.setattr(i.windows, 'assert_acl', fixture_acl)
    observe_api = i.Installation.observe_v2
    lock_api = i.Installation.locked
    control = tmp_path / 'control'
    selected_root = tmp_path / 'producer'
    payload = {'python.exe': b'synthetic interpreter, never executed',
        'pythonw.exe': b'synthetic interpreter, never executed',
        'console/emh.py': b'# synthetic CLI, never executed\n',
        'console/console_runtime/gateway_lifecycle.py': b'# synthetic lifecycle, never executed\n',
        'console/console_runtime/installation.py': Path(i.__file__).read_bytes(),
        'console/console_runtime/same_selection_recovery.py': Path(r.__file__).read_bytes()}
    for name, raw in payload.items():
        member = selected_root / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(raw)
    artifact = publish_tree(selected_root, 'LC20-restart-entry-producer')
    record=enrolled()
    for selection in (record['current'], record['guard']['controller']):
        selection['artifact'] = artifact.copy()
        selection['roots'].update(install_root=str(selected_root),resource_root=str(selected_root),
            data_root=str(tmp_path/'data'),runtime_root=str(tmp_path/'data/console/run'),
            config_root=str(tmp_path/'data/console/run'))
    record['guard']['production'] = i.production_binding(record['current'])
    # This entry unit fixture models the selected module's location as well as
    # Scheduler/Manager; producer manifest/getter and the file pin remain real.
    monkeypatch.setattr(r, '__file__', str(selected_root/'console/console_runtime/same_selection_recovery.py'))
    run=record['current']['roots']['runtime_root']
    record['guard']['generation']={'tasks':{'console':{'name':'CONSOLE','identity':'c'*64}},'tunnel_restart':{'runtime_attestation_locator':str(Path(run)/'tunnel-generation.json')}}
    record['restart_policy']['binding']=p.binding(record,control)
    class Manager:
        root=control
        depth=0;polls=0;ready=False;changed=False;runtime_missing=False;seal_race=False
        def __init__(self):
            self.record=record;self.on_wait=None
            self.scheduler=SimpleNamespace(observe=lambda name:{'enabled':True,'identity':'c'*64,'state':4,'instances':[{'engine_pid':2}]})
        def read(self):return self.record
        @contextmanager
        def locked(self, *, timeout=0):
            self.depth+=1
            try:yield
            finally:self.depth-=1
        def observe_v2(self,fresh,launch_readiness=False):
            return observe_api(self, fresh, launch_readiness=launch_readiness)
        def physical_observation(self,fresh,launch_readiness=False):
            self.polls+=1
            if self.seal_race and self.depth:return {'status':'INSTALLED_STOPPED'}
            return {'status':'RUNNING' if self.ready else 'INSTALLED_STOPPED'}
        def start(self):
            self.record=start(self.record);self.record['restart_policy']['attempt']['stage']='SPAWN_RESERVED';self.ready=True
        def runtime(self):
            a=self.record['restart_policy']['attempt'];inc=a['incarnation']
            runtime={'selection_id':self.record['current']['selection_id'],'application_artifact':self.record['current']['artifact'],'incarnation':inc,'controller':{'pid':1},'launch_control_revision':self.record['guard']['revision']}
            intent={'operation_id':a['id'],'selection_id':runtime['selection_id'],'application_artifact':runtime['application_artifact'],'launch_incarnation':inc,'controller_identity':runtime['controller'],'control_revision':runtime['launch_control_revision'],'status':'LAUNCH_COMPLETE','expected_child_spec':i.child_launch_spec(self.record['current'],self.root,inc)}
            return runtime,intent
    manager=Manager()
    manager.real_locked = lambda **kwargs: lock_api(manager, **kwargs)
    def sleep(_):
        assert manager.depth==0
        if manager.on_wait:manager.on_wait()
    def role_identity(*args):
        if manager.changed:raise i.InstallationError('RESTART_ENTRY_TASK_IDENTITY_INVALID')
    def read_record(path):
        if manager.runtime_missing:return None
        runtime,intent=manager.runtime()
        return runtime if Path(path).name==i.RUNTIME_RECORD_V2 else intent
    monkeypatch.setattr(i,'Installation',lambda *a,**kw:manager)
    monkeypatch.setattr(i,'observe_controller_child',lambda manager, fresh, **kw: manager.physical_observation(fresh, **kw))
    monkeypatch.setattr(i,'read_record',read_record)
    monkeypatch.setattr(r,'role_identity',role_identity)
    monkeypatch.setattr(r.time,'sleep',sleep)
    def admit(role='console',timeout=60):
        return r.admit_entry(role,control_root=manager.root,run_root=run,canonical_root=Path(record['current']['roots']['data_root'])/'canonical-main',selected_runtime_root=selected_root,timeout=timeout)
    record_property('LC20_restart_fixture_layers', {'real': ['producer files/manifest/application identity', 'producer getter/read pin', 'restart entry implementation'],
        'modeled': ['selected entry module locator', 'Manager/control reader', 'OS/Task/health', 'ACL provider limited to this tmp_path and its ancestors'], 'Native_acceptance': False})
    return manager,admit

@pytest.mark.parametrize('role',['console','tunnel'])
@pytest.mark.parametrize('previous',['none','complete','interrupted'])
def test_role_before_new_attempt_binds_only_when_gateway_ready(world,role,previous):
    manager,admit=world
    if previous!='none':
        manager.record=start(manager.record);a=manager.record['restart_policy']['attempt'];a['incarnation']='b'*32
        if previous=='complete':
            a['stage']='COMPLETE';manager.record['pending']=None;manager.record['guard']['mode']='V2_WRITABLE'
        else:a['stage']='SPAWN_RESERVED'
    def progress():
        if previous=='interrupted':
            manager.record['pending']=None;manager.record['restart_policy']['attempt'].update(stage='FAILED',failure='RECOVERY_INTERRUPTED')
        manager.start()
    manager.on_wait=progress
    permit=admit(role)
    assert permit.operation==manager.record['pending']['id'] and permit.incarnation=='c'*32
    assert manager.polls>=2 and manager.depth==0
    assert permit.check() is manager.record
    with permit.guarded():pass

@pytest.mark.parametrize('attack,code',[
    ('revoke','RESTART_REVOKED'),('generation','RESTART_ENTRY_BINDING_CHANGED'),
    ('selection','RESTART_ENTRY_BINDING_CHANGED'),('task','RESTART_ENTRY_TASK_IDENTITY_INVALID'),
    ('other_pending','RESTART_ENTRY_CONTEXT_CHANGED')])
def test_wait_rejects_authority_changes(world,attack,code):
    manager,admit=world
    def change():
        if attack=='revoke':manager.record['restart_policy'].update(enabled=False,epoch=2,revocation_reason='STOP')
        elif attack=='generation':manager.record['guard']['generation']['extra']='changed'
        elif attack=='selection':manager.record['current']['selection_id']='z'*32
        elif attack=='task':manager.changed=True
        else:manager.record['pending']={'kind':'transfer','id':'x'*32}
    manager.on_wait=change
    with pytest.raises(i.InstallationError,match=code):admit()

def test_wait_is_bounded_without_full_generation(world):
    manager,admit=world
    with pytest.raises(i.InstallationError,match='RESTART_ENTRY_TIMEOUT'):admit(timeout=0)
    assert manager.polls==1

@pytest.mark.parametrize('attack',['missing','readiness_race','wrong_incarnation','launch_pending'])
def test_seal_requires_fresh_exact_runtime(world,attack):
    manager,admit=world;manager.start()
    if attack=='missing':manager.runtime_missing=True
    elif attack=='readiness_race':manager.seal_race=True
    else:
        real=manager.runtime
        def wrong():
            runtime,intent=real()
            if attack=='launch_pending':intent['status']='LAUNCH_PENDING'
            else:runtime['incarnation']='d'*32
            return runtime,intent
        manager.runtime=wrong
    with pytest.raises(i.InstallationError,match='RESTART_ENTRY_RUNTIME_INVALID'):admit(timeout=0)

@pytest.mark.parametrize('attack',['next_attempt','revocation'])
def test_sealed_entry_never_rebinds(world,attack):
    manager,admit=world;manager.start();permit=admit()
    if attack=='revocation':manager.record['restart_policy'].update(enabled=False,epoch=2,revocation_reason='STOP')
    else:
        manager.record['restart_policy']['attempt'].update(id='d'*32,incarnation='e'*32)
        manager.record['pending']['id']='d'*32
    with pytest.raises(i.InstallationError,match='RESTART_REVOKED|RESTART_ENTRY_CONTEXT_CHANGED'):
        with permit.guarded():pytest.fail('LATE_ENTRY_EFFECT')


@pytest.mark.parametrize('outcome', ['release', 'revoke', 'timeout'])
def test_real_control_lock_contention_rechecks_before_effect(world, tmp_path, monkeypatch, outcome):
    import os
    import uuid
    import threading
    import time
    from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
    manager, _ = world
    if os.name != 'nt' or not os.environ.get('EMH_G1_TEST_ROOT'):
        pytest.skip('requires the qualified Windows G1 root')
    root = Path(os.environ['EMH_G1_TEST_ROOT']) / ('b4a-entry-lock-' + uuid.uuid4().hex)
    i.windows.protect_new_directory(root)
    manager.root = root
    manager.record['restart_policy']['binding'] = p.binding(manager.record, root)
    manager.start()
    manager.locked = manager.real_locked
    permit = r.EntryPermit(manager, manager.record, 'console', False, waiting=True)
    holder = WriterLock(str(root))
    holder.acquire()
    contested = threading.Event()
    done = threading.Event()
    result = []
    acquire = WriterLock.acquire
    def observed_acquire(self, *args, **kwargs):
        try:
            return acquire(self, *args, **kwargs)
        except WriterAlreadyActiveError:
            contested.set()
            raise
    monkeypatch.setattr(WriterLock, 'acquire', observed_acquire)
    # Restore real sleeping: this test exercises the existing physical lock wait.
    real_sleep = threading.Event().wait
    monkeypatch.setattr(i.time, 'sleep', real_sleep)
    def worker():
        try:
            permit.seal()
            with permit.guarded():
                result.append('EFFECT')
        except Exception as exc:
            result.append(exc)
        finally:
            done.set()
    thread = threading.Thread(target=worker)
    started = time.monotonic()
    thread.start()
    try:
        assert contested.wait(2), 'real contention was not reached'
        assert not done.is_set() and result == []
        if outcome == 'revoke':
            manager.record['restart_policy'].update(enabled=False, epoch=2, revocation_reason='STOP')
        if outcome != 'timeout':
            holder.release()
        assert done.wait(37)
    finally:
        holder.release()
        thread.join(7)
    assert not thread.is_alive()
    if outcome == 'release':
        assert result == ['EFFECT'] and permit.runtime_bound
    elif outcome == 'revoke':
        assert len(result) == 1 and isinstance(result[0], i.InstallationError)
        assert result[0].code == 'RESTART_REVOKED' and not permit.runtime_bound
    else:
        assert len(result) == 1 and isinstance(result[0], WriterAlreadyActiveError)
        assert 29.5 <= time.monotonic() - started < 40 and not permit.runtime_bound
