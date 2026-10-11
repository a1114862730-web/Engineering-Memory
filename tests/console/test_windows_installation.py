"""Pure/observational backend checks; disposable OS tests require explicit opt-in."""
import json
import os
from contextlib import nullcontext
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


def test_dependency_file_guard_denies_write_and_delete_sharing(
        tmp_path, monkeypatch):
    import win32file
    path = tmp_path / "dependency.exe"
    path.write_bytes(b"reviewed dependency")
    captured = {}

    class Handle:
        def Close(self):
            captured["closed"] = True

    def create_file(name, access, share, security, disposition, flags, template):
        captured.update(name=name, access=access, share=share,
                        disposition=disposition, flags=flags)
        return Handle()

    monkeypatch.setattr(windows, "path_guard", lambda value: nullcontext())
    monkeypatch.setattr(windows, "assert_regular", lambda value: None)
    monkeypatch.setattr(windows, "assert_acl", lambda *args, **kwargs: None)
    monkeypatch.setattr(win32file, "CreateFile", create_file)

    with windows.dependency_file_guard(path):
        assert captured["share"] == 0x1

    assert captured == {
        "name": str(path), "access": 0x80000000, "share": 0x1,
        "disposition": 3, "flags": 0x80 | 0x00200000,
        "closed": True,
    }


def g1_os_world(tmp_path, monkeypatch, *, source=None, before=None):
    """Inject OS observations, retaining the production binder and classifier."""
    from types import SimpleNamespace
    source = Path(source or tmp_path / "source")
    package = source / "console/console_runtime"
    package.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "server.py", "stdio_connector.py", "tunnel_resident.py", "resident.py"):
        (package / name).write_text("# synthetic launch source\n")
    runtime = tmp_path / "external-python"
    runtime.mkdir(exist_ok=True)
    executable = runtime / "pythonw.exe"
    executable.write_bytes(b"synthetic physical executable")
    (runtime / "python311._pth").write_text(str(source / "console") + "\n")
    identity = {"pid": 90000011, "creation_time": 123456, "executable": windows.path_key(executable),
                "owner_sid": "synthetic-owner"}
    args = ["-m", "console_runtime.server", "--host", "127.0.0.1", "--port", "19192",
        "--canonical-root", str(source / "canonical-main"), "--run-dir", str(source / "console/run"),
        "--readmodel-dir", str(source / "readmodel/generated-v0.1")]
    action = {"type": 0, "path": str(executable), "arguments": args, "cwd": str(source / "console")}
    task = {"identity": "d" * 64, "definition_security_valid": True, "principal": "synthetic-owner", "actions": [action],
        "instances": [{"guid": "synthetic-instance", "engine_pid": identity["pid"], "state": 4}],
        "enabled": True, "state": 4}
    world = SimpleNamespace(source=source, executable=executable, identity=identity, task=task,
        argv=[str(executable), *args], live=True, stop_calls=[], exit_on_stop=True, rows=None)
    world.before = before or {"task_name": "GATEWAY", "port": 19191,
        "roots": {"install_root": str(tmp_path / "artifact"), "data_root": str(tmp_path / "data")}}
    original_handle = windows.ProcessHandle
    class Handle:
        def __new__(cls, pid, **kwargs):
            if pid == os.getpid(): return original_handle(pid, **kwargs)
            return super().__new__(cls)
        def __init__(self, pid, **kwargs):
            assert pid == world.identity["pid"]
            if not world.live: raise windows.ProcessNotRunning()
        def identity(self): return dict(world.identity)
        def exited(self, wait_ms=0): return not world.live
        def __enter__(self): return self
        def __exit__(self, *_): pass
    def rows(candidate_pids):
        if world.rows is not None: return [row for row in world.rows if row["pid"] in candidate_pids]
        return [{"pid": world.identity["pid"], "name": "pythonw.exe",
            "executable": str(executable)}] if world.live and world.identity["pid"] in candidate_pids else []
    def stop(name, identity, instance):
        assert name == "EMH-Console-Autostart" and identity == task["identity"]
        assert instance == task["instances"][0]["guid"]
        world.stop_calls.append((name,identity,instance))
        if world.exit_on_stop:
            world.live=False; task.update(instances=[], state=3)
    monkeypatch.setattr(windows, "ProcessHandle", Handle)
    monkeypatch.setattr(windows, "writer_process_rows", rows)
    def details(pid, *, project=None):
        if world.rows is not None and world.rows[0].get("executable") is None:
            raise windows.WindowsInstallationError("PROCESS_COMMAND_UNAVAILABLE")
        return project(world.argv) if project else {"parent_pid": 0, "argv": world.argv}
    monkeypatch.setattr(windows, "process_details", details)
    monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [identity["pid"]] if port == 19192 and world.live else [])
    monkeypatch.setattr(windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(windows, "assert_acl", lambda *args, **kwargs: None)  # Inject trusted filesystem observation.
    world.stop = stop
    return world


def _g1_members(world):
    from console_runtime.writer_cohort import cohort
    return cohort(windows.rollout_writer_snapshot(tasks={"EMH-Console-Autostart":world.task},
        source_root=world.source, before=world.before, legacy=None, carrier=None))


def g1_legacy_shape(world, monkeypatch):
    site = world.source / ".venv/Lib/site-packages"
    site.mkdir(parents=True)
    args = ["-m", "console_runtime.server", "--runtime-site-packages", str(site),
            "--host", "127.0.0.1", "--port", "8787"]
    world.argv = [str(world.executable), *args]
    world.task["actions"][0]["arguments"] = args
    world.task.update(definition_security_valid=True, definition_identity="a" * 64)
    world.listeners = [world.identity["pid"]]
    monkeypatch.setattr(windows, "cold_listener_pids", lambda port:
        list(world.listeners) if port == 8787 and world.live else [])
    return world


@pytest.mark.parametrize("attack", ["none", "wrong-task", "security", "definition", "instance",
    "owner", "executable", "module", "site-args", "host", "port", "listener", "two-instances", "unbound"])
def test_g1_legacy_production_shape_authority(tmp_path, monkeypatch, attack):
    from console_runtime.writer_cohort import cohort, LEGACY_CONSOLE, RETIREMENT_ONLY
    world = g1_legacy_shape(g1_os_world(tmp_path, monkeypatch), monkeypatch)
    tasks = {"EMH-Console-Autostart": world.task}
    if attack == "wrong-task": tasks = {"OTHER": world.task}
    if attack == "security": world.task["definition_security_valid"] = False
    if attack == "definition": world.task.pop("definition_identity")
    if attack == "instance": world.task["instances"][0]["engine_pid"] += 1
    if attack == "owner": world.identity["owner_sid"] = "other-owner"
    if attack == "executable": world.task["actions"][0]["path"] = str(tmp_path / "other.exe")
    if attack == "module": world.argv[2] = "console_runtime.other"
    if attack == "site-args": world.argv[4] = str(tmp_path / "other-site")
    if attack == "host": world.argv[6] = "0.0.0.0"
    if attack == "port": world.argv[8] = "8788"
    if attack in ("module", "host", "port"):
        world.task["actions"][0]["arguments"] = world.argv[1:]
    if attack == "listener": world.listeners = []
    if attack == "two-instances": world.task["instances"].append(dict(world.task["instances"][0]))
    if attack == "unbound": world.task["instances"] = []
    def snapshot():
        return windows.rollout_writer_snapshot(tasks=tasks, source_root=world.source,
            before=world.before, legacy=None, carrier=None)
    if attack == "instance":
        with pytest.raises(windows.WindowsInstallationError, match="INCOMPLETE"): snapshot()
        return
    member, = cohort(snapshot())
    assert member.blocking
    assert member.stoppable is (attack == "none")
    assert world.stop_calls == []
    if attack == "none":
        assert member.role == LEGACY_CONSOLE
        assert member.binding["authority"] == RETIREMENT_ONLY
        assert member.binding["store"] is None
        assert member.binding["argv_facts"]["runtime_site_packages_present"]
        assert member.binding["source_path_trust"] == "UNVERIFIED_OR_REJECTED"
    else:
        assert member.role == "UNKNOWN"


def test_g1_legacy_proof_and_activation_separation(tmp_path, monkeypatch):
    from console_runtime import writer_cohort as writers
    world = g1_legacy_shape(g1_os_world(tmp_path, monkeypatch), monkeypatch)
    row = windows.rollout_writer_snapshot(tasks={"EMH-Console-Autostart": world.task},
        source_root=world.source, before=world.before, legacy=None, carrier=None)["observations"][0]
    for key in writers.LEGACY_PROOFS:
        for invalid in (None, False, "true", 1):
            assert not writers.classify({**row, "proof": {**row["proof"], key: invalid}}).stoppable
    for key in writers.RETIREMENT_ONLY:
        assert not writers.classify({**row, "binding": {**row["binding"],
            "authority": {**writers.RETIREMENT_ONLY, key: True}}}).stoppable
    for role in ("CONSOLE", "GATEWAY", "NON_WRITER", "TRUSTED_RUNTIME", "ACTIVATION_ELIGIBLE"):
        assert writers.classify({**row, "role": role}).role == "UNKNOWN"


def test_g1_retirement_reparse_identity_does_not_grant_source_trust(tmp_path, monkeypatch):
    world = g1_legacy_shape(g1_os_world(tmp_path, monkeypatch), monkeypatch)
    alias = tmp_path / "task-pythonw.exe"
    alias.symlink_to(world.executable)
    world.task["actions"][0]["path"] = str(alias)
    assert windows.retirement_file_identity(alias) == windows.retirement_file_identity(world.executable)
    assert _g1_members(world)[0].stoppable
    with pytest.raises(windows.WindowsInstallationError, match="REPARSE"):
        windows.assert_regular(alias)
    def reject(*args, **kwargs):
        raise windows.WindowsInstallationError("CROSS_USER_WRITABLE_PATH")
    monkeypatch.setattr(windows, "assert_acl", reject)
    with pytest.raises(windows.WindowsInstallationError, match="CROSS_USER_WRITABLE_PATH"):
        windows.bound_module_origin(world.executable, "console_runtime.server", world.source)
    assert _g1_members(world)[0].stoppable  # Retirement does not use source trust.


def test_g1_discovery_never_reads_unrelated_secret_argv(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    import win32com.client
    from console_runtime.writer_cohort import cohort
    world = g1_legacy_shape(g1_os_world(tmp_path, monkeypatch), monkeypatch)
    sentinel = "SECRET_SENTINEL"
    accessed = []
    class Unrelated:
        ProcessId = 90000033
        Name = "python.exe"
        ExecutablePath = "C:/unrelated/python.exe"
        @property
        def CommandLine(self):
            accessed.append(sentinel)
            return "python.exe -c sleep --token " + sentinel
    queries = []
    unrelated = [Unrelated() for _ in range(100)]
    def query(sql):
        queries.append(sql)
        assert sql.endswith("WHERE ProcessId=%d" % world.identity["pid"])
        if "CommandLine" in sql:
            return [SimpleNamespace(CommandLine=subprocess.list2cmdline(world.argv), ParentProcessId=0)]
        assert "CommandLine" not in sql
        return [SimpleNamespace(ProcessId=world.identity["pid"],
                    ExecutablePath=str(world.executable))]
    monkeypatch.setattr(win32com.client, "GetObject", lambda _: SimpleNamespace(ExecQuery=query))
    # Restore the real observation entry points after the synthetic OS fixture.
    monkeypatch.setattr(windows, "writer_process_rows", REAL_WRITER_ROWS)
    monkeypatch.setattr(windows, "process_details", REAL_PROCESS_DETAILS)
    snapshot = windows.rollout_writer_snapshot(tasks={"EMH-Console-Autostart": world.task},
        source_root=world.source, before=world.before, legacy=None, carrier=None)
    assert cohort(snapshot)[0].stoppable
    assert not accessed
    result = json.dumps({"snapshot": snapshot, "declarations": [m.declaration() for m in cohort(snapshot)]})
    assert sentinel not in result and "CommandLine" not in result and "arguments" not in result
    assert len([sql for sql in queries if "CommandLine" in sql]) == 1
    world.task["instances"] = []
    queries.clear()
    assert cohort(windows.rollout_writer_snapshot(tasks={}, source_root=world.source,
        before=world.before, legacy=None, carrier=None))[0].role == "UNKNOWN"
    assert not any("CommandLine" in sql for sql in queries)
    world.listeners = []
    assert cohort(windows.rollout_writer_snapshot(tasks={}, source_root=world.source,
        before=world.before, legacy=None, carrier=None)) == ()
    assert len(unrelated)==100 and not accessed
    assert sentinel not in json.dumps(REAL_WRITER_ROWS([]))
    assert sentinel not in capsys.readouterr().out


REAL_WRITER_ROWS = windows.writer_process_rows
REAL_PROCESS_DETAILS = windows.process_details


@pytest.mark.parametrize("source", ["8787", "8790", "bound", "bound-wmi-omission", "bound-pid-reuse",
    "task-identity", "task-security", "task-instance", "task-action", "tunnel-on-writer-port"])
def test_g1_bounded_candidates_never_bypass_unknown(tmp_path, monkeypatch, source):
    from console_runtime.writer_cohort import cohort
    world = g1_os_world(tmp_path, monkeypatch)
    pid = world.identity["pid"]
    tasks = {}; bound = []
    monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [pid] if str(port)==source else [])
    if source.startswith("bound"):
        bound = [dict(world.identity)]
        if source == "bound-wmi-omission": world.rows = []
        if source == "bound-pid-reuse": world.identity["creation_time"] += 1
    if source.startswith("task-"):
        tasks["EMH-Console-Autostart"] = world.task
        if source == "task-identity": world.task["identity"] = None
        if source == "task-security": world.task["definition_security_valid"] = False
        if source == "task-instance": world.task["instances"][0]["guid"] = None
        if source == "task-action": world.task["actions"] = []
    if source == "tunnel-on-writer-port":
        tasks["EMH-MCP-Tunnel"] = world.task
        monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [pid] if port==8787 else [])
    def no_argv(*args, **kwargs): raise AssertionError("unknown candidate must not require argv")
    monkeypatch.setattr(windows, "process_details", no_argv)
    member, = cohort(windows.rollout_writer_snapshot(tasks=tasks, source_root=world.source,
        before=world.before, legacy=None, carrier=world.identity, bound_members=bound))
    assert member.pid == pid and member.role == "UNKNOWN"
    assert member.blocking and not member.stoppable and world.stop_calls == []


@pytest.mark.parametrize("count", [1, 4])
def test_g1_real_unrelated_python_sleep_is_not_candidate(tmp_path, monkeypatch, count):
    from console_runtime.writer_cohort import cohort
    # Natural bounded exit; no process stop primitive is used for this probe.
    children = [subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(2)",
        "--token", "SECRET_SENTINEL"],
        creationflags=subprocess.CREATE_NO_WINDOW) for _ in range(count)]
    try:
        monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [])
        monkeypatch.setattr(windows, "process_details", lambda *a, **k:
            (_ for _ in ()).throw(AssertionError("unrelated raw argv accessed")))
        assert all(child.poll() is None for child in children)
        snapshot = windows.rollout_writer_snapshot(tasks={}, source_root=tmp_path,
            before={"task_name":"SYNTHETIC-GATEWAY", "port":8790, "roots":{}}, legacy=None, carrier=None)
        assert cohort(snapshot) == ()
        assert all(child.poll() is None for child in children)
    finally:
        assert all(child.wait(timeout=10)==0 for child in children)


@pytest.mark.parametrize("attack", ["none", "replaced", "task-unknown", "security-unknown", "listener-changed"])
def test_g1_gateway_binding_survives_bounded_universe(tmp_path, monkeypatch, attack):
    from console_runtime.writer_cohort import cohort
    world=g1_os_world(tmp_path,monkeypatch)
    before={**world.before,"selection_id":"b"*32,"task_identity":world.task["identity"],
        "roots":{**world.before["roots"],"install_root":str(world.executable.parent)}}
    legacy={"process":dict(world.identity),"selection_id":before["selection_id"],"incarnation":"e"*32}
    if attack=="replaced":world.identity["creation_time"]+=1
    if attack=="task-unknown":world.task["identity"]=None
    if attack=="security-unknown":world.task["definition_security_valid"]=False
    monkeypatch.setattr(windows,"cold_listener_pids",lambda port:
        [world.identity["pid"]] if port==before["port"] and attack!="listener-changed" else [])
    member,=cohort(windows.rollout_writer_snapshot(tasks={before["task_name"]:world.task},
        source_root=world.source,before=before,legacy=legacy,carrier=None))
    assert member.blocking
    assert member.role==("GATEWAY" if attack=="none" else "UNKNOWN")
    assert member.stoppable is (attack=="none") and world.stop_calls==[]


def test_g1_tunnel_acl_rejection_is_unknown_ingress_never_forwarder(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from console_runtime.writer_cohort import cohort
    world = g1_os_world(tmp_path, monkeypatch)
    args = ["-m", "console_runtime.tunnel_resident", "--profile-id", "synthetic"]
    world.argv = [str(world.executable), *args]
    world.task["actions"][0]["arguments"] = args
    def reject(*args, **kwargs):
        raise windows.WindowsInstallationError("CROSS_USER_WRITABLE_PATH")
    monkeypatch.setattr(windows, "assert_acl", reject)
    monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [])
    snapshot = windows.rollout_writer_snapshot(tasks={"EMH-MCP-Tunnel": world.task},
        source_root=world.source, before=world.before, legacy=None, carrier=None)
    assert cohort(snapshot) == ()
    ingress = windows.rollout_ingress_observation(SimpleNamespace(observe=lambda name: world.task))
    assert ingress["role"] == "UNKNOWN_INGRESS" and ingress["provenance_status"] == "UNKNOWN"
    assert not ingress["blocks_writer_quiescence"] and not ingress["stoppable"]
    assert ingress["instances"] == world.task["instances"]
    with pytest.raises(windows.WindowsInstallationError, match="CROSS_USER_WRITABLE_PATH"):
        windows.bound_module_origin(world.executable, "console_runtime.tunnel_resident", world.source)


@pytest.mark.parametrize("attack", ["none", "no-task", "instance", "owner", "store", "cwd",
    "exe", "missing-pth", "site-hook", "shadow-package", "argv", "unreadable"])
def test_g1_task_bound_console_source_and_identity(tmp_path, monkeypatch, attack):
    world = g1_os_world(tmp_path, monkeypatch)
    if attack == "no-task": world.task["instances"] = []
    if attack == "instance": world.task["instances"][0]["engine_pid"] += 1
    if attack == "owner": world.identity["owner_sid"] = "another-owner"
    if attack == "store": world.argv[-1] = str(tmp_path / "wrong-store")
    if attack == "cwd": world.task["actions"][0]["cwd"] = str(tmp_path)
    if attack == "exe": world.task["actions"][0]["path"] = str(tmp_path / "other-python.exe")
    if attack == "missing-pth": (world.executable.parent / "python311._pth").unlink()
    if attack == "site-hook": (world.executable.parent / "python311._pth").write_text(str(world.source / "console") + "\nimport site\n")
    if attack == "shadow-package":
        shadow = tmp_path / "shadow"; (shadow / "console_runtime").mkdir(parents=True)
        (world.executable.parent / "python311._pth").write_text(str(shadow) + "\n" + str(world.source / "console") + "\n")
    if attack == "argv": world.argv.append("--unbound")
    if attack == "unreadable": world.rows = [{"pid":90000011,"name":"pythonw.exe","command":None,"executable":None}]
    if attack == "instance":
        with pytest.raises(windows.WindowsInstallationError, match="INCOMPLETE"): _g1_members(world)
    else:
        member, = _g1_members(world)
        assert member.stoppable is (attack == "none")
        assert member.role == ("CONSOLE" if attack == "none" else "UNKNOWN")


@pytest.mark.parametrize("authority", [None, False, 1, "true", {}, True])
def test_g1_authority_is_explicit_boolean(tmp_path, monkeypatch, authority):
    from console_runtime import writer_cohort as writers
    world = g1_os_world(tmp_path, monkeypatch)
    snapshot = windows.rollout_writer_snapshot(tasks={"EMH-Console-Autostart":world.task},
        source_root=world.source,before=world.before,legacy=None,carrier=None)
    observation = snapshot["observations"][0]
    if authority is None: observation.pop("authoritative")
    else: observation["authoritative"] = authority
    assert writers.classify(observation).stoppable is (authority is True)
    for proof in writers.PROOFS:
        bad = {**observation,"authoritative":True,"proof":{**observation["proof"],proof:"true"}}
        assert writers.classify(bad).role == "UNKNOWN"


@pytest.mark.parametrize("module", ["stdio_connector", "tunnel_resident"])
def test_g1_writer_task_forwarder_entry_does_not_exempt_candidate(tmp_path, monkeypatch, module):
    world = g1_os_world(tmp_path, monkeypatch)
    args = ["-m", "console_runtime." + module, "--profile-id", "synthetic"]
    world.argv = [str(world.executable), *args]
    world.task["actions"][0]["arguments"] = args
    monkeypatch.setattr(windows,"cold_listener_pids",lambda port: [])
    member, = _g1_members(world)
    assert member.role == "UNKNOWN" and not member.stoppable and member.blocking
    world.task["instances"] = []
    assert _g1_members(world) == ()


@pytest.mark.parametrize("attack", ["none", "store", "unbound", "wrong-root"])
def test_g1_console_source_absent_from_argv_with_external_interpreter(tmp_path,monkeypatch,attack):
    world=g1_os_world(tmp_path,monkeypatch)
    data=tmp_path/'selected-data';run=data/'console/run'
    world.before['roots'].update(data_root=str(data),runtime_root=str(run))
    args=['-m','console_runtime.server','--host','127.0.0.1','--port','19192',
        '--canonical-root',str(data/'canonical-main'),'--run-dir',str(run),
        '--readmodel-dir',str(data/'readmodel/generated-v0.1')]
    if attack=='store':args[args.index('--run-dir')+1]=str(tmp_path/'unapproved')
    world.argv=[str(world.executable),*args];world.task['actions'][0]['arguments']=args
    assert not world.executable.is_relative_to(world.source)
    assert all(str(world.source).casefold() not in arg.casefold() for arg in world.argv)
    if attack=='unbound':world.task['instances']=[]
    if attack=='wrong-root':world.source=tmp_path/'different-source'
    member,=_g1_members(world)
    assert member.stoppable is (attack=='none')
    if attack=='none':assert member.binding['store']==windows.path_key(run/'candidates.jsonl')
    else:assert member.role=='UNKNOWN'


@pytest.mark.parametrize("complete", [None,False,0,"true"])
def test_g1_incomplete_scan_never_means_empty(complete):
    from console_runtime.writer_cohort import cohort
    with pytest.raises(ValueError,match='INCOMPLETE'):
        cohort({'complete':complete,'observations':[]})


@pytest.mark.parametrize("entry", ["external-cli", "gateway", "console", "script", "task-writer"])
def test_g1_carrier_identity_does_not_exempt_same_process_writer(tmp_path, monkeypatch, entry):
    from console_runtime.writer_cohort import cohort
    world = g1_os_world(tmp_path, monkeypatch)
    monkeypatch.setattr(windows, "cold_listener_pids", lambda port: [])
    world.task["instances"] = []
    args = ["-I", "-B", "-m", "console_runtime.installation", "continue-v2-rollout"]
    if entry == "gateway": args = ["-m", "console_runtime.installation", "run"]
    if entry == "console": args = ["-m", "console_runtime.server"]
    if entry == "script": args = ["unbound.py", "continue-v2-rollout"]
    if entry == "task-writer":
        world.task["instances"] = [{"guid":"writer-instance", "engine_pid":world.identity["pid"], "state":4}]
    world.argv = [str(world.executable), *args]
    members = cohort(windows.rollout_writer_snapshot(tasks={"EMH-Console-Autostart":world.task},
        source_root=world.source, before=world.before, legacy=None, carrier=world.identity))
    if entry == "task-writer":
        member, = members
        assert member.role == "UNKNOWN" and member.blocking and not member.stoppable
    else:
        assert members == ()


def test_g1_real_owned_handle_exit_and_incarnation(tmp_path):
    from console_runtime.writer_cohort import same_identity
    signal = tmp_path / "exit.signal"
    program = "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]);\nwhile not p.exists(): time.sleep(.02)\n"
    (tmp_path / "owned-writer.py").write_text(program)
    child = subprocess.Popen([sys.executable,"-I","-B",str(tmp_path / "owned-writer.py"),str(signal)],cwd=tmp_path)
    try:
        with windows.ProcessHandle(child.pid) as handle:
            identity = handle.identity()
            assert not handle.exited(10)
            assert not same_identity(identity,{**identity,"creation_time":identity["creation_time"]+1})
            signal.write_text("normal owned exit")
            assert handle.exited(5000)
            (tmp_path / "exit-evidence.json").write_text(json.dumps({"process":identity,
                "handle_exit":True,"controller_survived":os.getpid(),"signal":str(signal)}))
        assert child.wait(timeout=5) == 0
    finally:
        signal.touch(exist_ok=True)
        child.wait(timeout=5)


@pytest.mark.parametrize("enabled", [False, True])
def test_m7_structured_task_enabled(enabled):
    import xml.etree.ElementTree as ET
    xml = _task_xml(user="fixture", pythonw="C:/fixture/pythonw.exe", arguments=["-I", "-B"],
        working_directory="C:/fixture", enabled=enabled)
    assert ET.fromstring(xml).find("{*}Settings/{*}Enabled").text == str(enabled).lower()
    with pytest.raises(ValueError):
        _task_xml(user="fixture", pythonw="x", arguments=[], working_directory="x", enabled="false")


@pytest.mark.parametrize("identity,enabled,result", [
    ("before", False, "BEFORE_MATCH"), ("target", False, "TARGET_MATCH"),
    ("target", True, "UNKNOWN_EFFECT"), ("other", False, "UNKNOWN_EFFECT")])
def test_m7_task_migration_classification(identity, enabled, result):
    assert windows.task_migration_effect({"identity": identity, "enabled": enabled}, "before", "target") == result


def test_m7_ipv6_cold_listener_proof_uses_disposable_port():
    import socket
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
        listener.bind(("::1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert port not in (8787, 8790)
        assert os.getpid() in windows.cold_listener_pids(port)


def test_m7_boot_observation(monkeypatch):
    from types import SimpleNamespace
    import win32com.client
    def query(sql):
        assert sql == "SELECT LastBootUpTime FROM Win32_OperatingSystem"
        return [SimpleNamespace(LastBootUpTime="new-boot")]
    monkeypatch.setattr(win32com.client, "GetObject", lambda _: SimpleNamespace(ExecQuery=query))
    assert windows.boot_identity() == "new-boot"


@pytest.mark.parametrize("failure", ["create", "set", "assign", "none"])
def test_single_child_job_failure_is_diagnostic_only(monkeypatch, failure):
    calls = []
    class Function:
        def __init__(self, name, result): self.name, self.result = name, result
        def __call__(self, *args):
            calls.append(self.name)
            return self.result
    class Kernel:
        CreateJobObjectW = Function("create", 0 if failure == "create" else 77)
        SetInformationJobObject = Function("set", 0 if failure == "set" else 1)
        AssignProcessToJobObject = Function("assign", 0 if failure == "assign" else 1)
        CloseHandle = Function("close", 1)
    monkeypatch.setattr(windows.ctypes, "WinDLL", lambda *a, **kw: Kernel())
    job = windows.ChildJob()
    assert job.assign(99) == (failure == "none")
    assert bool(job.diagnostic) == (failure != "none")
    if failure == "none":
        with pytest.raises(windows.WindowsInstallationError, match="SINGLE_CHILD"):
            job.assign(100)
    job.close()
    assert "close" in calls if failure != "create" else "close" not in calls


def test_suspended_child_denies_null_or_mismatched_stop_identity():
    from types import SimpleNamespace
    child = windows.SuspendedApplicationChild.__new__(windows.SuspendedApplicationChild)
    identity = {"pid": 22, "creation_time": 100, "executable": "C:/fixture/pythonw.exe", "owner_sid": "fixture"}
    child.observer = SimpleNamespace(identity=lambda: identity, exited=lambda: False)
    child.resumed = False
    for value in (None, {"process": {**identity, "creation_time": 101}}):
        with pytest.raises(windows.WindowsInstallationError, match="STOP_IDENTITY_UNAVAILABLE"):
            child.resume(value)
    assert not child.resumed


def test_at_birth_job_real_child_cleanup_and_single_child(tmp_path):
    job = windows.ChildJob()
    child = None
    try:
        child = windows.SuspendedApplicationChild([sys.executable, "-c", "import time; time.sleep(60)"],
            dict(os.environ), tmp_path, job=job)
        assert job.assigned and not child.observer.exited()
        with pytest.raises(windows.WindowsInstallationError, match="SINGLE_CHILD_JOB_ONLY"):
            windows.SuspendedApplicationChild([sys.executable, "-c", "pass"], dict(os.environ), tmp_path, job=job)
        child.resume({"process": child.observer.identity()})
        assert not child.observer.exited(50)
        job.close()
        assert child.observer.exited(5000)
    finally:
        job.close()
        if child:
            child.close()


def test_controller_killed_inside_create_process_return_has_no_suspended_orphan(tmp_path):
    # The OS CreateProcess has succeeded; Python has not received its return,
    # assigned self.pid, constructed an observer, or written a runtime record.
    # Only the controller owns the non-inheritable kill-on-close Job handle.
    script = r'''
import ctypes, json, os, sys, time
sys.path.insert(0, sys.argv[1])
from console_runtime import windows_installation as w
job = w.ChildJob()
real = job.kernel.CreateProcessW
class CreateBoundary:
    def __call__(self, *args):
        ok = real(*args)
        if ok:
            print(json.dumps({"pid": args[-1]._obj.pid}), flush=True)
            time.sleep(60)
        return ok
    def __setattr__(self, name, value):
        setattr(real, name, value)
class KernelProxy:
    CreateProcessW = CreateBoundary()
    def __getattr__(self, name): return getattr(kernel, name)
kernel = job.kernel
job.kernel = KernelProxy()
w.SuspendedApplicationChild([sys.executable, '-c', 'import time; time.sleep(60)'],
    dict(os.environ), sys.argv[2], job=job)
'''
    controller = subprocess.Popen([sys.executable, "-B", "-c", script,
        str(Path(windows.__file__).parents[1]), str(tmp_path)], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    child = None
    try:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            line = pool.submit(controller.stdout.readline)
            try:
                pid = json.loads(line.result(timeout=15))["pid"]
            except BaseException:
                controller.kill()
                raise
        child = windows.ProcessHandle(pid)
        assert not child.exited()
        controller.kill()  # Exact test-owned controller Popen handle.
        controller.wait(10)
        assert child.exited(5000), "PERMANENT_SUSPENDED_ORPHAN"
    finally:
        if controller.poll() is None:
            controller.kill()
        controller.communicate(timeout=10)
        if child:
            child.close()


def test_same_file_identity_existing_missing_and_errors(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.write_bytes(b"one")
    assert windows.same_file_identity(first, second) is None
    second.write_bytes(b"two")
    assert windows.same_file_identity(first, second) is False
    alias = tmp_path / "alias"
    os.link(first, alias)
    assert windows.same_file_identity(first, alias) is True
    with monkeypatch.context() as patch:
        patch.setattr(windows.os, "stat", lambda *a, **kw: (_ for _ in ()).throw(PermissionError()))
        with pytest.raises(windows.WindowsInstallationError, match="AMBIGUOUS_PRODUCTION_PATH"):
            windows.same_file_identity(first, second)


def test_token_profile_locator_closes_handle_and_ignores_home(tmp_path, monkeypatch):
    import win32profile
    import win32security
    events = []
    class Token:
        def Close(self): events.append("closed")
    token = Token()
    monkeypatch.setattr(win32security, "OpenProcessToken", lambda *args: token)
    monkeypatch.setattr(win32profile, "GetUserProfileDirectory", lambda actual: str(tmp_path) if actual is token else "wrong")
    monkeypatch.setenv("USERPROFILE", "untrusted-relative")
    monkeypatch.delenv("HOME", raising=False)
    assert windows.current_profile_directory() == tmp_path
    assert events == ["closed"]


def test_owner_lock_probe_is_read_only_and_observes_real_os_lock(tmp_path):
    from runtime.writer_lock import WriterLock
    path = tmp_path / 'missing' / 'writer.lock'
    assert windows.writer_lock_active(path) is False and not path.parent.exists()
    lock = WriterLock(str(tmp_path))
    path = tmp_path / 'writer.lock'
    lock.acquire()
    try:
        assert windows.writer_lock_active(path) is True
    finally:
        lock.release()
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert windows.writer_lock_active(path) is False
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    path.write_bytes(b'')
    with pytest.raises(windows.WindowsInstallationError, match='UNKNOWN'):
        windows.writer_lock_active(path)


@pytest.mark.skipif(os.environ.get('EMH_WINDOWS_DISPOSABLE_TEST') != '1',
                    reason='explicit disposable Scheduler gate required')
@pytest.mark.parametrize('attack', ['none', 'replacement', 'enabled', 'descriptor', 'listener', 'pending'])
def test_disposable_planner_and_resume_reobserve_same_security_gate(monkeypatch, attack):
    import copy
    import socket
    from console_runtime import installation as install
    suffix = uuid.uuid4().hex
    root = Path.home() / ('.emh-r6-planner-test-' + suffix)
    windows.protect_new_directory(root)
    name = 'EMH-R6-Test-' + suffix
    manager = install.Installation(root)
    scheduler = manager.scheduler
    # Real Task/SDDL/lock/process/listener; artifact closure is tested separately
    # by artifact-only acceptance. No executable is launched in this crash probe.
    monkeypatch.setattr(manager, '_verify', lambda _: None)
    monkeypatch.setattr(manager, '_verify_stores', lambda _: None)
    monkeypatch.setattr(install.artifacts, 'verify_archive', lambda *a, **kw: {
        'files': [{'path': 'console/console_runtime/installation.py'}],
        'installation_contract': {'protocol': install.VERSION,
            'storage_layouts': ['legacy', 'split_setup'], 'locator': 'EMH_DISCOVERY_LOCATOR_V1'}})
    monkeypatch.setattr(install.artifacts, 'materialize', lambda _, **kw:
        Path(kw['destination_parent']) / kw['archive_sha256'])
    competitor = socket.socket()
    competitor.bind(('127.0.0.1', 0))
    port = competitor.getsockname()[1]
    assert port != 8790
    manager.select(archive='synthetic', archive_sha256='a' * 64, manifest_sha256='b' * 64,
        release_order=1, layout='legacy', data_root=root / 'data',
        run_root=root / 'data' / 'console' / 'run', config_root=root / 'data' / 'console' / 'run',
        task_name=name, port=port, locator_path=root / 'locator.json')
    record = manager.read()
    pending = record['pending']
    pending['stage'] = 'selected'
    target = pending['target']
    record['current'] = copy.deepcopy(target)
    pending['retirement'] = {'authorization_ref':'DISPOSABLE_ONLY', 'legacy':{
        'task_name':name, 'task_identity':'d' * 64, 'instance_guid':'synthetic-retired',
        'port':port, 'data_root':str(root / 'data'), 'executable_sha256':'e' * 64,
        'process':{'pid':99999999, 'creation_time':1, 'owner_sid':windows.current_sid(),
                   'executable':str(root / 'old.exe')}}}
    manager.save(record)
    xml = manager._xml(target)
    scheduler.folder.RegisterTask(name, xml, 2, windows.current_sid(), None, 3, None)
    try:
        row = scheduler.observe(name)
        assert row['definition_identity'] == target['task_identity'] != row['identity']
        contents = {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in root.rglob('*') if p.is_file()}
        def forbidden(*args, **kwargs): raise AssertionError('PLANNER_MUTATOR_CALLED')
        with monkeypatch.context() as guard:
            for method in ('register', 'reconcile_security', 'enable', 'start', 'delete', 'stop_instance'):
                guard.setattr(scheduler, method, forbidden)
            guard.setattr(install.WriterLock, 'acquire', forbidden)
            guard.setattr(install, 'atomic_record', forbidden)
            plan = manager.plan(expected_operation_id=pending['id'])
        assert plan['recovery_class'] == 'SECURITY_RECONCILIATION_REQUIRED', plan
        assert plan['required_mutations'][0] == 'APPLY_PLANNED_SECURITY_DESCRIPTOR'
        assert scheduler.observe(name) == row
        assert contents == {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                            for p in root.rglob('*') if p.is_file()}
        if attack == 'replacement':
            scheduler.folder.RegisterTask(name, xml.replace('--selection-id', '--foreign-selection'),
                4, windows.current_sid(), None, 3, None)
        elif attack == 'enabled': scheduler.task(name).Enabled = True
        elif attack == 'descriptor':
            scheduler.task(name).SetSecurityDescriptor(scheduler.security_descriptor().replace('(A;;FA;;;SY)', ''), 0x10)
        elif attack == 'listener': competitor.listen()
        elif attack == 'pending':
            record['pending']['id'] = uuid.uuid4().hex
            manager.save(record)
        original = scheduler.reconcile_security
        writes = []
        class CrashAfterDescriptor(BaseException): pass
        def applied(*args, **kwargs):
            writes.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
            original(*args, **kwargs)
            raise CrashAfterDescriptor()
        monkeypatch.setattr(scheduler, 'reconcile_security', applied)
        if attack == 'none':
            with pytest.raises(CrashAfterDescriptor): manager.resume(expected_operation_id=plan['operation_id'])
            assert writes == [plan['required_mutations'][0]]
            assert scheduler.observe(name)['identity'] == target['task_identity']
            assert not scheduler.observe(name)['enabled']
            recovered_plan = manager.plan(expected_operation_id=plan['operation_id'])
            assert recovered_plan['status'] == 'RECOVERY_PLAN'
            assert 'APPLY_PLANNED_SECURITY_DESCRIPTOR' not in recovered_plan['steps']
        else:
            with pytest.raises((install.InstallationError, windows.WindowsInstallationError)):
                manager.resume(expected_operation_id=plan['operation_id'])
            assert writes == []
        print('DISPOSABLE_PLANNER_PARITY', attack, plan['recovery_class'], writes)
    finally:
        competitor.close()
        row = windows.Scheduler().observe(name)
        assert row and not row['instances']
        # Cleanup only the random test-owned Task; no production names/roots.
        cleanup = windows.Scheduler()
        cleanup.enable(name, row['identity'], False)
        cleanup.delete(name, row['identity'])
        assert cleanup.observe(name) is None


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


@pytest.fixture
def security_backend(tmp_path, monkeypatch):
    """Real Windows descriptor/definition semantics; no registered OS Task."""
    from types import SimpleNamespace
    scheduler = windows.Scheduler()
    xml = _task_xml(user=windows.current_sid(),
        pythonw=Path(sys._base_executable).resolve().with_name('pythonw.exe'),
        arguments=['-I', '-B', '-c', 'pass'], working_directory=tmp_path).replace(
            '<Enabled>true</Enabled>\n    <RestartOnFailure>',
            '<Enabled>false</Enabled>\n    <RestartOnFailure>')
    definition = scheduler.service.NewTask(0)
    definition.XmlText = xml
    sd = ('O:BAD:(A;ID;0x1f019f;;;BA)(A;ID;0x1f019f;;;SY)'
          '(A;ID;FA;;;BA)(A;;FR;;;%s)' % windows.current_sid())
    task = SimpleNamespace(Definition=definition, Enabled=False, State=1, sd=sd, writes=0)
    task.GetSecurityDescriptor = lambda _: task.sd
    def write(descriptor, flags):
        assert flags == 0x10
        task.writes += 1
        task.sd = descriptor
    task.SetSecurityDescriptor = write
    monkeypatch.setattr(scheduler, 'task', lambda _: task)
    monkeypatch.setattr(scheduler, 'instances', lambda _: [])
    monkeypatch.setattr(scheduler, 'assert_folder_boundary', lambda: None)
    return scheduler, task, xml, scheduler.plan(xml)['identity']


def test_reconcile_recognized_inherited_security_and_idempotent_readback(security_backend):
    scheduler, task, xml, identity = security_backend
    before = scheduler.observe('fixture')
    assert before['identity'] != identity and before['definition_identity'] == identity
    after = scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert after['identity'] == identity and not after['enabled'] and task.writes == 1
    scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert task.writes == 1


@pytest.mark.parametrize('attack', ['wrong_owner', 'weak_dacl', 'untrusted_update',
    'wrong_action', 'wrong_principal', 'wrong_working_directory', 'wrong_restart',
    'wrong_trigger', 'unknown_task', 'unapproved_recovery', 'wrong_plan', 'enabled'])
def test_security_reconcile_negative_has_zero_writes(security_backend, monkeypatch, attack):
    scheduler, task, xml, identity = security_backend
    if attack == 'wrong_owner': task.sd = task.sd.replace('O:BA', 'O:SY')
    elif attack == 'weak_dacl': task.sd = task.sd.replace('(A;ID;0x1f019f;;;SY)', '')
    elif attack == 'untrusted_update': task.sd += '(A;;FW;;;AU)'
    elif attack == 'wrong_action': task.Definition.Actions.Item(1).Arguments = '-I -B -c foreign'
    elif attack == 'wrong_principal': task.Definition.Principal.UserId = 'S-1-5-18'
    elif attack == 'wrong_working_directory': task.Definition.Actions.Item(1).WorkingDirectory = 'C:\\'
    elif attack == 'wrong_restart': task.Definition.Settings.RestartCount = 1
    elif attack == 'wrong_trigger': task.Definition.Triggers.Item(1).Enabled = False
    elif attack == 'unknown_task': monkeypatch.setattr(scheduler, 'task', lambda _: None)
    elif attack == 'wrong_plan': identity = 'f' * 64
    elif attack == 'enabled': task.Enabled = True
    with pytest.raises(windows.WindowsInstallationError):
        scheduler.reconcile_security('fixture', xml, identity,
            allow_inherited_registration=attack != 'unapproved_recovery')
    assert task.writes == 0


def test_task_replaced_after_observation_before_write_is_rejected(security_backend, monkeypatch):
    scheduler, task, xml, identity = security_backend
    observe = scheduler.observe
    def replaced(name):
        row = observe(name)
        task.Definition.Actions.Item(1).Arguments = '-I -B -c foreign'
        return row
    monkeypatch.setattr(scheduler, 'observe', replaced)
    with pytest.raises(windows.WindowsInstallationError, match='OWNERSHIP_CONFLICT'):
        scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert task.writes == 0


@pytest.mark.parametrize('failure', ['replacement', 'readback', 'partial', 'access_denied', 'crash'])
def test_security_write_interruption_never_claims_no_side_effect(security_backend, failure):
    scheduler, task, xml, identity = security_backend
    write = task.SetSecurityDescriptor
    class Crash(BaseException): pass
    class Denied(Exception): hresult = -2147024891
    def failed_read(_): raise Denied()
    def injected(sd, flags):
        if failure == 'access_denied': raise Denied()
        write(sd, flags)
        if failure == 'crash': raise Crash()
        if failure == 'replacement': task.Definition.Actions.Item(1).Arguments = '-c foreign'
        if failure == 'partial': task.sd = task.sd.replace('(A;;FA;;;SY)', '')
        if failure in ('readback', 'partial'): task.GetSecurityDescriptor = failed_read
    task.SetSecurityDescriptor = injected
    if failure == 'crash':
        with pytest.raises(Crash):
            scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
        assert scheduler.reconcile_security('fixture', xml, identity,
            allow_inherited_registration=True)['identity'] == identity
        assert task.writes == 1
        return
    with pytest.raises(windows.WindowsInstallationError) as caught:
        scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert caught.value.security_side_effect == 'POSSIBLE_OR_OBSERVED'
    assert caught.value.code == {'replacement':'POST_WRITE_IDENTITY_CONFLICT',
        'readback':'POST_WRITE_IDENTITY_UNKNOWN', 'partial':'POST_WRITE_IDENTITY_UNKNOWN',
        'access_denied':'TASK_SECURITY_PERMISSION_REQUIRED'}[failure]
    assert task.writes == (0 if failure == 'access_denied' else 1)
    if failure == 'partial':
        task.GetSecurityDescriptor = lambda _: task.sd
        with pytest.raises(windows.WindowsInstallationError, match='PATTERN_UNKNOWN'):
            scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
        assert task.writes == 1


def test_descriptor_read_denied_is_unknown_not_pass(security_backend):
    scheduler, task, xml, identity = security_backend
    def denied(_): raise PermissionError()
    task.GetSecurityDescriptor = denied
    with pytest.raises(windows.WindowsInstallationError, match='TASK_DESCRIPTOR_UNKNOWN'):
        scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert task.writes == 0


@pytest.mark.parametrize('code', [5, 1307, 1314, -2147024891, -2147023589, -2147023582])
def test_insufficient_security_privilege_is_explicit_without_elevation(security_backend, code):
    scheduler, task, xml, identity = security_backend
    class Denied(Exception):
        hresult = code
    def denied(*_): raise Denied()
    task.SetSecurityDescriptor = denied
    with pytest.raises(windows.WindowsInstallationError, match='TASK_SECURITY_PERMISSION_REQUIRED'):
        scheduler.reconcile_security('fixture', xml, identity, allow_inherited_registration=True)
    assert task.writes == 0


@pytest.mark.parametrize('grant,blocked', [
    ('(A;CI;FW;;;AU)', False),  # Create own child is not replace existing child.
    ('(A;;0x40;;;AU)', True), ('(A;;WD;;;AU)', True),
    ('(A;;WO;;;AU)', True), ('(A;OIIO;FW;;;AU)', True),
    ('(A;;SD;;;AU)', True), ('(A;OICIIO;FA;;;CO)', False)])
def test_folder_boundary_distinguishes_create_from_untrusted_replacement(monkeypatch, grant, blocked):
    from types import SimpleNamespace
    scheduler = windows.Scheduler()
    scheduler.folder = SimpleNamespace(GetSecurityDescriptor=lambda _: 'O:SYD:P(A;;FA;;;SY)' + grant)
    monkeypatch.setattr(windows, 'assert_regular', lambda _: None)
    monkeypatch.setattr(windows, 'assert_acl', lambda *_, **kw: None)
    if blocked:
        with pytest.raises(windows.WindowsInstallationError, match='BOUNDARY_CONFLICT'):
            scheduler.assert_folder_boundary()
    else:
        scheduler.assert_folder_boundary()


@pytest.mark.skipif(os.environ.get('EMH_WINDOWS_DISPOSABLE_TEST') != '1',
                    reason='explicit disposable Scheduler gate required')
def test_disposable_inherited_task_reconciliation_preserves_full_target(tmp_path):
    scheduler = windows.Scheduler()
    name = 'EMH-R6-Test-' + uuid.uuid4().hex
    xml = _task_xml(user=windows.current_sid(),
        pythonw=Path(sys._base_executable).resolve().with_name('pythonw.exe'),
        arguments=['-I', '-B', '-c', 'pass'], working_directory=tmp_path).replace(
            '<Enabled>true</Enabled>\n    <RestartOnFailure>',
            '<Enabled>false</Enabled>\n    <RestartOnFailure>')
    try:
        scheduler.folder.RegisterTask(name, xml, 2, windows.current_sid(), None, 3, None)
        before = scheduler.observe(name)
        scheduler.register(name, xml, expected_identity=before['identity'])
        identity = scheduler.plan(xml)['identity']
        after = scheduler.reconcile_security(name, xml, identity, allow_inherited_registration=True)
        assert after['identity'] == identity and not after['enabled']
        assert before['definition_identity'] == after['definition_identity']
        assert windows.Scheduler().observe(name)['identity'] == identity
        print('DISPOSABLE_SECURITY_RECONCILED', json.dumps(after))
    finally:
        row = scheduler.observe(name)
        if row:
            assert not row['enabled'] and not row['instances']
            scheduler.delete(name, row['identity'])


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

@pytest.mark.parametrize('body_error', [KeyError('SystemRoot'), RuntimeError('PRODUCT_BODY_FAILURE')])
def test_dependency_guard_preserves_caller_exception(tmp_path, monkeypatch, body_error):
    import win32file
    closed=[]
    class Handle:
        def Close(self):closed.append(True)
    monkeypatch.setattr(windows,'path_guard',lambda p:nullcontext())
    monkeypatch.setattr(windows,'assert_regular',lambda p:None)
    monkeypatch.setattr(windows,'assert_acl',lambda *a,**k:None)
    monkeypatch.setattr(win32file,'CreateFile',lambda *a:Handle())
    with pytest.raises(type(body_error)) as caught:
        with windows.dependency_file_guard(tmp_path/'dependency.exe'):
            raise body_error
    assert caught.value is body_error
    assert closed==[True]


def test_dependency_guard_own_setup_error_remains_guard_failure(tmp_path, monkeypatch):
    import win32file
    error=OSError('isolated open failure')
    monkeypatch.setattr(windows,'path_guard',lambda p:nullcontext())
    def fail(*args):raise error
    monkeypatch.setattr(win32file,'CreateFile',fail)
    with pytest.raises(windows.WindowsInstallationError,match='DEPENDENCY_FILE_GUARD_UNAVAILABLE') as caught:
        with windows.dependency_file_guard(tmp_path/'dependency.exe'):
            pytest.fail('guard admitted after failed setup')
    assert caught.value.__cause__ is error
