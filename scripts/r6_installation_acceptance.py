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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--layout", choices=("split_setup", "legacy"), default="split_setup")
    parser.add_argument("--old-target-archive")
    parser.add_argument("--old-target-sha256")
    parser.add_argument("--old-target-manifest-sha256")
    args = parser.parse_args()
    old_inputs = (args.old_target_archive, args.old_target_sha256, args.old_target_manifest_sha256)
    if any(old_inputs) and (not all(old_inputs) or args.layout != 'legacy'):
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
        target = artifacts.materialize(args.archive, archive_sha256=args.archive_sha256,
            manifest_sha256=args.manifest_sha256, destination_parent=parent)
        if all(old_inputs):
            artifacts.materialize(args.old_target_archive, archive_sha256=args.old_target_sha256,
                manifest_sha256=args.old_target_manifest_sha256, destination_parent=parent)
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("EMH_", "PYTHON", "GIT_"))}
        environment.update(PYTHONHOME=str(root / "hostile"), PYTHONPATH=str(root / "hostile"),
                           EMH_DATA_ROOT=str(root / "hostile-data"),
                           EMH_RUN_DIR=str(root / "hostile-run"))
        completed = subprocess.run([str(target / "python.exe"), "-I", "-B", "-c", CHILD,
            str(root), args.old_target_archive or args.archive,
            args.old_target_sha256 or args.archive_sha256,
            args.old_target_manifest_sha256 or args.manifest_sha256, name, str(port),
            args.layout, str(Path(sys._base_executable).resolve().with_name('pythonw.exe')),
            '1' if all(old_inputs) else '0'],
            env=environment, cwd=root, stdin=subprocess.DEVNULL, timeout=240, check=False)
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
