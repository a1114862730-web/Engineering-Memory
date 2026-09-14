"""Opt-in artifact-only Windows installation acceptance on disposable resources.

No production names, locator, state, credentials or Host profiles are operands.
The driver uses source code only to verify/materialize the externally anchored
bytes. Setup, selection, start, stop and uninstall execute in artifact Python.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import uuid


CHILD = r'''
import json, os, secrets, sys, time, subprocess
from pathlib import Path
root, archive, archive_digest, manifest_digest, name, port, layout, legacy_pythonw, old_pending = sys.argv[1:]
root, archive, port = Path(root), Path(archive), int(port)
artifact = root / 'artifacts' / archive_digest
from console_runtime.distribution import DistributionRoots
roots = DistributionRoots(artifact, artifact, root / 'state' / 'data',
                          root / 'state' / 'run', root / 'state' / 'config')
if layout == 'legacy':
    data = root / 'legacy-data'
    roots = DistributionRoots(artifact, artifact, data, data / 'console' / 'run', data / 'console' / 'run')
for key, value in roots.release_environment().items(): os.environ[key] = value
from console_runtime import installation, setup
from console_runtime import windows_installation as windows
from console_runtime.paths import ResolvedEmhRoots
carrier = Path(sys.executable).resolve().parent
assert Path(installation.__file__).resolve().is_relative_to(carrier)
assert hasattr(windows.Scheduler, 'reconcile_security')
assert all(Path(p).resolve().is_relative_to(carrier) for p in sys.path if p)
assert sys.flags.isolated and Path(sys.prefix).resolve() == carrier
assert os.environ['PYTHONHOME'] == str(root / 'hostile')
assert os.environ['PYTHONPATH'] == str(root / 'hostile')
assert Path.cwd() == root and root != carrier
print(json.dumps({'phase':'ARTIFACT_CARRIER', 'carrier':str(carrier),
    'target':str(artifact), 'isolated':bool(sys.flags.isolated),
    'source_checkout_on_import_path':False, 'security_reconciliation_present':True}), flush=True)
routes = ResolvedEmhRoots.resolve(state_root=root / 'state', install_root=artifact,
    resource_root=artifact, data_root=roots.data_root, config_root=roots.config_root,
    run_root=roots.runtime_root)
manager = installation.Installation(root)
select_manager = manager
if old_pending == '1':
    # Load exact verified old candidate modules from the OLD target artifact,
    # not a handwritten approximation of its coordinator or record schema.
    import importlib.util, uuid
    from types import SimpleNamespace
    def old_module(stem):
        spec = importlib.util.spec_from_file_location('console_runtime._fixture_old_' + stem,
            artifact / 'console' / 'console_runtime' / (stem + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    old_windows, old_install = old_module('windows_installation'), old_module('installation')
    old_install.windows = old_windows
    assert not hasattr(old_windows.Scheduler, 'reconcile_security')
    fixed_ids = iter(['6613d9554f0a44ccb56ff61d2f9e70e3', 'a60ffabbd9de451f9a3c33a0c18f5dfa'])
    old_install.uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(fixed_ids, uuid.uuid4().hex)))
    select_manager = old_install.Installation(root, scheduler=old_windows.Scheduler())
legacy_maintenance = None
old_handle = None
if layout == 'legacy':
    # Synthetic historical stores are created in place with the existing owners;
    # no production data, credential, source checkout or venv is copied/moved.
    from types import SimpleNamespace
    roots.config_root.mkdir(parents=True)
    setup._create_canonical_genesis(SimpleNamespace(canonical_root=roots.data_root / 'canonical-main'),
        'project:r6-installation-synthetic', 'R6_INSTALLATION_SYNTHETIC')
    setup.ProjectRegistry(roots.config_root, lock_root=roots.runtime_root / 'locks' / 'project-registry').register('project:r6-installation-synthetic')
    setup.ActorRegistry(config_root=roots.config_root).provision_owner_credential(
        'R6_INSTALLATION_SYNTHETIC', secrets.token_urlsafe(32))
    setup.ActorProjectBindings(config_root=roots.config_root).bind(
        'R6_INSTALLATION_SYNTHETIC', 'project:r6-installation-synthetic')
    # The legacy fixture deliberately has NO graceful protocol. Its launch shape
    # matches the recognized historical owner, but it contains only a test socket.
    shim = roots.data_root / 'console' / 'console_runtime'
    shim.mkdir()
    (shim / '__init__.py').write_text('')
    (shim / 'mcp_server.py').write_text(
        "import socket,time\ns=socket.socket();s.bind(('127.0.0.1',%d));s.listen()\ntime.sleep(240)\n" % port)
    from console_runtime.gateway_lifecycle import _task_xml
    legacy_args = ['-m', 'console_runtime.mcp_server', '--runtime-site-packages',
        str(roots.data_root / '.venv' / 'Lib' / 'site-packages'), '--host', '127.0.0.1',
        '--port', str(port), '--delegation-mode', 'CONFIRM_ON_HIGH_IMPACT', '--projection-restore']
    xml = _task_xml(user=windows.current_sid(), pythonw=Path(legacy_pythonw),
        arguments=legacy_args, working_directory=roots.data_root / 'console')
    if old_pending == '1':
        # Reproduce historical inherited security. Never alter a production Task.
        select_manager.scheduler.folder.RegisterTask(name, xml, 2, windows.current_sid(), None, 3, None)
        task = select_manager.scheduler.observe(name)
    else:
        task = manager.scheduler.register(name, xml)
    manager.scheduler.start(name, task['identity'])
    assert installation._wait(lambda: len(windows.listener_pids(port)) == 1, 15)
    legacy = manager.recognize_legacy(task_name=name, data_root=roots.data_root, port=port)
    old_handle = windows.ProcessHandle(legacy['process']['pid'])
    legacy_maintenance = {'observed_owner': legacy, 'authorization_ref': 'DISPOSABLE_TEST_ONLY'}
selected = select_manager.select(archive=archive, archive_sha256=archive_digest,
    manifest_sha256=manifest_digest, release_order=1, layout=layout,
    data_root=roots.data_root, run_root=roots.runtime_root, config_root=roots.config_root,
    task_name=name, port=port, locator_path=root / 'discovery' / 'locator.json',
    legacy_maintenance=legacy_maintenance, projection_restore=True)
print(json.dumps({'phase':'SELECTED','result':selected}), flush=True)
if layout == 'split_setup':
    setup.orchestrate_setup_product(routes, project_id='project:r6-installation-synthetic',
        actor_id='R6_INSTALLATION_SYNTHETIC', actor_role='OWNER', credential=secrets.token_urlsafe(32),
        installation_control_root=root)
if old_pending == '1':
    try:
        select_manager.resume(timeout=30)
        raise AssertionError('old candidate unexpectedly activated inherited-security target')
    except old_install.InstallationError as exc:
        assert exc.code == 'OWNERSHIP_CONFLICT', exc.code
    record = manager.read()
    pending = record['pending']
    assert pending['id'] == 'a60ffabbd9de451f9a3c33a0c18f5dfa'
    assert pending['target']['selection_id'] == '6613d9554f0a44ccb56ff61d2f9e70e3'
    assert pending['stage'] == 'selected' and record['release_floor'] == 0
    task = manager.scheduler.observe(name)
    assert not task['enabled'] and not task['instances']
    assert task['identity'] != pending['target']['task_identity']
    assert task['definition_identity'] == pending['target']['task_identity']
    before_bytes = (root / installation.RECORD).read_bytes()
    # New artifact owns the planner and executor. No source import or synthetic
    # recovery-plan generator: read projection must preserve all fixture files.
    fixture_files = {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                     for p in root.rglob('*') if p.is_file()}
    plan = manager.plan(expected_operation_id=pending['id'])
    assert plan['status'] == 'RECOVERY_PLAN' and plan['recovery_class'] == 'SECURITY_RECONCILIATION_REQUIRED', plan
    assert plan['required_mutations'][0] == 'APPLY_PLANNED_SECURITY_DESCRIPTOR'
    assert not plan['plan_is_authorization']
    assert fixture_files == {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                             for p in root.rglob('*') if p.is_file()}
    assert manager.scheduler.observe(name) == task
    print(json.dumps({'phase':'ARTIFACT_PLANNER_ZERO_MUTATION_PASS', 'plan':plan}), flush=True)
    original_reconcile = manager.scheduler.reconcile_security
    class Interrupted(BaseException): pass
    def crash_after_descriptor(*args, **kwargs):
        assert plan['required_mutations'][0] == 'APPLY_PLANNED_SECURITY_DESCRIPTOR'
        original_reconcile(*args, **kwargs)
        raise Interrupted()
    manager.scheduler.reconcile_security = crash_after_descriptor
    try:
        manager.resume(expected_operation_id=pending['id'])
        raise AssertionError('fault injection did not interrupt')
    except Interrupted:
        pass
    assert (root / installation.RECORD).read_bytes() == before_bytes
    task = windows.Scheduler().observe(name)
    assert task['identity'] == pending['target']['task_identity'] and not task['enabled']
    def forbidden_repeat(*args, **kwargs): raise AssertionError('blind repeated descriptor write')
    manager.scheduler.reconcile_security = forbidden_repeat
    after_crash_plan = manager.plan(expected_operation_id=pending['id'])
    assert after_crash_plan['status'] == 'RECOVERY_PLAN'
    assert 'APPLY_PLANNED_SECURITY_DESCRIPTOR' not in after_crash_plan['steps']
    started = manager.resume(timeout=30, expected_operation_id=pending['id'])
    assert manager.read()['current'] == pending['target']
    print(json.dumps({'phase':'OLD_PENDING_RECOVERY_PASS', 'operation_id':pending['id'],
        'selection_id':pending['target']['selection_id'], 'target_unchanged':True,
        'old_coordinator_fixture':True, 'new_operation_created':False,
        'crash_after_descriptor_recovered_without_second_write':True}), flush=True)
else:
    assert manager.plan()['status'] == 'RECOVERY_PLAN'
    started = manager.resume(timeout=30)
assert started['status'] == 'RUNNING', started
first = started['process']
print(json.dumps({'phase':'RUNNING','process':first}), flush=True)
if old_handle:
    assert old_handle.exited() and first != legacy['process']
    old_handle.close()
    print(json.dumps({'phase':'LEGACY_MAINTENANCE_RETIREMENT','production_execution':False}), flush=True)
if layout == 'split_setup':
    assert setup.classify_setup_state(routes)['state_class'] == 'RECOGNIZED_COMPLETE_EMH'
    assert not (roots.runtime_root / 'actor-registry.json').exists()
    assert not (roots.runtime_root / 'candidates.jsonl').exists()
else:
    assert not (roots.data_root / 'candidates').exists()
# Crash a fully observed disposable Gateway. No unattended restart is promised.
# Hold its exact incarnation; observe absence before the next controlled start.
with windows.ProcessHandle(first['pid'], allow_maintenance=True) as crashed:
    assert crashed.identity() == first
    import win32api
    win32api.TerminateProcess(crashed.handle, -1073741819)
    assert crashed.exited(5000)
    assert installation._wait(lambda: manager.status()['status'] == 'INSTALLED_STOPPED', 10)
    assert windows.listener_pids(port) == []
    recovered = manager.request('start')
    assert recovered['status'] == 'RUNNING' and recovered['process'] != first
    assert crashed.exited() and windows.listener_pids(port) == [recovered['process']['pid']]
print(json.dumps({'phase':'POST_START_EXIT_NEXT_INVOCATION_RECOVERED','automatic_restart_claimed':False}), flush=True)
stopped = manager.request('stop')
assert stopped['status'] == 'INSTALLED_STOPPED', stopped
again = manager.request('start')
assert again['status'] == 'RUNNING' and again['process'] != first, again
assert manager.request('uninstall')['status'] == 'UNINSTALLED'
assert not (root / 'discovery' / 'locator.json').exists()
assert (roots.config_root / 'actor-registry.json').exists()
assert (roots.data_root / 'canonical-main' / 'events.jsonl').exists()
print(json.dumps({'phase':'PASS','artifact_only':True,'fresh_incarnation':True,
                  'same_stores':True,'data_preserved':True}), flush=True)
'''


NORMAL_CHILD = r'''
import asyncio, hashlib, json, os, secrets, subprocess, sys
from datetime import timedelta
from pathlib import Path
from console_runtime import installation as product, windows_installation as windows
root, source_zip, source_hash, source_manifest, target_zip, target_hash, target_manifest, name, port, interruptions = sys.argv[1:]
root, port = Path(root), int(port)
assert name.startswith('EMH-R6-Test-') and port != 8790
carrier = Path(sys.executable).resolve().parent
source_root = root / 'artifacts' / source_hash
target_root = root / 'artifacts' / target_hash
assert all(Path(p).resolve().is_relative_to(carrier) for p in sys.path if p)
assert Path(product.__file__).resolve().is_relative_to(carrier)
def emit(phase, **facts): print(json.dumps({'phase':phase, **facts}), flush=True)
manager = product.Installation(root)
data, run, config = (root / 'state' / p for p in ('data', 'run', 'config'))
credential = secrets.token_urlsafe(32)  # synthetic fixture only; never emitted
source_driver = root / 'source-bootstrap.py'
source_driver.write_text("""
import json,sys
from pathlib import Path
from console_runtime import installation,setup
from console_runtime.paths import ResolvedEmhRoots
root,archive,ah,mh,name,port=sys.argv[1:]
root=Path(root); artifact=root/'artifacts'/ah
assert Path(installation.__file__).resolve().is_relative_to(Path(sys.executable).parent)
m=installation.Installation(root)
r=m.select(archive=archive,archive_sha256=ah,manifest_sha256=mh,release_order=1,
    layout='split_setup',data_root=root/'state'/'data',run_root=root/'state'/'run',
    config_root=root/'state'/'config',task_name=name,port=int(port),
    locator_path=root/'discovery'/'locator.json',projection_restore=True)
routes=ResolvedEmhRoots.resolve(state_root=root/'state',install_root=artifact,resource_root=artifact)
setup.orchestrate_setup_product(routes,project_id='project:r6-installation-synthetic',
    actor_id='R6_INSTALLATION_SYNTHETIC',actor_role='OWNER',credential=sys.stdin.read(),
    installation_control_root=root)
print(json.dumps({'phase':'OLD_COORDINATOR_SOURCE_INTENT','origin':installation.__file__,
    'private_python':sys.executable,'operation':r}))
""")
subprocess.run([str(source_root/'python.exe'),'-I','-B',str(source_driver),str(root),
    source_zip,source_hash,source_manifest,name,str(port)], input=credential, text=True,
    cwd=root,check=True,timeout=90)
source_started=manager.resume(timeout=60)
assert source_started['status']=='RUNNING' and manager.read()['pending'] is None
source_selection=manager.read()['current']
source_process=source_started['process']
assert windows.path_key(source_process['executable'])==windows.path_key(source_root/'pythonw.exe')

async def smoke():
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    async with streamablehttp_client('http://127.0.0.1:%d/mcp'%port,
            headers={'Authorization':'Bearer '+credential},timeout=timedelta(seconds=60)) as (reader,writer,_):
        async with ClientSession(reader,writer) as session:
            await session.initialize()
            tools=await session.list_tools()
            assert len(tools.tools)==12
            answers={}
            for tool,args in [('emh_actor_context',{}),('emh_project_context',{'project_id':'project:r6-installation-synthetic'}),
                              ('emh_health',{'project_id':'project:r6-installation-synthetic'})]:
                response=await session.call_tool(tool,args)
                body=response.structuredContent
                if body is None: body=json.loads(response.content[0].text)
                assert body['status']=='OK', (tool,body.get('status'))
                answers[tool]=body
            assert answers['emh_actor_context']['result']['actor']['actor_id']=='R6_INSTALLATION_SYNTHETIC'
            return {'canonical_revision':answers['emh_project_context']['canonical_revision'],
                    'project':answers['emh_project_context']['project']['project_id'],
                    'scope':answers['emh_project_context']['scope']}
business_before=asyncio.run(smoke())
authority_files=[data/'canonical-main'/'events.jsonl',config/'actor-registry.json',
                 config/'project-registry.json',config/'actor-project-bindings.json']
authority_before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in authority_files}
emit('NORMAL_SOURCE_RUNNING',process=source_process,selection_id=source_selection['selection_id'],
     pending=None,source_runtime=str(source_root),candidate_coordinator=product.__file__)
proposal=dict(archive=target_zip,archive_sha256=target_hash,manifest_sha256=target_manifest,
    release_order=2,replaces=source_hash,layout='split_setup',data_root=data,run_root=run,
    config_root=config,task_name=name,port=port,locator_path=root/'discovery'/'locator.json',projection_restore=True)
def snapshot():
    result={}
    for p in root.rglob('*'):
        if not p.is_file(): continue
        locked=p.name=='writer.lock' and windows.writer_lock_active(p)
        if locked:
            with p.open('rb',buffering=0) as handle:
                handle.seek(1); raw=handle.read()
        else: raw=p.read_bytes()
        result[str(p.relative_to(root))]=(hashlib.sha256(raw).hexdigest(),p.stat().st_mtime_ns,p.stat().st_size,locked)
    return result
before=snapshot(); task_before=manager.scheduler.observe(name)
assert not target_root.exists(), 'proposed target must not already be materialized in installation'
plan=manager.plan_transfer(**proposal)
assert plan['status']=='PROPOSED_TRANSFER_PLAN',plan
assert plan['transfer_class']=='NORMAL_ARTIFACT_TO_ARTIFACT' and plan['operation_id'] is None
assert snapshot()==before and manager.scheduler.observe(name)==task_before
assert manager.read()['pending'] is None and not plan['plan_is_authorization']
assert plan['source']['artifact']['archive_sha256']==source_hash
assert plan['proposed_target']['artifact']['archive_sha256']==target_hash
emit('NORMAL_PLAN_ZERO_MUTATION',plan=plan)

class Interrupted(BaseException): pass
boundaries=[]
def interrupt(label):
    boundaries.append(label); emit('BOUNDARY_INTERRUPTED',boundary=label); raise Interrupted()
def inject(obj,method,wrapper,action):
    original=getattr(obj,method)
    setattr(obj,method,wrapper(original))
    try:
        action(); raise AssertionError('injection did not fire: '+method)
    except Interrupted: pass
    finally: setattr(obj,method,original)

def after(label):
    def wrap(original):
        def call(*a,**kw): original(*a,**kw); interrupt(label)
        return call
    return wrap

# No hard termination or legacy retirement is admissible in this normal chain.
def forbidden(*a,**kw): raise AssertionError('non-graceful operation in normal transfer')
manager._retire_legacy=forbidden
windows.ProcessHandle.retire_maintenance=forbidden
def exercise_transfer(plan):
    if interruptions == '0':
        selected=manager.select(**proposal,expected_current=plan['expected_current'])
        pending=manager.read()['pending']
        assert selected['operation_id']==pending['id']
        assert not pending['retirement'].get('legacy')
        assert {k:v for k,v in pending['target'].items() if k not in ('selection_id','task_identity')}==plan['proposed_target']
        with windows.ProcessHandle(source_process['pid']) as source_handle:
            completed=manager.resume(timeout=60,expected_operation_id=pending['id'])
            assert completed['status']=='RUNNING' and source_handle.exited()
        return pending['id'],pending['target']
    inject(product.artifacts,'materialize',after('MATERIALIZATION_BEFORE_INTENT'),
           lambda:manager.select(**proposal,expected_current=plan['expected_current']))
    assert manager.read()['pending'] is None and manager.status()['process']==source_process
    assert manager.plan()['status']=='NO_PENDING_OPERATION'
    plan=manager.plan_transfer(**proposal)
    inject(manager,'save',after('INTENT_PERSISTED'),lambda:manager.select(**proposal,expected_current=plan['expected_current']))
    pending=manager.read()['pending']; operation=pending['id']; target_selection=pending['target']
    assert pending['before']==source_selection and not pending['retirement'].get('legacy')
    assert target_selection['selection_id']!=source_selection['selection_id']
    assert {k:v for k,v in target_selection.items() if k not in ('selection_id','task_identity')}==plan['proposed_target']
    def recovery():
        p=manager.plan(expected_operation_id=operation)
        assert p['status']=='RECOVERY_PLAN',p
        assert p['operation_id']==operation and p['expected_target']==target_selection
        emit('NORMAL_RECOVERY_PLAN',boundary=boundaries[-1],steps=p['steps'])
        return p
    recovery()
    with windows.ProcessHandle(source_process['pid']) as source_handle:
        inject(manager,'_retire',after('SOURCE_GRACEFUL_EXIT'),lambda:manager.resume(timeout=60,expected_operation_id=operation))
        assert source_handle.exited() and windows.listener_pids(port)==[]
    recovery()
    inject(manager.scheduler,'register',after('TARGET_TASK_REGISTERED'),lambda:manager.resume(timeout=60,expected_operation_id=operation))
    recovery()
    def selected_write(original):
        def call(record):
            original(record)
            if record['pending'] and record['pending']['stage']=='selected': interrupt('SELECTED_PERSISTED')
        return call
    inject(manager,'save',selected_write,lambda:manager.resume(timeout=60,expected_operation_id=operation))
    recovery()
    def ready_observation(original):
        def call(selection):
            result=original(selection)
            if result['status']=='RUNNING' and selection['selection_id']==target_selection['selection_id']:
                interrupt('TARGET_READINESS_BEFORE_COMMIT')
            return result
        return call
    inject(manager,'observe',ready_observation,lambda:manager.resume(timeout=60,expected_operation_id=operation))
    ready_plan=recovery()
    assert 'START_TARGET' not in ready_plan['steps']
    def final_write(original):
        def call(record):
            original(record)
            if record['pending'] is None: interrupt('FINAL_COMMIT_PERSISTED')
        return call
    inject(manager,'save',final_write,lambda:manager.resume(timeout=60,expected_operation_id=operation))
    return operation,target_selection
operation,target_selection=exercise_transfer(plan)
# Ambiguous final write: inspect first. No blind replay of a committed operation.
assert manager.plan()['status']=='NO_PENDING_OPERATION'
final=manager.status(); record=manager.read()
assert record['pending'] is None and record['current']==target_selection
assert final['status']=='RUNNING' and final['process']!=source_process
assert windows.path_key(final['process']['executable'])==windows.path_key(target_root/'pythonw.exe')
assert windows.listener_pids(port)==[final['process']['pid']]
assert source_root.is_dir()
assert business_before==asyncio.run(smoke())
assert authority_before=={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in authority_files}
target_process=final['process']
with windows.ProcessHandle(target_process['pid']) as handle:
    stopped=manager.request('stop')
    assert stopped['status']=='INSTALLED_STOPPED' and handle.exited()
    assert windows.listener_pids(port)==[]
restarted=manager.request('start')
assert restarted['status']=='RUNNING' and restarted['process']!=target_process
assert restarted['process']['executable']==target_process['executable']
assert business_before==asyncio.run(smoke())
emit('NORMAL_ARTIFACT_TRANSFER_PASS',source_artifact=source_hash,target_artifact=target_hash,
    coordinator=product.__file__,target_runtime=restarted['process'],operation_id=operation,
    boundaries=boundaries,source_graceful_stop=True,target_graceful_restart=True,
    business_facts_readback=True,authority_bytes_preserved=True,legacy_retirement=False,
    source_artifact_preserved=True,non_elevated='NOT_PROVEN')
assert manager.request('uninstall')['status']=='UNINSTALLED'
emit('PASS',artifact_only=True,normal_transfer=True)
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--layout", choices=("split_setup", "legacy"), default="split_setup")
    parser.add_argument("--old-target-archive")
    parser.add_argument("--old-target-sha256")
    parser.add_argument("--old-target-manifest-sha256")
    parser.add_argument('--normal-transfer', action='store_true', help='Old artifact source to target, no legacy fixture')
    parser.add_argument('--interrupt-normal-transfer', action='store_true')
    args = parser.parse_args()
    old_inputs = (args.old_target_archive, args.old_target_sha256, args.old_target_manifest_sha256)
    if args.normal_transfer and (not all(old_inputs) or args.layout != 'split_setup'):
        parser.error('normal transfer requires all old artifact anchors and split_setup')
    if args.interrupt_normal_transfer and not args.normal_transfer:
        parser.error('normal fault injection requires --normal-transfer')
    if any(old_inputs) and (not all(old_inputs) or not args.normal_transfer and args.layout != 'legacy'):
        parser.error('old pending recovery requires all three old target anchors and legacy layout')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console"))
    from console_runtime import windows_installation as windows
    from console_runtime import artifact_verification as artifacts
    suffix = uuid.uuid4().hex
    root = Path.home() / (".emh-r6-system-" + suffix)
    name = "EMH-R6-Test-" + suffix
    windows.protect_new_directory(root)
    parent = root / "artifacts"
    windows.protect_new_directory(parent)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port != 8790
    try:
        carrier_parent = parent
        if args.normal_transfer:
            carrier_parent = root / 'coordinator'
            windows.protect_new_directory(carrier_parent)
        target = artifacts.materialize(args.archive, archive_sha256=args.archive_sha256,
            manifest_sha256=args.manifest_sha256, destination_parent=carrier_parent)
        if all(old_inputs):
            artifacts.materialize(args.old_target_archive, archive_sha256=args.old_target_sha256,
                manifest_sha256=args.old_target_manifest_sha256, destination_parent=parent)
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("EMH_", "PYTHON", "GIT_"))}
        environment.update(PYTHONHOME=str(root / "hostile"), PYTHONPATH=str(root / "hostile"),
                           EMH_DATA_ROOT=str(root / "hostile-data"),
                           EMH_RUN_DIR=str(root / "hostile-run"))
        if args.normal_transfer:
            driver = root / 'normal-transfer-driver.py'
            driver.write_text(NORMAL_CHILD, encoding='utf-8')
            command = [str(target/'python.exe'), '-I', '-B', str(driver), str(root),
                args.old_target_archive,args.old_target_sha256,args.old_target_manifest_sha256,
                args.archive,args.archive_sha256,args.manifest_sha256,name,str(port),
                '1' if args.interrupt_normal_transfer else '0']
        else:
            command = [str(target / "python.exe"), "-I", "-B", "-c", CHILD,
            str(root), args.old_target_archive or args.archive,
            args.old_target_sha256 or args.archive_sha256,
            args.old_target_manifest_sha256 or args.manifest_sha256, name, str(port),
            args.layout, str(Path(sys._base_executable).resolve().with_name('pythonw.exe')),
            '1' if all(old_inputs) else '0']
        completed = subprocess.run(command,
            env=environment, cwd=root, stdin=subprocess.DEVNULL, timeout=600 if args.normal_transfer else 240, check=False)
        print(json.dumps({"child_exit": completed.returncode, "test_root": str(root),
                          "test_task": name}), flush=True)
        return completed.returncode
    finally:
        # Test-owned cleanup is deliberately separate from the product result.
        # Even after failure, no production resource can enter these operations.
        scheduler = windows.Scheduler()
        observed = scheduler.observe(name)
        if observed:
            scheduler.enable(name, observed["identity"], False)
            for instance in observed["instances"]:
                with windows.ProcessHandle(instance["engine_pid"], allow_maintenance=True) as process:
                    details = windows.process_details(process.pid)
                    artifact_process = (process.executable.startswith(windows.path_key(root) + os.sep)
                                        and str(root) in details['argv'])
                    legacy_fixture = (args.layout == 'legacy'
                        and process.executable == windows.path_key(Path(sys._base_executable).resolve().with_name('pythonw.exe'))
                        and observed['actions'][0]['cwd'] == windows.path_key(root / 'legacy-data' / 'console')
                        and details['argv'][1:] == observed['actions'][0]['arguments']
                        and details['argv'][1:3] == ['-m', 'console_runtime.mcp_server'])
                    assert process.sid == windows.current_sid() and (artifact_process or legacy_fixture)
                    process.retire_maintenance(process.identity())
                    assert process.exited(5000)
            import time
            deadline = time.monotonic() + 5
            while scheduler.observe(name)["instances"] and time.monotonic() < deadline:
                time.sleep(.1)
            scheduler.delete(name, observed["identity"])
        assert scheduler.observe(name) is None
        # Retain the isolated files on failure for diagnosis; they are not selected
        # by the machine's production installation and are never rollback evidence.
        print(json.dumps({"disposable_task_removed": True, "evidence_root": str(root)}), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
