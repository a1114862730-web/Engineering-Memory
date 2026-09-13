"""Pure/observational backend checks; disposable OS tests require explicit opt-in."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import windows_installation as windows
from console_runtime.gateway_lifecycle import _task_xml


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows platform backend")


def test_current_process_incarnation_and_listener():
    with windows.ProcessHandle(os.getpid()) as process:
        assert process.identity()["owner_sid"] == windows.current_sid()
        assert not process.exited()
        with pytest.raises(windows.WindowsInstallationError):
            process.retire_maintenance(process.identity())
    assert windows.split_command(subprocess.list2cmdline(["a b", "c", "d e"])) == ["a b", "c", "d e"]


def test_absent_task_is_distinct_from_access_failure():
    assert windows.Scheduler().observe("EMH-R6-Test-" + uuid.uuid4().hex) is None


@pytest.mark.parametrize('code', [-2147216629, -2147024891])
def test_expired_com_instance_is_not_confused_with_access_failure(code):
    from types import SimpleNamespace
    class Error(Exception):
        excepinfo = (0, None, None, None, 0, code)
    class Expired:
        @property
        def Path(self): raise Error()
    scheduler = object.__new__(windows.Scheduler)
    scheduler.service = SimpleNamespace(GetRunningTasks=lambda _: [Expired()])
    if code == -2147216629:
        assert scheduler.instances('EMH-R6-Test-Expired') == []
    else:
        with pytest.raises(Error): scheduler.instances('EMH-R6-Test-Expired')


def test_locator_compare_delete_pins_the_same_file(tmp_path):
    path = tmp_path / "locator.json"
    replacement = tmp_path / "replacement.json"
    path.write_text('{"owner":"old"}')
    replacement.write_text('{"owner":"new"}')
    def predicate(value):
        assert value == {"owner": "old"}
        with pytest.raises(OSError):
            os.replace(replacement, path)
        return True
    assert windows.remove_matching_json(path, predicate)
    assert not path.exists() and replacement.exists()
    os.replace(replacement, path)
    assert not windows.remove_matching_json(path, lambda value: value.get("owner") == "old")
    assert path.exists()


def test_task_security_principal_action_and_settings_are_identity_bound(tmp_path):
    scheduler = windows.Scheduler()
    xml = _task_xml(user=windows.current_sid(),
        pythonw=Path(sys._base_executable).resolve().with_name('pythonw.exe'),
        arguments=['-I', '-B', '-c', 'pass'], working_directory=tmp_path)
    identity = scheduler.plan(xml)['identity']
    for old, new in [('<MultipleInstancesPolicy>IgnoreNew', '<MultipleInstancesPolicy>Queue'),
                     ('<RunLevel>LeastPrivilege', '<RunLevel>HighestAvailable'),
                     ('<Count>3', '<Count>2'), ('<Hidden>true', '<Hidden>false'),
                     ('<Arguments>-I -B -c pass', '<Arguments>-I -B -c other')]:
        assert old in xml
        assert scheduler.plan(xml.replace(old, new))['identity'] != identity
    definition = scheduler.service.NewTask(0)
    definition.XmlText = xml
    changed_owner = scheduler.security_descriptor().replace('O:' + windows.current_sid(), 'O:SY')
    assert scheduler.describe(definition, changed_owner)['identity'] != identity
    with pytest.raises(windows.WindowsInstallationError, match='CROSS_USER_WRITABLE_TASK'):
        scheduler.describe(definition, scheduler.security_descriptor() + '(A;;FA;;;AU)')
    definition.Settings.IdleSettings.RestartOnIdle = not definition.Settings.IdleSettings.RestartOnIdle
    assert scheduler.describe(definition)['identity'] != identity


@pytest.mark.skipif(os.environ.get('EMH_WINDOWS_DISPOSABLE_TEST') != '1',
                    reason='explicit disposable Scheduler gate required')
def test_queued_task_is_not_equivalent_to_supported_ignore_new(tmp_path):
    scheduler = windows.Scheduler()
    name = 'EMH-R6-Test-' + uuid.uuid4().hex
    started = tmp_path / 'queued.json'
    code = ('import os,json,time;from pathlib import Path;'
            'p=Path(%r);rows=json.loads(p.read_text()) if p.exists() else [];'
            'rows.append(os.getpid());p.write_text(json.dumps(rows));time.sleep(120)' % str(started))
    xml = _task_xml(user=windows.current_sid(),
        pythonw=Path(sys._base_executable).resolve().with_name('pythonw.exe'),
        arguments=['-I', '-B', '-c', code], working_directory=tmp_path)
    desired = scheduler.plan(xml)['identity']
    queued_xml = xml.replace('<MultipleInstancesPolicy>IgnoreNew', '<MultipleInstancesPolicy>Queue')
    row = scheduler.register(name, queued_xml)
    identity = row['identity']
    try:
        assert desired != identity and row['settings']['MultipleInstances'] == 1
        scheduler.start(name, identity)
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline: time.sleep(.1)
        first = json.loads(started.read_text())[0]
        scheduler.start(name, identity)
        time.sleep(.5)
        assert json.loads(started.read_text()) == [first]
        with pytest.raises(windows.WindowsInstallationError, match='OWNERSHIP_CONFLICT'):
            scheduler.enable(name, desired, False)
        scheduler.enable(name, identity, False)
        with windows.ProcessHandle(first, allow_maintenance=True) as process:
            assert windows.process_details(first)['argv'][1:] == ['-I','-B','-c',code]
            process.retire_maintenance(process.identity())
            assert process.exited(5000)
        # Observe queued retirement rather than assuming disabled means drained.
        deadline = time.monotonic() + 5
        while scheduler.observe(name)['instances'] and time.monotonic() < deadline: time.sleep(.1)
        print('QUEUE_AFTER_DISABLE_AND_EXACT_EXIT', scheduler.observe(name))
    finally:
        scheduler.enable(name, identity, False)
        # Exactly this test's running/queued COM instances, never Task /End by name.
        for item in scheduler.instances(name): item.Stop()
        deadline = time.monotonic() + 10
        while scheduler.observe(name)['instances'] and time.monotonic() < deadline:
            for row in scheduler.observe(name)['instances']:
                if row['engine_pid']:
                    try:
                        with windows.ProcessHandle(row['engine_pid'], allow_maintenance=True) as process:
                            assert windows.process_details(process.pid)['argv'][1:] == ['-I','-B','-c',code]
                            process.retire_maintenance(process.identity())
                    except windows.ProcessNotRunning: pass
            time.sleep(.1)
        scheduler.delete(name, identity)
        assert scheduler.observe(name) is None


@pytest.mark.skipif(os.environ.get("EMH_WINDOWS_DISPOSABLE_TEST") != "1",
                    reason="explicit disposable Scheduler gate required")
def test_disposable_scheduler_platform_semantics(tmp_path):
    name = "EMH-R6-Test-" + uuid.uuid4().hex
    scheduler = windows.Scheduler()
    # No production name can enter this test's mutations, including cleanup.
    assert name.startswith("EMH-R6-Test-")
    runtime_file = tmp_path / "observed.json"
    exit_file = tmp_path / "exit"
    program = (
        "import os,socket,time,json;from pathlib import Path;"
        "s=socket.socket();s.bind(('127.0.0.1',0));s.listen();"
        "Path(%r).write_text(json.dumps({'pid':os.getpid(),'port':s.getsockname()[1]}));"
        "\nwhile not Path(%r).exists():time.sleep(.1)\n" % (str(runtime_file), str(exit_file)))
    xml = _task_xml(user=windows.current_sid(), pythonw=Path(sys._base_executable).resolve().with_name("pythonw.exe"),
                    arguments=["-I", "-B", "-c", program], working_directory=tmp_path)
    # Test the documented exact-instance limitation with a task that permits
    # maintenance termination, not the production graceful-only definition.
    xml = xml.replace("<AllowHardTerminate>false", "<AllowHardTerminate>true")
    process = None
    observed = scheduler.register(name, xml)
    identity = observed["identity"]
    try:
        print('TASK_SECURITY_EXPECTED', scheduler.security_descriptor())
        print('TASK_SECURITY_ACTUAL', scheduler.task(name).GetSecurityDescriptor(5))
        print('TASK_PLAN', scheduler.plan(xml))
        assert identity == scheduler.plan(xml)['identity']
        assert observed["enabled"]
        assert observed["principal"] == windows.current_sid()
        assert observed["run_level"] == 0 and observed["logon_type"] == 3
        instance = scheduler.task(name).Run(None)
        guid = instance.InstanceGuid
        deadline = time.monotonic() + 15
        while not runtime_file.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        body = json.loads(runtime_file.read_text())
        process = windows.ProcessHandle(body["pid"], allow_maintenance=True)
        assert windows.listener_pids(body["port"]) == [body["pid"]]
        details = windows.process_details(body["pid"])
        running = scheduler.observe(name)
        deadline = time.monotonic() + 5
        while not running["instances"] and time.monotonic() < deadline:
            time.sleep(.1)
            running = scheduler.observe(name)
        print("TASK_RUNNING_OBSERVATION", json.dumps(running))
        instance.Refresh()
        print("DIRECT_INSTANCE", instance.State, instance.EnginePID,
              "TASK_STATE", scheduler.task(name).State,
              "COLLECTION_COUNT", scheduler.task(name).GetInstances(0).Count,
              "SERVICE_COUNT", scheduler.service.GetRunningTasks(1).Count)
        assert len(running["instances"]) == 1
        engine = running["instances"][0]["engine_pid"]
        print("SCHEDULER_CORRELATION", json.dumps({"engine_pid": engine,
              "process_pid": body["pid"], "parent_pid": details["parent_pid"]}))
        assert engine in (body["pid"], details["parent_pid"])
        # Demand-start under IgnoreNew cannot create a second owner.
        scheduler.start(name, identity)
        assert len(scheduler.observe(name)["instances"]) == 1
        disabled = scheduler.enable(name, identity, False)
        assert not disabled["enabled"] and not process.exited()
        with pytest.raises(Exception):
            scheduler.start(name, identity)
        try:
            scheduler.stop_instance(name, identity, guid)
            stop_result = "ACCEPTED"
        except Exception as exc:
            stop_result = str(getattr(exc, "hresult", type(exc).__name__))
        print("DISABLED_EXACT_INSTANCE_STOP", stop_result)
        if not process.exited(2000):
            process.retire_maintenance(process.identity())
        assert process.exited(5000)
        assert windows.listener_pids(body["port"]) == []
        print("EXACT_HANDLE_EXIT_AND_LISTENER_RELEASE", True)
    finally:
        current = scheduler.observe(name)
        if current:
            scheduler.enable(name, identity, False)
        if process and not process.exited():
            process.retire_maintenance(process.identity())
            assert process.exited(5000)
        if process:
            process.close()
        deadline = time.monotonic() + 10
        while (scheduler.observe(name) or {}).get("instances") and time.monotonic() < deadline:
            time.sleep(.1)
        scheduler.delete(name, identity)
        assert scheduler.observe(name) is None


@pytest.mark.skipif(os.environ.get("EMH_WINDOWS_DISPOSABLE_TEST") != "1",
                    reason="explicit disposable Scheduler gate required")
def test_real_startup_action_failure_retry(tmp_path):
    from datetime import datetime, timedelta
    scheduler = windows.Scheduler()
    name = "EMH-R6-Test-" + uuid.uuid4().hex
    counter = tmp_path / "restart.json"
    missing_cwd = tmp_path / "initially-missing-working-directory"
    code = ("import json,os,time;from pathlib import Path;"
        "p=Path(%r);rows=json.loads(p.read_text()) if p.exists() else [];"
        "rows.append(os.getpid());p.write_text(json.dumps(rows));"
        "time.sleep(120)" % str(counter))
    xml = _task_xml(user=windows.current_sid(), pythonw=Path(sys._base_executable).resolve().with_name("pythonw.exe"),
        arguments=["-I", "-B", "-c", code], working_directory=missing_cwd)
    xml = xml.replace("<Count>3</Count>", "<Count>1</Count>")
    # Exactly one time trigger; no demand run, logon, task update, or diagnostic
    # channel is needed. A failed action launch creates no Python incarnation.
    import re
    boundary = (datetime.now().astimezone() + timedelta(seconds=5)).isoformat(timespec="seconds")
    xml = re.sub(r"<Triggers>.*?</Triggers>",
        "<Triggers><TimeTrigger><StartBoundary>%s</StartBoundary>"
        "<Enabled>true</Enabled></TimeTrigger></Triggers>" % boundary, xml, flags=re.S)
    row = scheduler.register(name, xml)
    identity = row["identity"]
    try:
        first_deadline = time.monotonic() + 15
        while (scheduler.task(name).LastTaskResult & 0xffffffff) != 0x8007010b and time.monotonic() < first_deadline:
            time.sleep(.1)
        task = scheduler.task(name)
        assert (task.LastTaskResult & 0xffffffff) == 0x8007010b
        first_run = task.LastRunTime
        attempts = [{"last_run": str(first_run), "result": "ACTION_LAUNCH_FAILED"}]
        assert not counter.exists() and not scheduler.observe(name)["instances"]
        missing_cwd.mkdir()  # Repair only the disposable input; never re-run Task.
        deadline = time.monotonic() + 85
        rows = []
        while not rows and time.monotonic() < deadline:
            if counter.exists():
                try:
                    rows = json.loads(counter.read_text())
                except ValueError:
                    pass
            time.sleep(.2)
        assert len(rows) == 1  # Two launch attempts, NOT two runtime crashes.
        task = scheduler.task(name)
        assert task.LastRunTime > first_run
        assert task.LastTaskResult == 0x41301
        with windows.ProcessHandle(rows[0]) as process:
            assert not process.exited()
            assert process.identity()["owner_sid"] == windows.current_sid()
            assert windows.process_details(rows[0])["argv"][1:] == ["-I", "-B", "-c", code]
            assert [item["engine_pid"] for item in scheduler.observe(name)["instances"]] == rows
        attempts.append({"last_run": str(task.LastRunTime), "result": "ACTION_RUNNING"})
        assert len(attempts) == 2
        print("STARTUP_FAILURE_RETRY", {"attempts": attempts, "runtime_incarnations": len(rows)})
    finally:
        scheduler.enable(name, identity, False)
        for instance in scheduler.observe(name)["instances"]:
            try:
                with windows.ProcessHandle(instance["engine_pid"], allow_maintenance=True) as process:
                    assert windows.process_details(process.pid)["argv"][1:] == ["-I", "-B", "-c", code]
                    process.retire_maintenance(process.identity())
                    assert process.exited(5000)
            except windows.ProcessNotRunning:
                pass
        deadline = time.monotonic() + 5
        while scheduler.observe(name)["instances"] and time.monotonic() < deadline:
            time.sleep(.1)
        scheduler.delete(name, identity)
        assert scheduler.observe(name) is None
