"""Cross-boundary construction and interruption probes, using synthetic stores."""
import copy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from contextlib import nullcontext

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import gateway_lifecycle as lifecycle
from console_runtime import installation as install
from console_runtime import mcp_server, setup
from console_runtime.distribution import DistributionRoots
from console_runtime.paths import ResolvedEmhRoots


@pytest.fixture
def guard_control(tmp_path, monkeypatch):
    from test_candidate_store_write_fence import make_control
    manager, path, original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    return manager, path, original, record


def test_guard_migration_closed_schema_and_no_v1_downgrade(guard_control):
    manager, path, original, record = guard_control
    assert record["version"] == install.VERSION_V2
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    assert record["guard"]["controller"] == original["current"]
    assert manager.establish_guard() == record
    assert not path.exists()
    for mode in ("QUIESCENT", "ROLLBACK_EXCLUSIVE", "FLATTENED", "ACTIVATING_LEGACY"):
        invalid = copy.deepcopy(record)
        invalid["guard"]["mode"] = mode
        with pytest.raises(install.InstallationError, match="CONTROL_GUARD_INVALID"):
            install.validate_guard(invalid)
    invalid = copy.deepcopy(record)
    invalid["guard"]["extra"] = True
    with pytest.raises(install.InstallationError):
        install.validate_guard(invalid)
    # The frozen V1 reader's exact version gate cannot accept V2.
    import subprocess
    source = subprocess.run(["git", "show", "b9c7e7af4f897c4753c4594625639e8a400c33a7:console/console_runtime/installation.py"],
        cwd=ROOT, check=True, capture_output=True, text=True).stdout
    namespace = {"__name__": "console_runtime._legacy_guard_test", "__package__": "console_runtime"}
    exec(compile(source, "exact-legacy-installation.py", "exec"), namespace)
    with pytest.raises(namespace["InstallationError"], match="UNSUPPORTED_CONTROL_RECORD_VERSION"):
        namespace["Installation"](manager.root, scheduler=object()).read()


def test_child_environment_final_override_and_separate_argv(guard_control):
    manager, _, _, record = guard_control
    selection = record["current"]
    environment = install.child_environment(selection, manager.root, {"EMH_CONTROL_ROOT": "WRONG", "KEEP": "yes"})
    assert environment["EMH_CONTROL_ROOT"] == str(manager.root)
    assert environment["KEEP"] == "yes"
    controller = install.controller_launch_spec(record["guard"]["controller"], manager.root)
    child = install.child_launch_spec(selection, manager.root, "e" * 32)
    assert controller != child
    assert controller[1:4] == ["-I", "-B", "-m"]
    assert child[1:4] == ["-I", "-B", "-c"]
    with pytest.raises(install.InstallationError, match="STOP_IDENTITY_UNAVAILABLE"):
        install.child_launch_spec(selection, manager.root, None)


def test_v1_mutation_entrypoints_cannot_rewrite_v2_controller(guard_control, monkeypatch):
    manager, _, _, record = guard_control
    monkeypatch.setattr(manager, "_transfer_eligibility", lambda **kw: pytest.fail("V1 transfer entered"))
    with pytest.raises(install.InstallationError, match="V2_APPLICATION_SELECTION_REQUIRED"):
        manager.select()
    with pytest.raises(install.InstallationError, match="V2_CONTROL_RECOVERY_REQUIRED"):
        manager.abort()
    assert manager.read() == record


def test_runtime_owner_requires_retained_object_and_full_identity(guard_control, monkeypatch):
    manager, _, _, record = guard_control
    identity = {"pid": os.getpid(), "creation_time": 17, "executable": str(ROOT / "pythonw.exe"), "owner_sid": "synthetic-owner"}
    lock = install.WriterLock(str(manager.root / "runtime-owner"))
    lock.acquire()
    manager._runtime_owner = lock
    manager._controller_identity = identity
    class Handle:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def identity(self): return identity
        def exited(self): return False
    monkeypatch.setattr(install.windows, "ProcessHandle", lambda _pid: Handle())
    try:
        manager._retained_owner(lock, identity)
        with pytest.raises(install.InstallationError, match="EXACT_RETAINED"):
            manager._retained_owner(install.WriterLock(lock.data_dir), identity)
        with pytest.raises(install.InstallationError, match="RUNTIME_OWNER_STILL_ACTIVE"):
            manager._assert_no_runtime_owner()
        assert record["guard"]["production"]["lock_root"] != lock.data_dir
    finally:
        lock.release()
    with pytest.raises(install.InstallationError):
        manager._retained_owner(lock, identity)


@pytest.mark.parametrize("attack", ["none", "wrong-parent", "controller-dead", "pid-reuse", "argv", "listener", "artifact"])
def test_controller_child_ownership_predicate(guard_control, monkeypatch, attack):
    manager, _, _, record = guard_control
    controller = record["guard"]["controller"]
    application = record["current"]
    owner = {"pid": 101, "creation_time": 1001, "executable": str(install._roots(controller).install_root / "pythonw.exe"), "owner_sid": "synthetic-owner"}
    child = {**owner, "pid": 102, "creation_time": 1002}
    incarnation = "e" * 32
    runtime = {"version": install.VERSION_V2, "controller": owner, "application": child,
        "incarnation": incarnation, "control_root": str(manager.root), "selection_id": application["selection_id"],
        "launch_control_revision": 1, "controller_artifact": controller["artifact"], "application_artifact": application["artifact"]}
    if attack == "artifact":
        runtime["application_artifact"] = {"archive_sha256": "0" * 64, "manifest_sha256": "0" * 64}
    install.atomic_record(manager.root / install.RUNTIME_RECORD_V2, runtime)
    install.atomic_record(manager.root / install.LAUNCH_INTENT, {
        "operation_id": "f" * 32, "selection_id": application["selection_id"],
        "application_artifact": application["artifact"], "launch_incarnation": incarnation,
        "expected_child_spec": install.child_launch_spec(application, manager.root, incarnation),
        "controller_identity": owner, "control_revision": 1, "status": "LAUNCH_COMPLETE"})
    install.atomic_record(manager.root / install.RUNTIME_RECORD, {"version": install.VERSION,
        "selection_id": application["selection_id"], "incarnation": incarnation, "process": child})
    spec = install.controller_launch_spec(controller, manager.root)
    task = {"identity": controller["task_identity"], "instances": [{"engine_pid": 101}], "state": 4,
        "actions": [{"path": spec[0], "arguments": spec[1:]}]}
    manager.scheduler = SimpleNamespace(observe=lambda _: task)
    monkeypatch.setattr(install.windows, "listener_pids", lambda _: [999] if attack == "listener" else [102])
    class Handle:
        def __init__(self, pid):
            if pid == 101 and attack == "controller-dead": raise install.windows.ProcessNotRunning()
            self.pid, self.sid = pid, "synthetic-owner"
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def exited(self): return False
        def identity(self):
            result = copy.deepcopy(owner if self.pid == 101 else child)
            if attack == "pid-reuse" and self.pid == 102: result["creation_time"] += 1
            return result
    monkeypatch.setattr(install.windows, "ProcessHandle", Handle)
    monkeypatch.setattr(install.windows, "process_details", lambda pid: {"parent_pid": 999 if attack == "wrong-parent" else 101,
        "argv": spec if pid == 101 else [] if attack == "argv" else install.child_launch_spec(application, manager.root, incarnation)})
    observed = manager.observe_v2(record)
    assert observed["status"] == ("RUNNING" if attack == "none" else "OWNERSHIP_CONFLICT")
    # Revision is correlation, not an identity/stop predicate.
    record["guard"]["revision"] += 1
    assert manager.observe_v2(record)["status"] == observed["status"]


def test_scheduler_suppression_identity_change_is_not_adopted(guard_control):
    manager, _, _, _ = guard_control
    calls = []
    state = {"identity": "a" * 64, "enabled": True}
    def enable(name, identity, value):
        calls.append((name, identity, value))
        state.update(identity="b" * 64, enabled=False)
    manager.scheduler = SimpleNamespace(observe=lambda name: dict(state), enable=enable)
    with pytest.raises(install.InstallationError, match="TASK_OWNERSHIP_CONFLICT"):
        manager.suppress_task("ISOLATED")
    assert calls == [("ISOLATED", "a" * 64, False)]


@pytest.mark.parametrize("attack", ["none", "stop-consumed-still-alive", "abort-cleanup-unknown", "real-timeout", "job-failure",
    "CRASH_BEFORE_SPAWN", "CRASH_AFTER_SPAWN_BEFORE_RUNTIME_RECORD",
    "CRASH_AFTER_RUNTIME_RECORD_BEFORE_RESUME", "CRASH_AFTER_RESUME_BEFORE_READY"])
def test_managed_controller_exact_stop_and_no_force_switch(guard_control, monkeypatch, attack):
    if attack == "real-timeout" and os.name != "nt":
        pytest.skip("Windows physical timeout cleanup")
    real_child_type = install.windows.SuspendedApplicationChild
    real_job_type = install.windows.ChildJob
    real_handle_type = install.windows.ProcessHandle
    real_python = sys.executable
    physical_child = None
    manager, path, _, record = guard_control
    record["guard"]["mode"] = "V2_WRITABLE"
    record["pending"] = {"id": "a" * 32, "kind": "start", "before": record["current"],
        "target": record["current"], "stage": "intent", "retirement": {}}
    manager.save(record)
    selected = record["current"]
    owner = {"pid": os.getpid(), "creation_time": 1001,
        "executable": str(install._roots(selected).install_root / "pythonw.exe"), "owner_sid": "synthetic-owner"}
    child_identity = {**owner, "pid": os.getpid() + 100000, "creation_time": 1002}
    monkeypatch.setattr(install.sys, "executable", owner["executable"])
    monkeypatch.setattr(manager, "_verify", lambda selection: None)
    monkeypatch.setattr(manager, "_verify_stores", lambda selection: None)
    monkeypatch.setattr(install, "application_write_mode", lambda selection: "V2_WRITABLE")
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    spec = install.controller_launch_spec(selected, manager.root)
    task = {"identity": selected["task_identity"], "state": 4, "enabled": True, "instances": [{"engine_pid": os.getpid()}],
        "actions": [{"path": spec[0], "arguments": spec[1:]}]}
    manager.scheduler = SimpleNamespace(observe=lambda _: task)
    owner_handle = SimpleNamespace(identity=lambda: owner, exited=lambda: False)
    monkeypatch.setattr(install.windows, "ProcessHandle", lambda pid: nullcontext(owner_handle))
    manager._controller_identity = owner
    manager._runtime_owner = install.WriterLock(str(manager.root / "runtime-owner"))
    manager._runtime_owner.acquire()
    events = []
    child_exited = False
    request_path = path.parent / "gateway-stop.request"
    class Observer:
        def identity(self): return child_identity
        def exited(self, timeout=0):
            nonlocal child_exited
            if timeout == 100:
                pending = manager.read()
                pending["pending"] = {"id": "f" * 32, "kind": "transfer" if attack == "real-timeout" else "stop", "before": selected,
                    "target": {**selected, "selection_id": "e" * 32} if attack == "real-timeout" else selected,
                    "stage": "intent", "retirement": {}}
                manager.save(pending)
                return False
            if timeout == 30000:
                request = install.read_record(request_path)
                assert request["process"] == child_identity
                assert set(request) == {"version", "selection_id", "incarnation", "process", "operation_id", "request"}
                runtime = {**install.read_record(manager.root / install.RUNTIME_RECORD), "control_root": str(manager.root)}
                assert install.matching_stop_request(request_path, runtime)
                request_path.unlink()  # Consumption is not an exit oracle.
                child_exited = (physical_child.observer.exited(50) if physical_child else
                    attack not in ("stop-consumed-still-alive", "abort-cleanup-unknown"))
                return child_exited
            if timeout == 5000:
                events.append("observe-after-job-close")
                assert "close-job" in events
                if physical_child:
                    child_exited = physical_child.observer.exited(5000)
            return child_exited
    class Child:
        def __init__(self, argv, env, cwd, *, job):
            nonlocal physical_child, child_identity
            if attack == "job-failure":
                raise install.windows.WindowsInstallationError("AT_BIRTH_JOB_CREATE_FAILED")
            events.append("spawn")
            intent = install.read_record(manager.root / install.LAUNCH_INTENT)
            assert intent["status"] == "LAUNCH_PENDING"
            assert intent["expected_child_spec"] == argv
            assert intent["operation_id"] == record["pending"]["id"]
            assert env["EMH_CONTROL_ROOT"] == str(manager.root)
            if attack == "real-timeout":
                with monkeypatch.context() as patch:
                    patch.setattr(install.windows, "ProcessHandle", real_handle_type)
                    physical_child = real_child_type([real_python, "-c", "import time; time.sleep(60)"],
                        dict(os.environ), cwd, job=job.real)
                child_identity = physical_child.observer.identity()
            self.observer, self.process = Observer(), 77
        def resume(self, identity):
            assert identity and identity["process"] == child_identity
            events.append("resume")
            if physical_child:
                physical_child.resume(identity)
        def close(self):
            events.append("close-child")
            if physical_child:
                physical_child.close()
    class Job:
        def __init__(self):
            if attack == "real-timeout":
                self.real = real_job_type()
        def close(self):
            nonlocal child_exited
            events.append("close-job")
            if attack == "real-timeout":
                try:
                    assert manager.read()["guard"]["mode"] == "RECOVERY_REQUIRED"
                    assert not physical_child.observer.exited()
                finally:
                    self.real.close()
            if attack in ("stop-consumed-still-alive", "abort-cleanup-unknown"):
                assert manager.read()["guard"]["mode"] == "RECOVERY_REQUIRED"
                child_exited = attack == "stop-consumed-still-alive"
    monkeypatch.setattr(install.windows, "SuspendedApplicationChild", Child)
    monkeypatch.setattr(install.windows, "ChildJob", Job)
    monkeypatch.setattr(manager, "observe_v2", lambda record, **kw: {"status": "INSTALLED_STOPPED" if child_exited else "RUNNING"})
    class Crash(BaseException):
        pass
    def checkpoint(stage):
        if stage == attack:
            raise Crash(stage)
    monkeypatch.setattr(install, "launch_checkpoint", checkpoint)
    monkeypatch.setattr(install, "_wait", lambda predicate, timeout: predicate())
    def remove(path, predicate):
        if not predicate(install.read_record(path)): return False
        path.unlink()
        return True
    monkeypatch.setattr(install.windows, "remove_matching_json", remove)
    try:
        if attack.startswith("CRASH_"):
            with pytest.raises(Crash, match=attack):
                install.run_controller(manager, record)
            intent = install.read_record(manager.root / install.LAUNCH_INTENT)
            assert intent["status"] == "LAUNCH_PENDING"
            assert events.count("spawn") == (0 if attack == "CRASH_BEFORE_SPAWN" else 1)
            assert ("resume" in events) == (attack == "CRASH_AFTER_RESUME_BEFORE_READY")
            published = attack in ("CRASH_AFTER_RUNTIME_RECORD_BEFORE_RESUME", "CRASH_AFTER_RESUME_BEFORE_READY")
            assert (manager.root / install.RUNTIME_RECORD_V2).exists() == published
            # Public observation never mistakes incomplete launch for stopped/ready,
            # even after Scheduler and listener observations have gone quiet.
            task.update(state=3, instances=[], enabled=False)
            assert install.observe_controller_child(manager, manager.read())["reason"] == "UNKNOWN_RESIDUE"
            monkeypatch.setattr(manager, "_assert_no_runtime_owner", lambda: None)
            with pytest.raises(install.InstallationError, match="UNKNOWN_RESIDUE"):
                manager._resume_v2(timeout=0, expected_operation_id="a" * 32)
            task.update(state=4, instances=[{"engine_pid": os.getpid()}], enabled=True)
            with pytest.raises(install.InstallationError, match="UNKNOWN_RESIDUE"):
                install.run_controller(manager, manager.read())
            assert events.count("spawn") == (0 if attack == "CRASH_BEFORE_SPAWN" else 1)
            return
        if attack == "none":
            assert install.run_controller(manager, record) == 0
            assert not (manager.root / install.RUNTIME_RECORD_V2).exists()
            assert not (manager.root / install.LAUNCH_INTENT).exists()
        else:
            with pytest.raises((install.InstallationError, install.windows.WindowsInstallationError)) as failure:
                install.run_controller(manager, record)
            assert manager.read()["guard"]["mode"] == "RECOVERY_REQUIRED"
            assert (manager.root / install.RUNTIME_RECORD_V2).exists() == (attack != "job-failure")
            if attack in ("stop-consumed-still-alive", "abort-cleanup-unknown", "real-timeout"):
                outcome = "TERMINATED_BY_ABORT_CLEANUP" if child_exited else "STILL_ALIVE_OR_UNKNOWN"
                assert str(failure.value) == "GRACEFUL_STOP_TIMEOUT_" + outcome
                assert "observe-after-job-close" in events
                if attack == "real-timeout":
                    assert child_exited
                    assert manager.read()["current"] == selected
        assert events.count("spawn") == (0 if attack == "job-failure" else 1)
        assert ("resume" in events) == (attack in ("none", "stop-consumed-still-alive", "abort-cleanup-unknown", "real-timeout"))
    finally:
        manager._runtime_owner.release()


def test_control_only_recovery_denies_live_runtime_owner(guard_control):
    manager, _, _, record = guard_control
    record["pending"] = {"id": "f" * 32, "kind": "stop", "before": record["current"],
        "target": record["current"], "stage": "intent", "retirement": {}}
    manager.save(record)
    lock = install.WriterLock(str(manager.root / "runtime-owner"))
    lock.acquire()
    try:
        with pytest.raises(install.InstallationError, match="RUNTIME_OWNER_STILL_ACTIVE"):
            manager.recover_control(expected_operation_id="f" * 32)
    finally:
        lock.release()


def test_legacy_active_rejects_v2_row_under_store_lock(guard_control, monkeypatch):
    from test_candidate_store_write_fence import create, writable
    from console_runtime.candidate_store import CandidateStore
    manager, path, _, record = guard_control
    writable(manager)
    create(CandidateStore(path))
    manager.block_writes()
    monkeypatch.setattr(manager, "_retained_owner", lambda *args: None)
    monkeypatch.setattr(manager, "observe_v2", lambda _: {"status": "INSTALLED_STOPPED"})
    before = path.read_bytes()
    with pytest.raises(install.InstallationError, match="LEGACY_ACTIVE_REQUIRES_PURE_LEGACY"):
        manager.publish_write_mode("LEGACY_ACTIVE", runtime_owner=object(), controller_identity={})
    assert path.read_bytes() == before
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


@pytest.mark.parametrize("layout", ["legacy", "split_setup"])
def test_selected_layout_reaches_actual_mcp_application_and_same_stores(tmp_path, monkeypatch, layout):
    state = tmp_path / "state"
    product = tmp_path / "artifact"
    product.mkdir()
    if layout == "legacy":
        data, run, config = state, state / "console" / "run", state / "console" / "run"
    else:
        data, run, config = state / "data", state / "run", state / "config"
    roots = DistributionRoots(product, product, data, run, config)
    # Preserve roots around actual lifecycle -> main -> build_mcp_application.
    for key in {*roots.release_environment(), "EMH_CANONICAL_ROOT", "EMH_RUN_DIR", "EMH_READMODEL_DIR"}:
        monkeypatch.setenv(key, os.environ.get(key, ""))
    observed = {}
    original = mcp_server.build_mcp_application

    def build(**kwargs):
        app, gateway, mcp = original(**kwargs)
        observed["gateway"] = gateway
        observed["kwargs"] = kwargs
        return app, gateway, mcp

    monkeypatch.setattr(mcp_server, "build_mcp_application", build)
    monkeypatch.setattr(mcp_server, "_run_uvicorn", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_server, "publish_discovery_locator", lambda **kw: None)
    lifecycle.run(roots=roots, storage_layout=layout, port=18329)
    gateway = observed["gateway"]
    assert Path(gateway.data_dir) == data / "canonical-main"
    assert Path(gateway.readmodel_dir) == data / "readmodel" / "generated-v0.1"
    assert gateway.config_root == config
    assert gateway.actors.root == config
    assert gateway.actor_project_bindings.root == config
    if layout == "split_setup":
        assert observed["kwargs"]["root_routes"] is not None
        assert gateway.candidate_store_path == data / "candidates" / "candidates.jsonl"
        assert gateway.goal_ledger.path == data / "goal-ledger" / "goal-ledger.jsonl"
        assert gateway.audit.root == data / "audit"
        assert gateway.relations.store_root == data / "relation-work"
        assert not (run / "actor-registry.json").exists()
        assert not (run / "candidates.jsonl").exists()
    else:
        assert observed["kwargs"]["root_routes"] is None
        assert gateway.candidate_store_path == run / "candidates.jsonl"
        assert gateway.goal_ledger.path == run / "goal-ledger.jsonl"
        assert gateway.audit.root == run / "gateway-audit"
        assert not (data / "candidates").exists()


def test_corrupt_and_unsupported_control_are_not_fresh_install(tmp_path):
    manager = install.Installation(tmp_path, scheduler=object())
    path = tmp_path / install.RECORD
    assert manager.read() is None
    path.write_bytes(b"{")
    with pytest.raises(install.InstallationError, match="CORRUPT"):
        manager.read()
    path.write_text('{"version":"EMH_INSTALLATION_SELECTION_V99"}')
    with pytest.raises(install.InstallationError, match="UNSUPPORTED"):
        manager.read()


def test_stop_request_matches_operation_and_process_incarnation(tmp_path):
    operation = "a" * 32
    runtime = {"selection_id": "b" * 32, "incarnation": "c" * 32,
               "process": {"pid": 41, "creation_time": "creation-A"},
               "control_root": str(tmp_path)}
    request = {"version": install.VERSION, "operation_id": operation,
               "request": "GRACEFUL_STOP", **{k: runtime[k] for k in
                                              ("selection_id", "incarnation", "process")}}
    install.atomic_record(tmp_path / install.RECORD, {"pending": {"id": operation, "kind": "stop"}})
    path = tmp_path / "stop"
    install.atomic_record(path, request)
    assert install.matching_stop_request(path, runtime)
    for changed in ({"incarnation": "d" * 32}, {"process": {"pid": 41, "creation_time": "creation-B"}},
                    {"selection_id": "e" * 32}):
        assert not install.matching_stop_request(path, {**runtime, **changed})
    install.atomic_record(tmp_path / install.RECORD, {"pending": {"id": "f" * 32, "kind": "stop"}})
    assert not install.matching_stop_request(path, runtime)


def test_setup_recognizes_lifecycle_owned_files(tmp_path):
    roots = ResolvedEmhRoots.resolve(state_root=tmp_path / "state",
        install_root=tmp_path / "artifact", resource_root=tmp_path / "artifact")
    roots.run_root.mkdir(parents=True)
    (roots.run_root / "gateway-lifecycle").mkdir()
    install.atomic_record(roots.run_root / "gateway-stop.request", {
        "version": install.VERSION, "operation_id": "a" * 32,
        "selection_id": "b" * 32, "incarnation": "c" * 32, "request": "GRACEFUL_STOP",
        "process": {"pid": 42, "creation_time": 123456789,
                    "executable": str(tmp_path / "pythonw.exe"), "owner_sid": "synthetic-sid"}})
    before = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")}
    result = setup.classify_setup_state(roots)
    assert result["state_class"] == "RECOGNIZED_PARTIAL_EMH"
    assert before == {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")}


@pytest.fixture
def coordinator(tmp_path, monkeypatch):
    class Scheduler:
        def __init__(self):
            self.row = None
            self.starts = 0
            self.registrations = 0
            self.security_writes = 0

        def observe(self, _name):
            return copy.deepcopy(self.row)

        def assert_folder_boundary(self):
            pass

        def inspect_security_recovery(self, name, xml, identity, *, allow_inherited_registration=False):
            if not allow_inherited_registration or self.row['enabled'] or self.row['instances']:
                raise install.windows.WindowsInstallationError('TASK_SECURITY_RECOVERY_NOT_AUTHORIZED')
            if self.row['identity'] != 'c' * 64:
                raise install.windows.WindowsInstallationError('TASK_SECURITY_RECOVERY_PATTERN_UNKNOWN')
            if self.row['definition_identity'] != identity or identity != self.plan(xml)['identity']:
                raise install.windows.WindowsInstallationError('TASK_SECURITY_PLAN_CONFLICT')
            return self.observe(name)

        def plan(self, xml):
            return {"identity": install.artifacts.digest_bytes(xml.encode())}

        def register(self, name, xml, expected_identity=None):
            assert (self.row or {}).get("identity") == expected_identity
            self.registrations += 1
            self.row = {"identity": self.plan(xml)["identity"], "enabled": False,
                        "state": 1, "instances": []}

        def enable(self, name, identity, enabled):
            assert self.row["identity"] == identity
            self.row["enabled"] = enabled

        def reconcile_security(self, name, xml, identity, *, allow_inherited_registration=False):
            assert allow_inherited_registration and not self.row['enabled']
            assert self.row['definition_identity'] == identity == self.plan(xml)['identity']
            self.security_writes += 1
            self.row['identity'] = identity
            return self.observe(name)

        def start(self, name, identity):
            assert self.row["identity"] == identity
            self.starts += 1
            self.row["state"] = 4
            self.row["instances"] = [{"guid": "synthetic-instance", "engine_pid": 42}]

        def delete(self, name, identity):
            if self.row is None:
                return
            assert self.row["identity"] == identity
            self.row = None

    class Manager(install.Installation):
        def observe(self, selection):
            if selection is None:
                return {"status": "NOT_INSTALLED"}
            row = self.scheduler.observe(selection["task_name"])
            if not row or row["identity"] != selection["task_identity"]:
                return {"status": "OWNERSHIP_CONFLICT"}
            return {"status": "RUNNING" if row["state"] == 4 else "INSTALLED_STOPPED"}

    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-sid")
    monkeypatch.setattr(install.windows, "path_guard", lambda *_: nullcontext())
    monkeypatch.setattr(install.windows, "protect_new_directory", lambda path: path.mkdir())
    monkeypatch.setattr(install.windows, "listener_pids", lambda _port: [])
    def no_process(_pid): raise install.windows.ProcessNotRunning()
    monkeypatch.setattr(install.windows, "ProcessHandle", no_process)
    monkeypatch.setattr(install.artifacts, "materialize", lambda _archive, **kw:
        Path(kw["destination_parent"]) / kw["archive_sha256"])
    monkeypatch.setattr(Manager, "_verify", lambda *a: None)
    monkeypatch.setattr(Manager, "_verify_stores", lambda *a: None)
    monkeypatch.setattr(install.artifacts, 'verify_archive', lambda *a, **kw: {
        'files': [{'path': 'console/console_runtime/installation.py'}],
        'installation_contract': {'protocol': install.VERSION,
            'storage_layouts': ['legacy', 'split_setup'], 'locator': 'EMH_DISCOVERY_LOCATOR_V1'}})
    monkeypatch.setattr(install, "_wait", lambda predicate, timeout: predicate())
    backend = Scheduler()
    manager = Manager(tmp_path / "control", scheduler=backend)
    kwargs = dict(archive="synthetic", archive_sha256="a" * 64, manifest_sha256="b" * 64,
                  release_order=1, layout="split_setup", data_root=tmp_path / "state" / "data",
                  run_root=tmp_path / "state" / "run", config_root=tmp_path / "state" / "config",
                  task_name="EMH-R6-Test-Fixture", locator_path=tmp_path / "locator.json")
    return manager, backend, kwargs


def test_task_mutated_selection_write_lost_resumes_without_second_registration(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    save = manager.save
    def interrupted(record):
        if record["current"]:
            raise OSError("synthetic power loss after task registration")
        save(record)
    monkeypatch.setattr(manager, "save", interrupted)
    with pytest.raises(OSError):
        manager.resume()
    assert backend.registrations == 1 and backend.starts == 0
    assert manager.read()["current"] is None
    monkeypatch.setattr(manager, "save", save)
    assert manager.resume()["status"] == "RUNNING"
    assert backend.registrations == 1 and backend.starts == 1
    assert manager.read()["pending"] is None


def test_target_start_failure_retains_selected_intent_not_false_rollback(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    original = backend.start
    monkeypatch.setattr(backend, "start", lambda *_: None)
    with pytest.raises(install.InstallationError, match="MAINTENANCE_FORWARD_REPAIR"):
        manager.resume()
    record = manager.read()
    assert record["current"]["artifact"]["archive_sha256"] == kwargs["archive_sha256"]
    assert record["pending"]["stage"] == "selected"
    monkeypatch.setattr(backend, "start", original)
    assert manager.resume()["status"] == "RUNNING"


def test_downgrade_unapproved_predecessor_and_data_move_rejected(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    manager.resume()
    for changes, reason in (({}, "DOWNGRADE"),
            ({"release_order": 2}, "UNAPPROVED"),
            ({"release_order": 2, "replaces": "a" * 64, "data_root": kwargs["data_root"] / "other"}, "DATA_MOVE")):
        with pytest.raises(install.InstallationError, match=reason):
            manager.select(**{**kwargs, **changes})
    assert backend.registrations == 1


def test_pending_conflicting_task_does_not_self_heal(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    backend.row = {"identity": "c" * 64, "enabled": True, "state": 4, "instances": []}
    with pytest.raises(install.InstallationError, match='OWNERSHIP_CONFLICT'):
        manager.resume()
    assert backend.registrations == 0 and backend.starts == 0


def test_abort_is_not_rollback_and_concurrent_request_preserves_intent(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    before = manager.read()
    with pytest.raises(install.InstallationError, match="PENDING"):
        manager.select(**kwargs)
    assert manager.read() == before
    result = manager.abort()
    assert result["status"] == "ABORTED_BEFORE_RETIREMENT"
    assert result["software_rollback"] is False
    assert manager.read()["pending"] is None


@pytest.mark.parametrize("attack", ["none", "pid_reuse", "foreign_listener", "wrong_task", "wrong_action", "wrong_engine", "stale_record"])
def test_runtime_identity_requires_same_task_process_listener(coordinator, monkeypatch, attack):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    selection = manager.read()["pending"]["target"]
    executable = install.windows.path_key(Path(selection["roots"]["install_root"]) / "pythonw.exe")
    process = {"pid": 42, "creation_time": 133700000000000001,
               "executable": executable, "owner_sid": "synthetic-sid"}
    runtime = {"version": install.VERSION, "selection_id": selection["selection_id"], "incarnation": "d" * 32, "process": process}
    if attack == "stale_record":
        runtime["selection_id"] = "e" * 32
    install.atomic_record(manager.root / install.RUNTIME_RECORD, runtime)
    backend.row = {"identity": selection["task_identity"], "enabled": True, "state": 4,
        "instances": [{"guid": "g", "engine_pid": 42}],
        "actions": [{"path": executable, "arguments": ["-I", "-B", "-m", "console_runtime.installation"]}]}
    if attack == "wrong_task":
        backend.row["identity"] = "f" * 64
    if attack == "wrong_engine":
        backend.row["instances"][0]["engine_pid"] = 43
    if attack == "wrong_action":
        backend.row["actions"][0]["arguments"] = ["different-module"]
    class Process:
        pid, sid = 42, "synthetic-sid"
        def __init__(self, *_):
            self.executable = executable
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def exited(self): return False
        def identity(self):
            return {**process, "creation_time": process["creation_time"] + int(attack == "pid_reuse")}
    monkeypatch.setattr(install.windows, "ProcessHandle", Process)
    monkeypatch.setattr(install.windows, "listener_pids", lambda _port: [43 if attack == "foreign_listener" else 42])
    monkeypatch.setattr(install.windows, "process_details", lambda _pid:
        {"argv": [executable, "-I", "-B", "-m", "console_runtime.installation"]})
    monkeypatch.setattr(mcp_server, "read_discovery_locator", lambda **kw:
        {"gateway": "http://127.0.0.1:8790/mcp", "cli_entry": str(Path(selection["roots"]["install_root"]) / "console" / "emh.py")})
    result = install.Installation.observe(manager, selection)
    assert result["status"] == ("RUNNING" if attack == "none" else "OWNERSHIP_CONFLICT")


@pytest.mark.parametrize("attack", ["missing_target", "wrong_current", "nonhex_operation", "unknown_retirement",
    "invalid_process", "invalid_roots", "wrong_stage", "downgrade", "wrong_task_name"])
def test_pending_record_corruption_fails_before_any_platform_mutation(coordinator, attack):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    record = manager.read()
    pending = record['pending']
    if attack == 'missing_target': pending['target'] = None
    elif attack == 'wrong_current': record['current'] = pending['target']
    elif attack == 'nonhex_operation': pending['id'] = 'z' * 32
    elif attack == 'unknown_retirement': pending['retirement'] = {'stage': 'trust_me'}
    elif attack == 'invalid_process': pending['retirement'] = {'process': {'pid': 42}, 'incarnation': 'a' * 32}
    elif attack == 'invalid_roots': pending['target']['roots'] = None
    elif attack == 'wrong_stage': pending['kind'] = 'stop'
    elif attack == 'downgrade': record['release_floor'] = 1
    elif attack == 'wrong_task_name': pending['target']['task_name'] = '../another-task'
    manager.save(record)
    original = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError): manager.resume()
    assert (manager.root / install.RECORD).read_bytes() == original
    assert backend.registrations == backend.starts == 0


@pytest.mark.parametrize('name,content', [
    ('gateway-stop.request', '{}'), ('gateway-stop.request', '{'),
    ('gateway-lifecycle.json', '{}'), ('gateway-lifecycle.json', '{"schema_version":"future"}'),
    ('gateway-lifecycle/selection.json', '{}')])
def test_setup_reentry_rejects_invalid_lifecycle_content_without_repair(tmp_path, name, content):
    roots = ResolvedEmhRoots.resolve(state_root=tmp_path / 'state',
        install_root=tmp_path / 'artifact', resource_root=tmp_path / 'artifact')
    path = roots.run_root / name
    path.parent.mkdir(parents=True)
    path.write_text(content)
    result = setup.classify_setup_state(roots)
    assert result['status'] == 'BLOCKED'
    assert result['reason_codes'] == ['LIFECYCLE_CONTENT_INVALID']
    assert path.read_text() == content


def test_task_replaced_but_old_incarnation_alive_is_not_recovery_permission(coordinator, monkeypatch):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    manager.resume()
    record = manager.read()
    process = {'pid': 42, 'creation_time': 12345, 'executable': str(manager.root / 'old.exe'), 'owner_sid': 'synthetic-sid'}
    manager.select(**{**kwargs, 'archive_sha256': 'd' * 64, 'release_order': 2, 'replaces': 'a' * 64})
    record = manager.read()
    record['pending']['retirement'] = {'process': process, 'incarnation': 'a' * 32}
    manager.save(record)
    target = record['pending']['target']
    backend.row = {'identity': target['task_identity'], 'enabled': False, 'state': 1, 'instances': []}
    class Alive:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def identity(self): return process
        def exited(self): return False
    monkeypatch.setattr(install.windows, 'ProcessHandle', Alive)
    with pytest.raises(install.InstallationError, match='UNREGISTERED_LIVE_PROCESS'):
        manager.resume()
    assert manager.read()['pending']['stage'] == 'intent'
    assert backend.starts == 1


@pytest.mark.parametrize('kind', ['start', 'stop', 'uninstall'])
def test_commit_write_fault_keeps_operation_recoverable(coordinator, monkeypatch, kind):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    manager.resume()
    backend.row.update(state=1, instances=[])
    save = manager.save
    def fault(record):
        if record['pending'] is None: raise OSError('synthetic completion write fault')
        save(record)
    monkeypatch.setattr(manager, 'save', fault)
    with pytest.raises(OSError): manager.request(kind)
    assert manager.read()['pending']['kind'] == kind
    monkeypatch.setattr(manager, 'save', save)
    assert manager.resume()['status'] == {'start':'RUNNING','stop':'INSTALLED_STOPPED','uninstall':'UNINSTALLED'}[kind]


@pytest.mark.parametrize('kind,stage', [('stop','intent'), ('uninstall','intent'), ('transfer','intent')])
def test_logon_entry_cannot_resurrect_fenced_selection(coordinator, monkeypatch, kind, stage):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    manager.resume()
    if kind == 'transfer':
        manager.select(**{**kwargs, 'archive_sha256': 'd' * 64, 'release_order':2, 'replaces':'a' * 64})
    else:
        record = manager.read()
        record['pending'] = {'id':'a'*32, 'kind':kind, 'stage':stage,
            'target':record['current'], 'before':record['current'], 'retirement':{}}
        manager.save(record)
    monkeypatch.setattr(install, 'Installation', lambda *_: manager)
    with pytest.raises(install.InstallationError, match='FENCED'):
        install.run_selected(manager.root, manager.read()['current']['selection_id'])
    assert backend.starts == 1


def test_entry_in_flight_blocks_transfer_even_before_runtime_publication(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    lock = install.WriterLock(str(manager.root / 'runtime-owner'))
    lock.acquire()
    try:
        with pytest.raises(install.InstallationError, match='OWNER_STILL_ACTIVE'):
            manager.resume()
        assert backend.registrations == backend.starts == 0
    finally:
        lock.release()
    assert manager.resume()['status'] == 'RUNNING'


def test_concurrent_coordinator_cannot_replace_pending_intent(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    before = (manager.root / install.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(install.WriterAlreadyActiveError): manager.resume()
    assert (manager.root / install.RECORD).read_bytes() == before
    assert backend.starts == backend.registrations == 0


def old_selected_pending(coordinator):
    """Old V1 record shape, original maintenance IDs, synthetic routes only."""
    manager, backend, kwargs = coordinator
    data = kwargs['data_root']
    manager.select(**{**kwargs, 'layout':'legacy', 'run_root':data / 'console' / 'run',
                      'config_root':data / 'console' / 'run'})
    record = manager.read()
    pending = record['pending']
    pending.update(id='a60ffabbd9de451f9a3c33a0c18f5dfa', stage='selected')
    target = pending['target']
    target['selection_id'] = '6613d9554f0a44ccb56ff61d2f9e70e3'
    target['task_identity'] = backend.plan(manager._xml(target))['identity']
    pending['retirement'] = {'authorization_ref':'SYNTHETIC_CONTROLLER_ONLY', 'legacy': {
        'task_name':target['task_name'], 'task_identity':'d' * 64,
        'process':{'pid': 999999, 'creation_time':1, 'executable':str(data / 'pythonw.exe'),
                   'owner_sid':'synthetic-sid'}, 'instance_guid':'synthetic-old-instance',
        'port':target['port'], 'data_root':str(data), 'executable_sha256':'e' * 64}}
    record['current'] = copy.deepcopy(target)
    manager.save(record)
    backend.row = {'identity':'c' * 64, 'definition_identity':target['task_identity'],
                   'enabled':False, 'state':1, 'instances':[]}
    return manager, backend, record


def test_planner_is_deterministic_zero_mutation_and_resume_consumes_same_model(coordinator, monkeypatch):
    manager, backend, record = old_selected_pending(coordinator)
    before = {str(p.relative_to(manager.root)): (p.read_bytes(), p.stat().st_mtime_ns)
              for p in manager.root.rglob('*') if p.is_file()}
    events = []
    original_decision = install.recovery_decision
    def traced(record, facts):
        decision = original_decision(record, facts)
        events.append(copy.deepcopy(decision))
        return decision
    monkeypatch.setattr(install, 'recovery_decision', traced)
    def forbidden(*args, **kwargs): raise AssertionError('PLANNER_MUTATION_ATTEMPT')
    with monkeypatch.context() as guard:
        for name in ('register', 'reconcile_security', 'enable', 'start', 'delete'):
            guard.setattr(backend, name, forbidden)
        for name in ('save', 'locked', '_assert_no_runtime_owner', '_retire', '_retire_legacy', '_cleanup_locator'):
            guard.setattr(manager, name, forbidden)
        guard.setattr(install, 'atomic_record', forbidden)
        guard.setattr(install.WriterLock, 'acquire', forbidden)
        guard.setattr(install.windows, 'protect_new_directory', forbidden)
        guard.setattr(mcp_server, 'publish_discovery_locator', forbidden)
        guard.setattr(setup.ActorRegistry, 'provision_owner_credential', forbidden)
        plan = manager.plan(expected_operation_id=record['pending']['id'])
        assert plan == manager.plan(expected_operation_id=record['pending']['id'])
    assert plan['status'] == 'RECOVERY_PLAN'
    assert plan['recovery_class'] == 'SECURITY_RECONCILIATION_REQUIRED'
    assert plan['required_mutations'][0] == 'APPLY_PLANNED_SECURITY_DESCRIPTOR'
    assert plan['target']['definition'] == 'EXACT_PENDING_TARGET'
    assert plan['plan_is_authorization'] is False
    assert 'REGISTER_TARGET_DEFINITION' in plan['explicitly_not_required']
    assert 'RETIRE_PREDECESSOR' in plan['explicitly_not_required']
    assert before == {str(p.relative_to(manager.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in manager.root.rglob('*') if p.is_file()}
    first_decision = len(events)
    repair = backend.reconcile_security
    mutations = []
    def applied(*args, **kwargs):
        mutations.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
        return repair(*args, **kwargs)
    monkeypatch.setattr(backend, 'reconcile_security', applied)
    assert manager.resume(expected_operation_id=plan['operation_id'])['status'] == 'RUNNING'
    assert events[first_decision] == plan
    assert mutations[0] == plan['required_mutations'][0]


@pytest.mark.parametrize('attack', ['replacement', 'enabled', 'descriptor', 'listener',
    'pending', 'corrupt', 'selection', 'live_old', 'unknown_read', 'runtime_owner'])
def test_stale_plan_never_authorizes_changed_recovery(coordinator, monkeypatch, attack):
    manager, backend, record = old_selected_pending(coordinator)
    plan = manager.plan(expected_operation_id=record['pending']['id'])
    assert plan['status'] == 'RECOVERY_PLAN'
    if attack == 'replacement': backend.row['definition_identity'] = 'f' * 64
    elif attack == 'enabled': backend.row['enabled'] = True
    elif attack == 'descriptor': backend.row['identity'] = 'f' * 64
    elif attack == 'listener': monkeypatch.setattr(install.windows, 'listener_pids', lambda _: [123])
    elif attack == 'pending':
        record['pending']['id'] = 'f' * 32
        manager.save(record)
    elif attack == 'corrupt': (manager.root / install.RECORD).write_bytes(b'{')
    elif attack == 'selection':
        record['pending']['target']['selection_id'] = 'f' * 32
        record['current'] = copy.deepcopy(record['pending']['target'])
        manager.save(record)
    elif attack == 'live_old':
        class Alive:
            def __init__(self, *_): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def exited(self): return False
            def identity(self): return record['pending']['retirement']['legacy']['process']
        monkeypatch.setattr(install.windows, 'ProcessHandle', Alive)
    elif attack == 'unknown_read':
        def denied(*_): raise install.windows.WindowsInstallationError('TASK_DESCRIPTOR_UNKNOWN')
        monkeypatch.setattr(backend, 'observe', denied)
    elif attack == 'runtime_owner': monkeypatch.setattr(install.windows, 'writer_lock_active', lambda _: True)
    observed_bytes = (manager.root / install.RECORD).read_bytes()
    blocked = manager.plan(expected_operation_id=plan['operation_id'])
    assert blocked['status'] == 'BLOCKED' and blocked['required_mutations'] == [] and blocked['steps'] == []
    with pytest.raises((install.InstallationError, install.windows.WindowsInstallationError)):
        manager.resume(expected_operation_id=plan['operation_id'])
    assert backend.starts == backend.registrations == backend.security_writes == 0
    assert (manager.root / install.RECORD).read_bytes() == observed_bytes


def test_planner_neither_initializes_missing_root_nor_accepts_a_supplied_plan(tmp_path):
    manager = install.Installation(tmp_path / 'absent', scheduler=object())
    assert manager.plan()['status'] == 'BLOCKED'
    assert not manager.root.exists()
    with pytest.raises(TypeError): manager.resume(plan={'status': 'RECOVERY_PLAN'})


def test_cli_plan_projects_product_decision_and_operation_guard(coordinator, monkeypatch, capsys):
    manager, _, record = old_selected_pending(coordinator)
    monkeypatch.setattr(install, 'Installation', lambda *_: manager)
    assert install.main(['plan', '--operation-id', record['pending']['id']]) == 0
    assert json.loads(capsys.readouterr().out)['recovery_class'] == 'SECURITY_RECONCILIATION_REQUIRED'
    assert install.main(['plan', '--operation-id', 'f' * 32]) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked['reason_code'] == 'PENDING_OPERATION_IDENTITY_CONFLICT'
    assert blocked['required_mutations'] == []


def test_planner_observes_coordinator_lock_without_writing_it(coordinator):
    manager, _, _ = old_selected_pending(coordinator)
    with manager.locked():
        lock = manager.root / 'writer.lock'
        metadata = lock.read_bytes()[1:] if os.name != 'nt' else None
        assert manager.plan()['reason_code'] == 'INSTALLATION_OPERATION_ACTIVE'
        if metadata is not None: assert lock.read_bytes()[1:] == metadata


@pytest.mark.parametrize('failure', ['none', 'crash_after_descriptor', 'enable', 'start', 'readiness'])
@pytest.mark.parametrize('stage', ['selected', 'intent'])
def test_old_v1_selected_pending_same_operation_resume(coordinator, monkeypatch, failure, stage):
    manager, backend, record = old_selected_pending(coordinator)
    if stage == 'intent':
        record['pending']['stage'] = 'intent'
        record['current'] = None
        manager.save(record)
    original_bytes = (manager.root / install.RECORD).read_bytes()
    pending = record['pending']
    repair, enable, start, observe = backend.reconcile_security, backend.enable, backend.start, manager.observe
    class Crash(BaseException): pass
    def interrupted(*args, **kwargs):
        repair(*args, **kwargs)
        raise Crash()
    def failed(*args, **kwargs): raise OSError('synthetic platform failure')
    if failure == 'crash_after_descriptor': monkeypatch.setattr(backend, 'reconcile_security', interrupted)
    if failure == 'enable': monkeypatch.setattr(backend, 'enable', failed)
    if failure == 'start': monkeypatch.setattr(backend, 'start', failed)
    if failure == 'readiness': monkeypatch.setattr(manager, 'observe', lambda _: {'status':'OWNERSHIP_CONFLICT'})
    if failure != 'none':
        with pytest.raises((Crash, OSError, install.InstallationError)):
            manager.resume(expected_operation_id=pending['id'])
        if stage == 'selected' or failure == 'crash_after_descriptor':
            assert (manager.root / install.RECORD).read_bytes() == original_bytes
        else:
            assert manager.read()['pending']['id'] == pending['id']
            assert manager.read()['pending']['target'] == pending['target']
        assert manager.read()['release_floor'] == 0
        monkeypatch.setattr(backend, 'reconcile_security', repair)
        monkeypatch.setattr(backend, 'enable', enable)
        monkeypatch.setattr(backend, 'start', start)
        monkeypatch.setattr(manager, 'observe', observe)
    assert manager.resume(expected_operation_id=pending['id'])['status'] == 'RUNNING'
    after = manager.read()
    assert after['current'] == pending['target'] and after['pending'] is None
    assert after['release_floor'] == 1
    assert backend.registrations == 0 and backend.security_writes == 1 and backend.starts == 1


@pytest.mark.parametrize('attack', ['operation', 'selection', 'target_hash', 'artifact', 'unknown_task', 'other_installation'])
def test_old_pending_mismatch_never_repairs_security(coordinator, attack):
    manager, backend, record = old_selected_pending(coordinator)
    expected = record['pending']['id']
    if attack == 'operation': expected = 'f' * 32
    if attack == 'selection': record['pending']['target']['selection_id'] = 'f' * 32
    if attack == 'target_hash':
        record['pending']['target']['task_identity'] = 'f' * 64
        record['current'] = copy.deepcopy(record['pending']['target'])
    if attack == 'artifact': record['pending']['target']['artifact']['archive_sha256'] = 'f' * 64
    if attack == 'unknown_task': backend.row = None
    if attack == 'other_installation': backend.row['definition_identity'] = 'f' * 64
    manager.save(record)
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError): manager.resume(expected_operation_id=expected)
    assert (manager.root / install.RECORD).read_bytes() == before
    assert backend.security_writes == backend.registrations == backend.starts == 0


def test_post_write_conflict_never_enables_or_restores(coordinator, monkeypatch, capsys):
    manager, backend, record = old_selected_pending(coordinator)
    def failed(*args, **kwargs):
        backend.security_writes += 1
        raise install.windows.WindowsInstallationError('POST_WRITE_IDENTITY_CONFLICT',
            security_side_effect='POSSIBLE_OR_OBSERVED')
    monkeypatch.setattr(backend, 'reconcile_security', failed)
    monkeypatch.setattr(install, 'Installation', lambda *_: manager)
    assert install.main(['resume', '--operation-id', record['pending']['id']]) == 2
    body = json.loads(capsys.readouterr().out)
    assert body['reason_code'] == 'POST_WRITE_IDENTITY_CONFLICT'
    assert body['security_side_effect'] == 'POSSIBLE_OR_OBSERVED'
    assert not body['activation_allowed'] and not body['automatic_restore_descriptor']
    assert not backend.row['enabled'] and backend.starts == 0 and backend.security_writes == 1
    assert manager.read() == record


@pytest.mark.parametrize('operation', ['select', 'resume', 'abort', 'start', 'stop', 'uninstall'])
def test_all_cooperating_product_mutators_share_installation_lock(coordinator, operation):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    before = (manager.root / install.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(install.WriterAlreadyActiveError):
            if operation == 'select': manager.select(**kwargs)
            elif operation in ('start', 'stop', 'uninstall'): manager.request(operation)
            else: getattr(manager, operation)()
    assert (manager.root / install.RECORD).read_bytes() == before
    assert backend.security_writes == backend.registrations == backend.starts == 0


def test_cli_read_only_bootstrap_and_write_helpers_keep_selected_routes(tmp_path, monkeypatch):
    import emh
    routes = ResolvedEmhRoots.resolve(state_root=tmp_path / 'state',
        install_root=tmp_path / 'artifact', resource_root=tmp_path / 'artifact')
    monkeypatch.setattr(emh, '_SELECTED_ROOT_ROUTES', routes)
    reader = emh._gateway(read_only=True)
    writer = emh._gateway()
    for gateway in (reader, writer):
        assert gateway.config_root == routes.config_root
        assert gateway.candidate_store_path == routes.candidate_store_path
        assert gateway.goal_ledger.path == routes.goal_ledger_path
        assert gateway.audit.root == routes.audit_root
        assert gateway.relations.store_root == routes.relation_root
    assert reader.read_only
    assert not routes.run_root.exists()


def test_cli_selection_environment_does_not_leak_into_next_invocation(tmp_path, monkeypatch):
    import emh
    before = os.environ.get('EMH_RUN_DIR')
    def select(_):
        os.environ['EMH_RUN_DIR'] = str(tmp_path / 'selected')
        return None
    monkeypatch.setattr(install, 'selected_cli_routes', select)
    monkeypatch.setattr(emh, 'cmd_projects', lambda _: 0)
    assert emh.main(['projects']) == 0
    assert os.environ.get('EMH_RUN_DIR') == before


def _fixture_upgrade(coordinator):
    manager, backend, kwargs = coordinator
    manager.select(**kwargs)
    manager.resume()
    return manager, backend, {**kwargs, 'archive_sha256': 'd' * 64,
                             'release_order': 2, 'replaces': 'a' * 64}


def test_proposed_plan_zero_mutation_and_select_share_qualification(coordinator, monkeypatch):
    manager, backend, proposal = _fixture_upgrade(coordinator)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in manager.root.rglob('*') if p.is_file()}
    row = copy.deepcopy(backend.row)
    original = manager._transfer_eligibility
    calls = []
    def qualify(**kw):
        calls.append(kw)
        return original(**kw)
    monkeypatch.setattr(manager, '_transfer_eligibility', qualify)
    def forbidden(*a, **kw): raise AssertionError('planner attempted mutation')
    with monkeypatch.context() as guard:
        for obj, names in ((manager, ['save', 'locked', 'select']),
                           (backend, ['register', 'enable', 'start', 'delete', 'reconcile_security']),
                           (install.artifacts, ['materialize']), (install, ['atomic_record', 'WriterLock']),
                           (install.windows, ['protect_new_directory']), (install.uuid, ['uuid4'])):
            for name in names: guard.setattr(obj, name, forbidden)
        plan = manager.plan_transfer(**proposal)
    assert plan['status'] == 'PROPOSED_TRANSFER_PLAN'
    assert plan['transfer_class'] == 'NORMAL_ARTIFACT_TO_ARTIFACT'
    assert plan['operation_id'] is None and plan['target_selection_id'] is None
    assert not plan['plan_is_authorization'] and not plan['installation_mutation']
    assert plan['source']['artifact']['archive_sha256'] == 'a' * 64
    assert plan['proposed_target']['artifact']['archive_sha256'] == 'd' * 64
    assert 'MATERIALIZED_CLOSURE_AND_ACL' in plan['later_verification_gates']
    assert backend.row == row
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in manager.root.rglob('*') if p.is_file()}
    result = manager.select(**proposal, expected_current=plan['expected_current'])
    assert result['status'] == 'PENDING_TRANSFER' and len(calls) == 2
    pending = manager.read()['pending']
    assert pending['target']['selection_id'] != pending['before']['selection_id']
    assert {k: v for k, v in pending['target'].items() if k not in ('selection_id', 'task_identity')} == plan['proposed_target']


@pytest.mark.parametrize('change,reason', [
    ('pending', 'PENDING_OPERATION'), ('source', 'PROPOSED_SOURCE_CHANGED'),
    ('task', 'OWNERSHIP_CONFLICT'), ('descriptor', 'OWNERSHIP_CONFLICT'),
    ('incarnation', 'PROPOSED_SOURCE_CHANGED'), ('archive', 'EXTERNAL_ARCHIVE_DIGEST_MISMATCH')])
def test_select_reobserves_stale_proposal_before_materialization(coordinator, monkeypatch, change, reason):
    manager, backend, proposal = _fixture_upgrade(coordinator)
    plan = manager.plan_transfer(**proposal)
    if change == 'pending':
        manager.select(**proposal)
    elif change == 'source':
        record = manager.read()
        record['current']['selection_id'] = 'f' * 32
        manager.save(record)
    elif change in ('task', 'descriptor'):
        backend.row['identity'] = 'f' * 64
    elif change == 'incarnation':
        original = manager.observe
        monkeypatch.setattr(manager, 'observe', lambda s: {**original(s), 'incarnation': 'new'})
    else:
        def changed(*a, **kw): raise install.artifacts.ArtifactVerificationError(reason)
        monkeypatch.setattr(install.artifacts, 'verify_archive', changed)
    before = (manager.root / install.RECORD).read_bytes()
    def forbidden(*a, **kw): raise AssertionError('stale proposal materialized')
    monkeypatch.setattr(install.artifacts, 'materialize', forbidden)
    with pytest.raises((install.InstallationError, install.artifacts.ArtifactVerificationError), match=reason):
        manager.select(**proposal, expected_current=plan['expected_current'])
    assert (manager.root / install.RECORD).read_bytes() == before


@pytest.mark.parametrize('field,value,reason', [
    ('replaces', 'f'*64, 'DOWNGRADE'), ('release_order', 1, 'DOWNGRADE'),
    ('data_root', Path('C:/elsewhere'), 'BUSINESS_DATA_MOVE'),
    ('port', 18001, 'RUNTIME_CONTRACT'), ('layout', 'legacy', 'IDENTITY_CHANGE'),
    ('locator_path', 'C:/other/locator.json', 'LOCATOR_LOCATION'),
    ('legacy_maintenance', {'authorization_ref': 'not-normal'}, 'LEGACY')])
def test_shared_proposed_and_select_rejections(coordinator, field, value, reason):
    manager, _, proposal = _fixture_upgrade(coordinator)
    proposal[field] = value
    assert manager.plan_transfer(**proposal)['status'] == 'BLOCKED'
    with pytest.raises(install.InstallationError, match=reason):
        manager.select(**proposal)


def test_same_artifact_is_no_change_and_recovery_without_target_unchanged(coordinator):
    manager, _, proposal = _fixture_upgrade(coordinator)
    proposal.update(archive_sha256='a'*64, release_order=1)
    before = manager.read()
    assert manager.plan_transfer(**proposal)['status'] == 'NO_CHANGE'
    assert manager.select(**proposal)['status'] == 'NO_CHANGE'
    assert manager.read() == before and manager.plan()['status'] == 'NO_PENDING_OPERATION'


def test_select_checks_under_lock_and_rejects_change_during_materialization(coordinator, monkeypatch):
    manager, _, proposal = _fixture_upgrade(coordinator)
    from runtime.writer_lock import WriterLock
    original = install.artifacts.materialize
    def changed(*args, **kwargs):
        assert install.windows.writer_lock_active(manager.root / 'writer.lock')
        record = manager.read()
        record['current']['selection_id'] = 'e'*32
        manager.save(record)
        return original(*args, **kwargs)
    monkeypatch.setattr(install.artifacts, 'materialize', changed)
    with pytest.raises(install.InstallationError, match='CHANGED_AFTER_MATERIALIZATION'):
        manager.select(**proposal)
    assert manager.read()['pending'] is None


def test_cli_does_not_silently_ignore_proposed_target_on_recovery_plan(monkeypatch, capsys):
    monkeypatch.setattr(install, 'Installation', lambda _: object())
    assert install.main(['plan', '--archive', 'target.zip']) == 2
    assert 'USE_PLAN_TRANSFER' in capsys.readouterr().out


def _small_archive(tmp_path, *, extra=False):
    import zipfile
    from console_runtime import artifact_verification as a
    members = {name: b'not executable test bytes' for name in (
        'python.exe', 'pythonw.exe', 'console/emh.py',
        'console/console_runtime/gateway_lifecycle.py', 'console/console_runtime/installation.py')}
    manifest = {'runtime_manifest_version': 'EMH_PRIVATE_RUNTIME_MATERIALIZED_V1',
        'files': [{'path': k, 'size': len(v), 'sha256': a.digest_bytes(v)} for k,v in members.items()]}
    raw = json.dumps(manifest).encode()
    path = tmp_path / 'target.zip'
    with zipfile.ZipFile(path, 'w') as z:
        for name, value in members.items(): z.writestr(name, value)
        z.writestr('runtime-manifest.json', raw)
        if extra: z.writestr('unexpected.py', b'x')
    return path, a.digest_file(path), a.digest_bytes(raw)


def test_archive_preflight_no_extraction_or_code_and_member_closure(tmp_path, monkeypatch):
    from console_runtime import artifact_verification as a
    path, digest, manifest = _small_archive(tmp_path)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    def forbidden(*args, **kw): raise AssertionError('archive validation attempted write')
    monkeypatch.setattr(Path, 'mkdir', forbidden)
    monkeypatch.setattr(install.windows, 'protect_new_directory', forbidden)
    assert len(a.verify_archive(path, archive_sha256=digest, manifest_sha256=manifest)['files']) == 5
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    with pytest.raises(a.ArtifactVerificationError, match='ARCHIVE_DIGEST'):
        a.verify_archive(path, archive_sha256='0'*64, manifest_sha256=manifest)
    path, digest, manifest = _small_archive(tmp_path, extra=True)
    with pytest.raises(a.ArtifactVerificationError, match='CLOSURE_MISMATCH'):
        a.verify_archive(path, archive_sha256=digest, manifest_sha256=manifest)
