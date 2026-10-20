"""Selected Setup first writes: real stores/pipeline, synthetic OS/artifact boundary."""
from contextlib import nullcontext
import copy
import hashlib
import json
from pathlib import Path
import secrets
import sys
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.setup import initialize_setup_state
from console_runtime.orchestrator import OrchestratorGateway
from tools.sqlite_restore_lab import receipt_for
from console_runtime import gateway_lifecycle as qi18_lifecycle, mcp_server as qi18_mcp
QI18_REAL_LIFECYCLE_RUN = qi18_lifecycle.run


@pytest.mark.parametrize("inherited", [None, "foreign"])
def test_qi18_local_write_restart_uses_real_lifecycle_bound_root(
        local_lifecycle, monkeypatch, inherited, record_property):
    """Real local_write control/start dispatcher; OS and server substituted."""
    import os
    world, live = local_lifecycle
    manager, roots, _ = world
    assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    if inherited is None:
        monkeypatch.delenv("EMH_CONTROL_ROOT", raising=False)
    else:
        monkeypatch.setenv("EMH_CONTROL_ROOT", str(manager.root.parent / "foreign"))
    captured = {}
    selection = manager.read()["current"]
    for name in install._roots(selection).release_environment():
        monkeypatch.setenv(name, str(roots.run_root) if name == "EMH_RUN_DIR" else os.environ.get(name, ""))
    def endpoint(arguments, **kwargs):
        captured.update(kwargs)
        live["stop_identity"] = copy.deepcopy(kwargs["stop_identity"])
        Path(selection["locator_path"]).write_text(json.dumps({
            "gateway": "http://127.0.0.1:%d/mcp" % selection["port"],
            "cli_entry": str(roots.install_root / "console/emh.py")}), encoding="utf-8")
        return "QI18_BLOCKING_SERVICE_REPLACEMENT"
    monkeypatch.setattr(qi18_lifecycle, "run", QI18_REAL_LIFECYCLE_RUN)
    monkeypatch.setattr(qi18_mcp, "main", endpoint)
    assert manager.request("start")["status"] == "RUNNING"
    live["threads"][-1].join(5)
    assert not live.get("errors"), live.get("errors")
    assert captured.get("installation_control_root") == manager.root
    assert manager.read()["guard"]["local_write"]["operation_id"]
    assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    record_property("qi18_local_write_restart", {"actual": ["Installation.request/resume/save", "run_selected", "gateway_lifecycle.run"],
        "substitutions": ["OS/Scheduler/process/SID/ACL", "artifact qualification", "blocking server endpoint"],
        "native_acceptance": False})

PROJECT = "project:sandbox-alpha"
ACTOR = "WEB_CHATGPT"
FORWARD_OPERATION = "f" * 32


class ForwardScheduler:
    """Explicit OS Task facts only; real XML builders and generation evaluator run."""
    def __init__(self):
        self.tasks, self.calls = {}, []

    def plan(self, xml):
        return {"identity": hashlib.sha256(xml.encode()).hexdigest()}

    def observe(self, name):
        return copy.deepcopy(self.tasks.get(name))

    def register(self, name, xml, expected_identity):
        assert expected_identity is None and name not in self.tasks
        self.calls.append(("register", name))
        self.tasks[name] = {"identity": self.plan(xml)["identity"], "enabled": False,
                            "state": 3, "instances": []}

    def enable(self, name, identity, enabled):
        assert self.tasks[name]["identity"] == identity
        self.calls.append(("enable", name))
        self.tasks[name]["enabled"] = enabled

    def start(self, name, identity):
        assert self.tasks[name]["identity"] == identity and self.tasks[name]["enabled"]
        self.calls.append(("start", name))
        self.tasks[name].update(state=4, instances=[{"engine_pid": 700 + len(self.calls)}])


def forward_world(tmp_path, monkeypatch, *, business=True, admit=True, real_schemas=False):
    from tests.console.test_generation_convergence import _host_contract
    artifact = tmp_path / "control" / "artifacts" / ("a" * 64)
    payload = {name: ("synthetic " + name).encode() for name in (
        "python.exe", "pythonw.exe", "console/emh.py",
        "console/console_runtime/installation.py", "console/console_runtime/server.py",
        "console/console_runtime/resident.py", "console/console_runtime/tunnel_resident.py",
        "console/console_runtime/gateway_lifecycle.py", "console/console_runtime/candidate_store_maintenance.py")}
    # The observer reads this producer's real static template; hash these bytes
    # through the existing fixture manifest rather than mocking source proof.
    payload["console/console_runtime/installation.py"] = (
        ROOT / "console/console_runtime/installation.py").read_bytes()
    if real_schemas:
        payload.update({p.relative_to(ROOT).as_posix(): p.read_bytes()
                        for p in (ROOT / "schema").rglob("*") if p.is_file()})
    for name, raw in payload.items():
        path = artifact / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    files = [{"path": n, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
             for n, raw in sorted(payload.items())]
    source = {"repository": "Engineering-Memory", "commit": "a" * 40, "tree": "b" * 40}
    identity = install.artifacts.application_identity(files)
    contract = install.generations.build_artifact_contract(source=source, files=files,
                                                          application_identity=identity)
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": source, "files": files, "application_paths": sorted(payload),
        "application_identity": identity, "production_generation_contract": contract,
        "installation_contract": {"protocol": install.VERSION,
            "storage_layouts": ["legacy", "split_setup"], "locator": "EMH_DISCOVERY_LOCATOR_V1"}}
    raw = json.dumps(manifest, sort_keys=True).encode()
    (artifact / "runtime-manifest.json").write_bytes(raw)
    world = new_world(tmp_path, monkeypatch, selected_manifest=hashlib.sha256(raw).hexdigest(),
                      planned_tasks=True)
    manager, roots, gateway = world
    if admit:
        _enable(world, monkeypatch)
    if business:
        for n in range(2):
            _full_readback(roots, gateway, gateway.receipts.submit(
                receipt_for("forward-source-" + str(n)), transport="CLI"))
    template = _host_contract(manager.root)
    tunnel = {"profile": "public-test-profile", "runtime_key_file": "public-key-reference",
        "actor_credential_target": "public-credential-reference", "run_dir": str(roots.run_root),
        "external_dependency_root": template["tunnel_dependency_root"],
        "expected_generation": contract["generation_id"],
        "external_dependencies": template["tunnel_dependencies"],
        "bundled_cloudflared": template["bundled_cloudflared"]}
    monkeypatch.setattr(install.generations, "_assert_protected_dependency_path", lambda *a: None)
    monkeypatch.setattr(install.generations, "_observe_dependency_version", lambda item: item["version"])
    monkeypatch.setattr(install.windows, "boot_identity", lambda: "synthetic-boot")
    monkeypatch.setattr(install.windows, "assert_acl", lambda path, **kwargs: None)
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    manager.scheduler = ForwardScheduler()
    monkeypatch.setattr(install.windows, "Scheduler", lambda: manager.scheduler)
    return world, tunnel


def prepare_forward(world, tunnel):
    manager = world[0]
    return manager.prepare_setup_full(operation_id=FORWARD_OPERATION, tunnel=tunnel,
        expected_revision=manager.read()["guard"]["revision"],
        expected_control_sha256=hashlib.sha256((manager.root / install.RECORD).read_bytes()).hexdigest())


def advance_forward(manager):
    return manager.advance_setup_full(operation_id=FORWARD_OPERATION,
        expected_revision=manager.read()["guard"]["revision"],
        expected_control_sha256=hashlib.sha256((manager.root / install.RECORD).read_bytes()).hexdigest())


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows replacement sharing")
def test_forward_replace_waits_for_proven_no_effect_reader_release(tmp_path, monkeypatch):
    import threading
    import pywintypes
    import win32file
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    prepare_forward(world, tunnel)
    path = manager.root / install.RECORD
    before = path.read_bytes()
    ready, release = threading.Event(), threading.Event()
    observed, failures = [], []
    def reader():
        with path.open("rb") as handle:
            ready.set()
            if not release.wait(5):
                return
            observed.append(handle.read())
    thread = threading.Thread(target=reader)
    original = win32file.MoveFileEx
    def replacement(*args):
        try:
            return original(*args)
        except pywintypes.error as exc:
            failures.append(exc.winerror)
            release.set()  # Let the real reader close normally after real denial.
            raise
    monkeypatch.setattr(win32file, "MoveFileEx", replacement)
    thread.start()
    try:
        assert ready.wait(5)
        result = advance_forward(manager)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert failures and set(failures) <= {5, 32, 33}
    assert observed == [before]
    assert result["next_effect"] == 1
    current = install.read_record(path)
    assert current["pending"]["effects"][0]["state"] == "observed"
    assert current["guard"]["revision"] == json.loads(before)["guard"]["revision"] + 2
    assert len(manager.scheduler.calls) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows replacement effects")
@pytest.mark.parametrize("attack", ["foreign-change", "lost-response", "unexpected-error", "permanent-denial"])
def test_control_replace_unknown_or_denied_effect_is_not_replayed(tmp_path, monkeypatch, attack):
    import pywintypes
    import win32file
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    prepare_forward(world, tunnel)
    path = manager.root / install.RECORD
    before = path.read_bytes()
    original, calls = win32file.MoveFileEx, []
    def failure(*args):
        calls.append(args)
        if attack == "foreign-change":
            path.write_bytes(before + b" ")
        elif attack == "lost-response":
            original(*args)
        raise pywintypes.error(87 if attack == "unexpected-error" else 5,
                              "MoveFileEx", "injected replacement outcome")
    with monkeypatch.context() as patch:
        patch.setattr(win32file, "MoveFileEx", failure)
        with pytest.raises(pywintypes.error):
            advance_forward(manager)
    assert manager.scheduler.calls == []
    if attack == "permanent-denial":
        assert len(calls) > 1
    else:
        assert len(calls) == 1
    if attack == "lost-response":
        assert manager.read()["pending"]["effects"][0]["state"] == "intent"
        assert advance_forward(manager)["next_effect"] == 1
        assert len(manager.scheduler.calls) == 1
    else:
        assert path.read_bytes() == before + (b" " if attack == "foreign-change" else b"")
    assert list(manager.root.glob(".selection.json.*.tmp")) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows replacement scope")
def test_noncontrol_record_does_not_gain_control_retry(tmp_path, monkeypatch):
    import pywintypes
    import win32file
    calls = []
    def denied(*args):
        calls.append(args)
        raise pywintypes.error(5, "MoveFileEx", "injected access denial")
    monkeypatch.setattr(win32file, "MoveFileEx", denied)
    with pytest.raises(pywintypes.error):
        install.atomic_record(tmp_path / "ordinary.json", {"fixture": True})
    assert len(calls) == 1
    assert not (tmp_path / "ordinary.json").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows replacement deadline")
def test_control_replace_preserves_earlier_caller_deadline(tmp_path, monkeypatch):
    import pywintypes
    import win32file
    manager, _, _ = new_world(tmp_path, monkeypatch)
    path = manager.root / install.RECORD
    before = path.read_bytes()
    record = manager.read()
    clock, calls = [100.0], []
    def failed_at_deadline(*args):
        calls.append(args)
        clock[0] = 100.5
        raise pywintypes.error(5, "MoveFileEx", "injected transient denial")
    with monkeypatch.context() as patch:
        patch.setattr(install.time, "monotonic", lambda: clock[0])
        patch.setattr(win32file, "MoveFileEx", failed_at_deadline)
        with manager.locked():
            with pytest.raises(install.InstallationError, match="CONTROL_WRITE_DEADLINE_EXCEEDED"):
                manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,
                    expected_control_sha256=hashlib.sha256(before).hexdigest(), deadline=100.1)
    assert len(calls) == 1
    assert path.read_bytes() == before
    assert list(manager.root.glob(".selection.json.*.tmp")) == []


@pytest.fixture
def forward_runtime(tmp_path, monkeypatch, request):
    """Run the actual controller and readers over explicit Scheduler/process facts.

    No guard, completion, convergence, launch record or control result is mocked.
    Only Windows processes/Task service/ACL/version probes are synthetic.
    """
    import os
    import threading
    import time
    from types import SimpleNamespace
    from console_runtime import tunnel_resident
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, _ = world
    normal_card = None
    if getattr(request, "param", None) == "normal-upgrade":
        from test_committed_v2_upgrade import prepare_normal_runtime
        normal_card = prepare_normal_runtime(world, tunnel, monkeypatch)
        roots = install._setup_roots(manager.read()["current"])
        gateway = OrchestratorGateway(root_routes=roots, delegation_mode="CONFIRM_ON_HIGH_IMPACT")
        world = manager, roots, gateway
        tunnel = copy.deepcopy(manager.read()["upgrade"]["tunnel"])
        from console_runtime import receipt_gateway
        original_ingress = receipt_gateway.require_local_cli_write_generation
        def selected_ingress(path, **kwargs):
            # Synthetic selected-process observations; the real predicate runs.
            return original_ingress(path, carrier_root=roots.install_root,
                executable=roots.install_root / "python.exe",
                launcher=roots.install_root / "console/emh.py",
                module_origins={n: roots.install_root / n for n in install.generations.LOCAL_CLI_MODULES},
                require_cli_launcher=True, request_preflight=True)
        monkeypatch.setattr(receipt_gateway, "require_local_cli_write_generation", selected_ingress)
    selected = manager.read()["current"]
    owner_pid, child_pid, client_pid = os.getpid(), 987601, 987602
    owner = {"pid": owner_pid, "creation_time": 1001,
             "executable": str(roots.install_root / "pythonw.exe"), "owner_sid": "synthetic-owner"}
    identities = {owner_pid: owner}
    details = {owner_pid: {"argv": install.controller_launch_spec(selected, manager.root), "parent_pid": 999}}
    stop = threading.Event()
    listener = []
    errors, threads = [], []

    class Process:
        def __init__(self, pid):
            if pid not in identities:
                raise install.windows.ProcessNotRunning("synthetic absent")
            self.pid, self.sid = pid, "synthetic-owner"
            self.handle = SimpleNamespace(Close=lambda: None)
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def identity(self): return copy.deepcopy(identities[self.pid])
        def exited(self, timeout=0): return stop.is_set()

    class Child:
        def __init__(self, argv, environment, cwd, job):
            identities[child_pid] = {**owner, "pid": child_pid, "creation_time": 1002,
                                     "executable": argv[0]}
            details[child_pid] = {"argv": argv, "parent_pid": owner_pid}
            self.observer = Process(child_pid)
            original = self.observer.exited
            def exited(timeout=0):
                if timeout:
                    stop.wait(min(timeout / 1000, .02))
                    if stop.is_set():
                        raise SystemExit()
                return original()
            self.observer.exited = exited
        def resume(self, identity): listener[:] = [child_pid]
        def close(self): pass

    monkeypatch.setattr(install.windows, "ProcessHandle", Process)
    monkeypatch.setattr(install.windows, "process_details", lambda pid: copy.deepcopy(details[pid]))
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: list(listener))
    monkeypatch.setattr(install.windows, "ChildJob", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(install.windows, "SuspendedApplicationChild", Child)
    monkeypatch.setattr(install.sys, "executable", owner["executable"])
    original_start = manager.scheduler.start

    def start(name, identity):
        original_start(name, identity)
        task = manager.scheduler.tasks[name]
        if name == selected["task_name"]:
            spec = install.controller_launch_spec(selected, manager.root)
            task.update(instances=[{"engine_pid": owner_pid}],
                        actions=[{"path": spec[0], "arguments": spec[1:]}])
            def worker():
                lock = install.WriterLock(str(manager.root / "runtime-owner"))
                try:
                    lock.acquire()
                    manager._runtime_owner, manager._controller_identity = lock, owner
                    # Task startup re-observes after the dispatching controller releases its lock.
                    with manager.locked(timeout=5):
                        record = manager.read()
                    install.run_controller(manager, record)
                except SystemExit:
                    pass
                except BaseException as exc:
                    import traceback
                    print(traceback.format_exc(), flush=True)
                    errors.append(exc)
                finally:
                    lock.release()
            thread = threading.Thread(target=worker)
            threads.append(thread)
            thread.start()
        elif name == install.TUNNEL_TASK:
            tunnel_resident._log(roots.run_root, "STARTING")
            task["instances"] = [{"engine_pid": owner_pid}]
            identities[client_pid] = {**owner, "pid": client_pid, "creation_time": 1003,
                "executable": tunnel["external_dependencies"][0]["locator"]}
            details[client_pid] = {"argv": [identities[client_pid]["executable"]], "parent_pid": owner_pid}
            tunnel_resident._write_runtime_attestation(roots.run_root,
                generation_id=tunnel["expected_generation"], dependencies=tunnel["external_dependencies"],
                dependency_root=tunnel["external_dependency_root"],
                client_identity={**identities[client_pid], "parent_pid": owner_pid},
                bundled_cloudflared=tunnel["bundled_cloudflared"])

    manager.scheduler.start = start
    try:
        yield ({"world": world, "tunnel": tunnel, "errors": errors, "normal_card": normal_card}
               if normal_card is not None else (world, tunnel, errors))
    finally:
        stop.set()
        for thread in threads:
            thread.join(5)
        assert all(not t.is_alive() for t in threads)


@pytest.mark.parametrize("window", ["launch", "readiness"])
@pytest.mark.parametrize("fault", ["release", "raw", "revision", "operation", "selection", "timeout", "original-error"])
def test_forward_controller_lock_overlap_keeps_identity_and_cause(forward_runtime, monkeypatch, window, fault):
    """Same review barrier: foreground public advance holds the real lock."""
    import threading
    import time
    world, tunnel, errors = forward_runtime
    manager, roots, _ = world
    paths = [roots.candidate_store_path, *sorted(roots.canonical_root.rglob("*"))]
    snapshot = lambda: {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in paths if p.is_file() and "writer" not in p.name.lower()}
    data_before = snapshot()
    reached, release, done, contended = (threading.Event() for _ in range(4))
    main_thread = threading.get_ident()
    original_error = install.InstallationError("R1_ORIGINAL_STARTUP_FAILURE")

    def barrier():
        reached.set()
        if not release.wait(5):
            raise RuntimeError("R1 barrier timed out")
        if fault == "original-error":
            raise original_error

    original_current, original_wait = manager._setup_forward_current, install._wait
    def current(*args, **kwargs):
        value = original_current(*args, **kwargs)
        if window == "launch" and threading.get_ident() != main_thread and not reached.is_set():
            barrier()
        return value
    def ready(*args, **kwargs):
        value = original_wait(*args, **kwargs)
        if window == "readiness" and threading.get_ident() != main_thread and not reached.is_set():
            assert value  # The real readiness predicate ran before the barrier.
            barrier()
        return value
    original_run, original_acquire = install.run_controller, install.WriterLock.acquire
    captured_errors = []
    def run(*args, **kwargs):
        try:
            return original_run(*args, **kwargs)
        except BaseException as exc:
            captured_errors.append(exc)
            raise
        finally:
            done.set()
    def acquire(lock, *args, **kwargs):
        try:
            return original_acquire(lock, *args, **kwargs)
        except install.WriterAlreadyActiveError:
            if (threading.get_ident() != main_thread and release.is_set()
                    and Path(lock.data_dir) == manager.root):
                contended.set()
            raise
    monkeypatch.setattr(manager, "_setup_forward_current", current)
    monkeypatch.setattr(install, "_wait", ready)
    monkeypatch.setattr(install, "run_controller", run)
    monkeypatch.setattr(install.WriterLock, "acquire", acquire)
    prepare_forward(world, tunnel)
    for _ in range(6):
        advance_forward(manager)
    advance_forward(manager)
    assert reached.wait(5)
    control = manager.root / install.RECORD
    expected = [control.read_bytes()]
    original_effect = manager._setup_forward_effect
    def overlap(record, index):
        if index == 6 and not release.is_set():
            assert install._owned_control_lock(manager.root) is not None
            if fault in ("raw", "revision", "operation", "selection"):
                value = json.loads(expected[0])
                if fault == "revision":
                    value["guard"]["revision"] += 1
                elif fault == "operation":
                    value["pending"]["id"] = "9" * 32
                raw = expected[0] + b" " if fault == "raw" else json.dumps(value).encode()
                if fault == "selection":
                    raw = raw.replace(("b" * 32).encode(), ("9" * 32).encode())
                control.write_bytes(raw)  # Explicit hostile fixture drift, never product repair.
                expected[0] = raw
            release.set()
            if fault == "timeout":
                assert done.wait(7)
            else:
                done.wait(2)  # Identical foreground-held window to the independent barrier.
        return original_effect(record, index)
    monkeypatch.setattr(manager, "_setup_forward_effect", overlap)
    foreground_error = None
    try:
        result = advance_forward(manager)
    except Exception as exc:
        foreground_error = exc
    finally:
        release.set()
    if fault == "release":
        until = time.monotonic() + 5
        while not errors and manager.observe_v2(manager.read())["status"] != "RUNNING" and time.monotonic() < until:
            time.sleep(.02)
        assert not captured_errors and not errors and foreground_error is None
        assert contended.is_set()
        assert result["status"] == "UNKNOWN"
        assert manager.observe_v2(manager.read())["status"] == "RUNNING"
        assert advance_forward(manager)["next_effect"] == 7
        assert manager.read()["pending"]["effects"][6]["state"] == "observed"
    else:
        assert done.wait(5)
        assert len(captured_errors) == 1
        failure = captured_errors[0]
        if fault == "original-error":
            assert failure is original_error
            assert isinstance(failure.__cause__, install.WriterAlreadyActiveError)
            assert contended.is_set()
        elif fault == "timeout":
            assert isinstance(failure, install.WriterAlreadyActiveError)
            assert isinstance(failure.__cause__, install.WriterAlreadyActiveError)
            assert contended.is_set()
        else:
            expected_error = ("SETUP_WRITE_AUTHORITY_INVALID" if fault == "selection" else
                              "EXACT_LAUNCH_OPERATION_REQUIRED" if window == "launch" else
                              "CONTROL_CHANGED_AT_READINESS")
            assert isinstance(failure, install.InstallationError)
            assert failure.code == expected_error
        assert control.read_bytes() == expected[0]
    assert snapshot() == data_before
    assert len([c for c in manager.scheduler.calls if c[0] == "start"]) == 1
    assert json.loads(control.read_bytes())["guard"]["mode"] == "WRITE_BLOCKED"


def test_forward_real_controller_convergence_and_third_receipt(forward_runtime):
    import time
    world, tunnel, errors = forward_runtime
    manager, roots, gateway = world
    old = {c["candidate_id"]: c for c in gateway.write_loop.store.all()}
    before_chain = roots.candidate_store_path.read_bytes()
    prepare_forward(world, tunnel)
    for _ in range(6):
        advance_forward(manager)
    advance_forward(manager)  # asynchronous Gateway dispatch, no parent readiness wait
    until = time.monotonic() + 8
    while manager.observe_v2(manager.read())["status"] != "RUNNING" and not errors and time.monotonic() < until:
        time.sleep(.02)
    assert not errors, errors
    assert manager.observe_v2(manager.read())["status"] == "RUNNING"
    # Same intent observes the completed start; it cannot issue a second start.
    if manager.read()["pending"]["effects"][6]["state"] != "observed":
        advance_forward(manager)
    advance_forward(manager)
    advance_forward(manager)
    assert manager.production_generation_status()["status"] == "CONVERGED"
    assert roots.candidate_store_path.read_bytes() == before_chain
    result = manager.promote_setup_writes(operation_id=FORWARD_OPERATION,
        expected_revision=manager.read()["guard"]["revision"],
        expected_control_sha256=hashlib.sha256((manager.root / install.RECORD).read_bytes()).hexdigest())
    assert result["status"] == "FULL_GENERATION_ADMITTED"
    assert manager.setup_full_status(operation_id=FORWARD_OPERATION)["status"] == "COMMITTED"
    assert manager.production_generation_status()["status"] == "CONVERGED"
    # This process is the source pytest carrier. Supply explicit synthetic
    # selected-process observations to the REAL ingress predicate, not a PASS.
    from console_runtime import receipt_gateway
    original_ingress = receipt_gateway.require_local_cli_write_generation
    def selected_ingress(path, **kwargs):
        return original_ingress(path, carrier_root=roots.install_root,
            executable=roots.install_root / "python.exe",
            launcher=roots.install_root / "console/emh.py",
            module_origins={n: roots.install_root / n for n in install.generations.LOCAL_CLI_MODULES},
            require_cli_launcher=True, request_preflight=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(receipt_gateway, "require_local_cli_write_generation", selected_ingress)
        third = gateway.receipts.submit(receipt_for("forward-third-full"), transport="CLI")
    _full_readback(roots, gateway, third)
    assert roots.candidate_store_path.read_bytes().startswith(before_chain)
    for candidate_id, candidate in old.items():
        assert gateway.write_loop.store.get(candidate_id) == candidate
        _full_readback(roots, gateway, {"ingestion_status": "ACCEPTED", "candidate_id": candidate_id})
    assert len([c for c in manager.scheduler.calls if c[0] == "start"]) == 3


def test_forward_prepare_and_registration_fence(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, gateway = world
    result = prepare_forward(world, tunnel)
    assert result["status"] == "NO_EFFECT"
    for _ in range(6):
        advance_forward(manager)
    record = manager.read()
    assert record["pending"]["effects"][6]["state"] == "planned"
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    assert len(manager.scheduler.calls) == 6
    before = roots.candidate_store_path.read_bytes()
    denied = gateway.receipts.submit(receipt_for("during-forward"), transport="CLI")
    assert denied["reason_code"] == "PRODUCTION_WRITE_BLOCKED"
    assert roots.candidate_store_path.read_bytes() == before


def test_forward_genesis_is_explicitly_separate_and_refused(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch, business=False)
    manager = world[0]
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError, match="SETUP_FORWARD_BUSINESS_CHAIN_REQUIRED"):
        prepare_forward(world, tunnel)
    assert (manager.root / install.RECORD).read_bytes() == before
    assert manager.scheduler.calls == []


@pytest.mark.parametrize("attack,code", [
    ("source", "SETUP_FORWARD_SOURCE_CHANGED"),
    ("artifact", "ARTIFACT_MEMBER_CHANGED"),
    ("task", "SETUP_FORWARD_TASK_IDENTITY_UNKNOWN"),
    ("carrier", "PRIVATE_RUNTIME_EXECUTABLE_MISMATCH"),
    ("revision", "SETUP_FORWARD_REVISION_CONFLICT"),
    ("unfinished", "SETUP_FORWARD_UNFINISHED_CANDIDATE"),
    ("physical", "SETUP_FORWARD_V2_CHAIN_REQUIRED"),
])
def test_forward_source_refusals_preserve_control(tmp_path, monkeypatch, attack, code):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, gateway = world
    expected_revision = manager.read()["guard"]["revision"]
    if attack == "source":
        candidate = gateway.write_loop.store.all()[0]
        digest = candidate["review_packet"]["source_content_hash"]
        (roots.canonical_root / "ingestion/evidence" / digest / "source.bin").write_bytes(b"changed")
    elif attack == "artifact":
        (roots.install_root / "console/emh.py").write_bytes(b"changed")
    elif attack == "task":
        manager.scheduler.tasks[manager.read()["current"]["task_name"]] = {
            "identity": "0" * 64, "enabled": False, "state": 3, "instances": []}
    elif attack == "carrier":
        def refused(*args): raise install.InstallationError(code)
        monkeypatch.setattr(manager, "_carrier", refused)
    elif attack == "revision":
        expected_revision += 1
    elif attack == "physical":
        roots.candidate_store_path.write_text("".join(json.dumps(c) + "\n"
            for c in gateway.write_loop.store.all()), encoding="utf-8")
    else:
        gateway.write_loop.store.create(candidate_type="RUNTIME_OBSERVATION", project_id=PROJECT,
            room_id=manager.read()["guard"]["local_write"]["initial_state"]["room_id"],
            claim="incomplete", claim_domain="INTERPRETATION", evidence={"source":"test"},
            intake_source={"source_store":"fixture"})
    before = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(Exception) as caught:
        manager.prepare_setup_full(operation_id=FORWARD_OPERATION, tunnel=tunnel,
            expected_revision=expected_revision, expected_control_sha256=hashlib.sha256(before).hexdigest())
    assert getattr(caught.value, "code", str(caught.value)) == code
    assert (manager.root / install.RECORD).read_bytes() == before
    assert manager.scheduler.calls == []


@pytest.mark.parametrize("action,index", [("register", 0), ("register", 1), ("register", 2),
                                         ("enable", 3), ("enable", 4), ("enable", 5)])
@pytest.mark.parametrize("cut", ["BEFORE", "AFTER"])
def test_forward_effect_response_loss_observed_before_replay(tmp_path, monkeypatch, action, index, cut):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    prepare_forward(world, tunnel)
    for _ in range(index): advance_forward(manager)
    def interrupted(stage):
        if stage == "SETUP_FORWARD_" + cut + "_" + action.upper():
            raise RuntimeError("synthetic response loss")
    with monkeypatch.context() as patch:
        patch.setattr(install, "launch_checkpoint", interrupted)
        with pytest.raises(RuntimeError, match="synthetic response loss"):
            advance_forward(manager)
    assert manager.read()["pending"]["effects"][index]["state"] == "intent"
    calls = len(manager.scheduler.calls)
    report = manager.setup_full_status(operation_id=FORWARD_OPERATION)
    assert report["status"] == ("NO_EFFECT" if cut == "BEFORE" else "COMMITTED")
    advance_forward(manager)
    assert len(manager.scheduler.calls) == calls + (cut == "BEFORE")
    assert manager.read()["pending"]["effects"][index]["state"] == "observed"


def test_forward_start_unknown_never_replayed(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, gateway = world
    prepare_forward(world, tunnel)
    for _ in range(6): advance_forward(manager)
    def interrupted(stage):
        if stage == "SETUP_FORWARD_BEFORE_START": raise RuntimeError("start intent loss")
    with monkeypatch.context() as patch:
        patch.setattr(install, "launch_checkpoint", interrupted)
        with pytest.raises(RuntimeError, match="start intent loss"): advance_forward(manager)
    before = (manager.root / install.RECORD).read_bytes()
    for _ in range(2):
        assert advance_forward(manager)["status"] == "UNKNOWN"
    assert (manager.root / install.RECORD).read_bytes() == before
    assert len(manager.scheduler.calls) == 6
    assert gateway.receipts.submit(receipt_for("unknown-write"), transport="CLI")["reason_code"] == "PRODUCTION_WRITE_BLOCKED"


def test_forward_task_change_after_start_intent_does_not_dispatch(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    prepare_forward(world, tunnel)
    for _ in range(6): advance_forward(manager)
    original = manager.scheduler.observe
    gateway_name = manager.read()["current"]["task_name"]
    def external_race(name):
        if name == gateway_name and manager.read()["pending"]["effects"][6]["state"] == "intent":
            manager.scheduler.tasks[name].update(state=4, instances=[{"engine_pid": 424242}])
        return original(name)
    monkeypatch.setattr(manager.scheduler, "observe", external_race)
    assert advance_forward(manager)["status"] == "UNKNOWN"
    assert len(manager.scheduler.calls) == 6


def drive_forward_to(manager, index, errors):
    import time
    for position in range(index):
        advance_forward(manager)
        if manager.read()["pending"]["effects"][position]["state"] == "intent":
            until = time.monotonic() + 8
            while (manager.setup_full_status(operation_id=FORWARD_OPERATION)["status"] != "COMMITTED"
                   and not errors and time.monotonic() < until):
                time.sleep(.02)
            assert not errors, errors
            assert manager.setup_full_status(operation_id=FORWARD_OPERATION)["status"] == "COMMITTED"
            advance_forward(manager)


@pytest.mark.parametrize("index", [6, 7, 8])
@pytest.mark.parametrize("cut", ["BEFORE", "AFTER"])
def test_forward_every_start_response_loss_has_no_blind_replay(forward_runtime, monkeypatch, index, cut):
    import time
    world, tunnel, errors = forward_runtime
    manager = world[0]
    prepare_forward(world, tunnel)
    drive_forward_to(manager, index, errors)
    def interrupted(stage):
        if stage == "SETUP_FORWARD_" + cut + "_START": raise RuntimeError("lost start response")
    with monkeypatch.context() as patch:
        patch.setattr(install, "launch_checkpoint", interrupted)
        with pytest.raises(RuntimeError, match="lost start response"): advance_forward(manager)
    calls = len(manager.scheduler.calls)
    if cut == "AFTER":
        until = time.monotonic() + 8
        while (manager.setup_full_status(operation_id=FORWARD_OPERATION)["status"] != "COMMITTED"
               and not errors and time.monotonic() < until):
            time.sleep(.02)
        assert not errors, errors
        assert manager.setup_full_status(operation_id=FORWARD_OPERATION)["status"] == "COMMITTED"
        advance_forward(manager)
        assert manager.read()["pending"]["effects"][index]["state"] == "observed"
    else:
        assert advance_forward(manager)["status"] == "UNKNOWN"
        assert manager.read()["pending"]["effects"][index]["state"] == "intent"
    assert len(manager.scheduler.calls) == calls


@pytest.mark.parametrize("attack", ["missing-role", "wrong-attestation", "lost-commit-response"])
def test_forward_final_commit_requires_fresh_real_evidence(forward_runtime, monkeypatch, attack):
    world, tunnel, errors = forward_runtime
    manager, roots, _ = world
    prepare_forward(world, tunnel)
    drive_forward_to(manager, 9, errors)
    before = (manager.root / install.RECORD).read_bytes()
    args = {"operation_id": FORWARD_OPERATION, "expected_control_sha256": hashlib.sha256(before).hexdigest(),
            "expected_revision": manager.read()["guard"]["revision"]}
    if attack == "missing-role":
        del manager.scheduler.tasks[install.CONSOLE_TASK]
    elif attack == "wrong-attestation":
        path = roots.run_root / install.TUNNEL_RUNTIME_ATTESTATION
        value = json.loads(path.read_bytes())
        value["child_identity"]["creation_time"] += 1
        path.write_text(json.dumps(value), encoding="utf-8")
    else:
        original = install.atomic_record
        def lost(path, value, **kwargs):
            result = original(path, value, **kwargs)
            if path == manager.root / install.RECORD and value.get("setup_full_completion"):
                raise RuntimeError("lost commit response")
            return result
        with monkeypatch.context() as patch:
            patch.setattr(install, "atomic_record", lost)
            with pytest.raises(RuntimeError, match="lost commit response"):
                manager.promote_setup_writes(**args)
        committed = (manager.root / install.RECORD).read_bytes()
        assert manager.promote_setup_writes(**args)["status"] == "COMMITTED"
        assert (manager.root / install.RECORD).read_bytes() == committed
        return
    with pytest.raises(install.InstallationError, match="PRODUCTION_GENERATION_NOT_CONVERGED"):
        manager.promote_setup_writes(**args)
    assert (manager.root / install.RECORD).read_bytes() == before


def test_forward_cas_operation_root_data_and_writer_fences(tmp_path, monkeypatch):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, _ = world
    prepare_forward(world, tunnel)
    before = (manager.root / install.RECORD).read_bytes()
    for wrong_entry in (lambda: manager.resume(timeout=0),
                        lambda: manager.recover_control(expected_operation_id=FORWARD_OPERATION)):
        with pytest.raises(install.InstallationError, match="USE_ADVANCE_SETUP_FULL"):
            wrong_entry()
    with pytest.raises(install.InstallationError, match="CONTROL_DIGEST_CONFLICT"):
        manager.advance_setup_full(operation_id=FORWARD_OPERATION,
            expected_revision=manager.read()["guard"]["revision"], expected_control_sha256="0" * 64)
    with pytest.raises(install.InstallationError, match="SETUP_FORWARD_OPERATION_CONFLICT"):
        manager.advance_setup_full(operation_id="9" * 32,
            expected_revision=manager.read()["guard"]["revision"],
            expected_control_sha256=hashlib.sha256(before).hexdigest())
    with manager.locked(), manager._setup_write_exclusive(manager.read()):
        forged = manager.read()
        forged["guard"]["mode"] = "V2_WRITABLE"
        with pytest.raises(install.InstallationError):
            manager.save(forged, intent=install.WriteIntent.V2_GUARD_MODE_UPDATE,
                         expected_control_sha256=hashlib.sha256(before).hexdigest())
    assert (manager.root / install.RECORD).read_bytes() == before
    candidate_bytes = roots.candidate_store_path.read_bytes()
    roots.candidate_store_path.write_bytes(candidate_bytes + b" ")
    with pytest.raises(install.InstallationError): advance_forward(manager)
    assert (manager.root / install.RECORD).read_bytes() == before
    assert manager.scheduler.calls == []


def test_forward_prepare_cannot_overtake_inflight_receipt(tmp_path, monkeypatch):
    import threading
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, gateway = world
    entered, release = threading.Event(), threading.Event()
    original = gateway.write_loop.prepare
    def held(*args, **kwargs):
        entered.set()
        if not release.wait(5): raise RuntimeError("test wait expired")
        return original(*args, **kwargs)
    monkeypatch.setattr(gateway.write_loop, "prepare", held)
    results = []
    worker = threading.Thread(target=lambda: results.append(gateway.receipts.submit(
        receipt_for("forward-inflight"), transport="CLI")))
    worker.start()
    try:
        assert entered.wait(5)
        before = (manager.root / install.RECORD).read_bytes()
        with pytest.raises(install.InstallationError, match="FIRST_WRITE_ATTEMPT_ALREADY_BOUND"):
            prepare_forward(world, tunnel)
        assert (manager.root / install.RECORD).read_bytes() == before
    finally:
        release.set()
        worker.join(8)
    assert not worker.is_alive() and len(results) == 1
    _full_readback(roots, gateway, results[0])
    assert prepare_forward(world, tunnel)["status"] == "NO_EFFECT"


def _crash_forward_publication(control, tunnel, digest, revision):
    import os
    patch = pytest.MonkeyPatch()
    patch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    patch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    patch.setattr(install.windows, "assert_acl", lambda path, **kwargs: None)
    patch.setattr(install.windows, "boot_identity", lambda: "synthetic-boot")
    patch.setattr(install.windows, "listener_pids", lambda port: [])
    patch.setattr(install.generations, "_assert_protected_dependency_path", lambda *args: None)
    patch.setattr(install.generations, "_observe_dependency_version", lambda item: item["version"])
    patch.setattr(install.Installation, "_carrier", lambda *args: None)
    original = install.atomic_record
    def cut(path, body, **kwargs):
        result = original(path, body, **kwargs)
        if path == Path(control) / install.RECORD and (body.get("pending") or {}).get("kind") == install.SETUP_FORWARD_KIND:
            os._exit(97)
        return result
    patch.setattr(install, "atomic_record", cut)
    install.Installation(control, scheduler=ForwardScheduler()).prepare_setup_full(
        operation_id=FORWARD_OPERATION, tunnel=tunnel, expected_revision=revision,
        expected_control_sha256=digest)


def test_forward_native_crash_recovers_same_published_operation(tmp_path, monkeypatch):
    import multiprocessing
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager = world[0]
    digest = hashlib.sha256((manager.root / install.RECORD).read_bytes()).hexdigest()
    revision = manager.read()["guard"]["revision"]
    child = multiprocessing.get_context("spawn").Process(target=_crash_forward_publication,
        args=(str(manager.root), tunnel, digest, revision))
    child.start()
    child.join(15)
    assert not child.is_alive() and child.exitcode == 97
    before = (manager.root / install.RECORD).read_bytes()
    result = manager.prepare_setup_full(operation_id=FORWARD_OPERATION, tunnel=tunnel,
        expected_revision=revision, expected_control_sha256=digest)
    assert result["status"] == "NO_EFFECT"
    assert (manager.root / install.RECORD).read_bytes() == before
    assert manager.scheduler.calls == []


@pytest.mark.parametrize("attack,code", [("root", "SETUP_WRITE_ROOT_IDENTITY_CHANGED"),
                                        ("boot", "SETUP_FORWARD_BOOT_CHANGED")])
def test_forward_post_prepare_identity_drift_blocks(tmp_path, monkeypatch, attack, code):
    world, tunnel = forward_world(tmp_path, monkeypatch)
    manager, roots, _ = world
    prepare_forward(world, tunnel)
    before = (manager.root / install.RECORD).read_bytes()
    if attack == "boot":
        monkeypatch.setattr(install.windows, "boot_identity", lambda: "different-boot")
    else:
        roots.config_root.rename(roots.config_root.with_name("retained-config"))
        roots.config_root.mkdir()
    with pytest.raises(install.InstallationError, match=code): advance_forward(manager)
    assert (manager.root / install.RECORD).read_bytes() == before
    assert manager.scheduler.calls == []

@pytest.fixture
def world(tmp_path, monkeypatch):
    return new_world(tmp_path, monkeypatch)


def new_world(tmp_path, monkeypatch, *, selected_manifest="c" * 64, planned_tasks=False):
    control = tmp_path / "control"
    artifact = control / "artifacts" / ("a" * 64)
    artifact.mkdir(parents=True, exist_ok=True)
    roots = ResolvedEmhRoots.resolve(state_root=tmp_path / "state",
        install_root=artifact, resource_root=artifact)
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(control))
    initialize_setup_state(roots, project_id=PROJECT, actor_id=ACTOR,
        actor_role="OWNER", credential=secrets.token_urlsafe(32))
    selection = {"selection_id": "b"*32,
        "artifact": {"archive_sha256":"a"*64, "manifest_sha256":selected_manifest},
        "layout":"split_setup", "roots":{"install_root":str(artifact),
        "resource_root":str(artifact), "data_root":str(roots.data_root),
        "runtime_root":str(roots.run_root), "config_root":str(roots.config_root)},
        "task_name":"ISOLATED-FIRST-WRITE", "task_identity":"d"*64,
        "port":19191, "delegation_mode":"CONFIRM_ON_HIGH_IMPACT",
        "projection_restore":True, "release_order":4,
        "locator_path":str(tmp_path / "locator.json")}
    record={"version":install.VERSION,"owner_sid":"synthetic-owner",
        "current":selection,"pending":None,"release_floor":4}
    manager=install.Installation(control,scheduler=object())
    if planned_tasks:
        selection["task_identity"] = hashlib.sha256(manager._xml(selection).encode()).hexdigest()
    with manager.locked():
        manager.save(record,intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    gateway=OrchestratorGateway(root_routes=roots,
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    return manager,roots,gateway

def test_v1_genesis_reproduces_guard_refusal(world):
    manager,roots,gateway=world
    assert not roots.candidate_store_path.exists()
    result=gateway.receipts.submit(receipt_for("first-write-baseline"),transport="CLI")
    assert result["reason_code"]=="PRODUCTION_GUARD_NOT_ESTABLISHED"
    assert not roots.candidate_store_path.exists()
    assert len((roots.canonical_root/"events.jsonl").read_text().splitlines())==1


@pytest.fixture
def local_lifecycle(tmp_path, monkeypatch):
    """Synthetic OS facts; real runtime dispatcher, control writer and pipeline.

    Scheduler, ProcessHandle/SID/ACL, executable observation and the server's
    blocking run adapter are substituted. No control/admission/lock/CAS success
    result is replaced. The adapter only publishes its actual stop identity.
    """
    import os
    from console_runtime import gateway_lifecycle, mcp_server
    world, _ = forward_world(tmp_path, monkeypatch, business=False, admit=False, real_schemas=True)
    manager, roots, gateway = world
    selection = manager.read()["current"]
    live = {"alive": False, "identity": None, "stop_identity": None, "serial": 0}

    class Process:
        def __init__(self, pid):
            if not live["alive"] or live["identity"]["pid"] != pid:
                raise install.windows.ProcessNotRunning()
            self.pid = pid
            self.sid = "synthetic-owner"
            self.executable = str(roots.install_root / "pythonw.exe")

        def __enter__(self): return self
        def __exit__(self, *args): return False
        def identity(self): return copy.deepcopy(live["identity"])
        def exited(self, milliseconds=0):
            if milliseconds and install.matching_stop_request(
                    roots.run_root / "gateway-stop.request", live["stop_identity"]):
                live["alive"] = False
                manager.scheduler.tasks[selection["task_name"]].update(state=3, instances=[])
                for path in (manager.root / install.RUNTIME_RECORD,
                             roots.run_root / "gateway-stop.request", Path(selection["locator_path"])):
                    path.unlink(missing_ok=True)
            return not live["alive"]

    class Scheduler(ForwardScheduler):
        def assert_folder_boundary(self): pass
        def start(self, name, identity):
            super().start(name, identity)
            live["serial"] += 1
            live["alive"] = True
            live["identity"] = {"pid": os.getpid(), "creation_time": 1000 + live["serial"],
                "executable": str(roots.install_root / "pythonw.exe"), "owner_sid": "synthetic-owner"}
            self.tasks[name].update(actions=[{"path": live["identity"]["executable"],
                "arguments": ["selected-task"]}], instances=[{"engine_pid": os.getpid()}])
            import threading
            def dispatch():
                try:
                    install.run_selected(manager.root, selection["selection_id"])
                except BaseException as exc:
                    live.setdefault("errors", []).append(exc)
            thread = threading.Thread(target=dispatch)
            thread.start()
            live.setdefault("threads", []).append(thread)

    def serve(**kwargs):
        live["stop_identity"] = copy.deepcopy(kwargs["stop_identity"])
        Path(selection["locator_path"]).write_text(json.dumps({
            "gateway": "http://127.0.0.1:%d/mcp" % selection["port"],
            "cli_entry": str(roots.install_root / "console/emh.py")}), encoding="utf-8")
        return {"test_adapter": "SERVER_RUN_RECORDED_NOT_NATIVE"}

    scheduler = Scheduler()
    scheduler.tasks[selection["task_name"]] = {"identity": selection["task_identity"],
        "enabled": True, "state": 3, "instances": []}
    manager.scheduler = scheduler
    monkeypatch.setattr(install.windows, "Scheduler", lambda: scheduler)
    monkeypatch.setattr(install.windows, "ProcessHandle", Process)
    monkeypatch.setattr(install.windows, "ensure_cache_context", lambda **kw: None)
    monkeypatch.setattr(install.windows, "process_details", lambda pid: {"argv": ["pythonw", "selected-task"]})
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [live["identity"]["pid"]] if live["alive"] else [])
    monkeypatch.setattr(install.windows, "writer_lock_active", lambda path: live["alive"])
    monkeypatch.setattr(mcp_server, "read_discovery_locator", lambda **kw: json.loads(Path(selection["locator_path"]).read_bytes()))
    monkeypatch.setattr(gateway_lifecycle, "run", serve)
    monkeypatch.setattr(sys, "executable", str(roots.install_root / "pythonw.exe"))
    # Real V1 dispatcher emits its own incarnation before the real Setup CAS.
    scheduler.start(selection["task_name"], selection["task_identity"])
    live["threads"][-1].join(5)
    assert not live.get("errors"), live.get("errors")
    _enable(world, monkeypatch)
    return world, live


def test_setup_local_live_v1_identity_is_not_controller_child(local_lifecycle):
    world, live = local_lifecycle
    manager = world[0]
    result = manager.observe(manager.read()["current"])
    assert result["status"] == "RUNNING", result
    assert result["process"] == live["identity"]
    assert not (manager.root / install.RUNTIME_RECORD_V2).exists()
    assert not (manager.root / install.LAUNCH_INTENT).exists()


def test_setup_local_stop_restart_and_two_real_receipts(local_lifecycle, record_property):
    world, live = local_lifecycle
    manager, roots, gateway = world
    authority = copy.deepcopy(manager.read()["guard"]["local_write"])
    receipts = [gateway.receipts.submit(receipt_for("local-life-first"), transport="CLI")]
    _full_readback(roots, gateway, receipts[0])
    assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    stopped = manager.read()
    assert stopped["pending"] is None and stopped["guard"]["local_write"] == authority
    assert not live["alive"] and not manager.scheduler.observe(stopped["current"]["task_name"])["instances"]
    assert manager.request("start")["status"] == "RUNNING"
    assert live["alive"] and manager.read()["guard"]["local_write"] == authority
    receipts.append(gateway.receipts.submit(receipt_for("local-life-second"), transport="CLI"))
    _full_readback(roots, gateway, receipts[-1])
    assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    record_property("local_lifecycle_evidence", {"receipts": receipts,
        "final_control": manager.read(), "actual": ["run_selected", "Installation.save",
            "authorize_control_write", "RAW_CAS", "WriterLock", "matching_stop_request",
            "ReceiptGateway", "Source/Candidate/Canonical_full_readback"],
        "substitutions": ["OS/Scheduler/ProcessHandle/SID/ACL", "sys.executable", "server blocking adapter"]})


@pytest.mark.parametrize("evidence", ["mixed-child", "mixed-launch", "wrong-selection", "wrong-process", "missing-locator"])
def test_setup_local_runtime_identity_refuses_mixed_or_wrong(local_lifecycle, evidence):
    world, live = local_lifecycle
    manager = world[0]
    before = (manager.root / install.RECORD).read_bytes()
    if evidence in ("mixed-child", "mixed-launch"):
        path = manager.root / (install.RUNTIME_RECORD_V2 if evidence == "mixed-child" else install.LAUNCH_INTENT)
        path.write_text('{}', encoding='utf-8')
    elif evidence == "missing-locator":
        Path(manager.read()["current"]["locator_path"]).unlink()
    else:
        runtime = json.loads((manager.root / install.RUNTIME_RECORD).read_bytes())
        if evidence == "wrong-selection": runtime["selection_id"] = "9" * 32
        else: runtime["process"]["creation_time"] += 1
        install.atomic_record(manager.root / install.RUNTIME_RECORD, runtime)
    assert manager.observe(manager.read()["current"])["status"] == "OWNERSHIP_CONFLICT"
    with pytest.raises(install.InstallationError): manager.request("stop")
    assert (manager.root / install.RECORD).read_bytes() == before


@pytest.mark.parametrize("cut", ["before-control", "after-control", "after-start"])
def test_setup_local_start_response_loss_never_replays(local_lifecycle, monkeypatch, cut):
    world, live = local_lifecycle
    manager = world[0]
    assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    original = manager.save
    starts_before = len([v for v in manager.scheduler.calls if v[0] == "start"])
    def save(value, **kwargs):
        is_open = kwargs['intent'] == install.WriteIntent.V2_TRANSFER_REQUEST
        if is_open and cut == "before-control": raise RuntimeError("before-control")
        answer = original(value, **kwargs)
        if is_open and cut == "after-control": raise RuntimeError("after-control")
        return answer
    monkeypatch.setattr(manager, "save", save)
    original_start = manager.scheduler.start
    def start(*args):
        original_start(*args)
        if cut == "after-start": raise RuntimeError("after-start")
    monkeypatch.setattr(manager.scheduler, "start", start)
    with pytest.raises(RuntimeError, match=cut): manager.request("start")
    monkeypatch.setattr(manager, "save", original)
    record = manager.read()
    if cut == "before-control":
        assert record["pending"] is None
        assert len([v for v in manager.scheduler.calls if v[0] == "start"]) == starts_before
    elif cut == "after-control":
        raw = (manager.root / install.RECORD).read_bytes()
        with pytest.raises(install.InstallationError, match="SETUP_START_EFFECT_UNKNOWN_NO_REPLAY"):
            manager.resume(timeout=0, expected_operation_id=record["pending"]["id"])
        assert (manager.root / install.RECORD).read_bytes() == raw
        assert len([v for v in manager.scheduler.calls if v[0] == "start"]) == starts_before
    else:
        assert manager.resume(timeout=3, expected_operation_id=record["pending"]["id"])["status"] == "RUNNING"
        assert len([v for v in manager.scheduler.calls if v[0] == "start"]) == starts_before + 1


@pytest.mark.parametrize("fault", ["proof-bytes", "proof-missing", "root", "authority"])
def test_setup_local_source_proof_tamper_has_no_new_effect(local_lifecycle, monkeypatch, fault):
    world, live = local_lifecycle
    manager = world[0]
    original_resume = manager.resume
    monkeypatch.setattr(manager, "resume", lambda **kw: {"test_pause": True})
    manager.request("stop")
    monkeypatch.setattr(manager, "resume", original_resume)
    record = manager.read()
    proof = manager.root / "setup-lifecycle-operations" / record["pending"]["id"] / "source.json"
    if fault == "proof-missing": proof.unlink()
    else:
        value = json.loads(proof.read_bytes())
        if fault == "proof-bytes": value["nonce"] = "9" * 32
        elif fault == "root": value["control_root"]["inode"] += 1
        else:
            source = json.loads(bytes.fromhex(value["source_raw"]))
            source["guard"]["local_write"]["operation_id"] = "9" * 32
            value["source_raw"] = json.dumps(source).encode().hex()
        proof.write_text(json.dumps(value), encoding="utf-8")
    raw = (manager.root / install.RECORD).read_bytes()
    calls = list(manager.scheduler.calls)
    with pytest.raises((install.InstallationError, FileNotFoundError)):
        manager.resume(timeout=0, expected_operation_id=record["pending"]["id"])
    assert (manager.root / install.RECORD).read_bytes() == raw
    assert manager.scheduler.calls == calls


@pytest.mark.parametrize("kind", ["start", "stop"])
@pytest.mark.parametrize("missing", ["file", "operation", "parent"])
@pytest.mark.parametrize("entry", ["public", "controller"])
def test_setup_local_missing_proof_never_reclassifies_or_dispatches(
        local_lifecycle, monkeypatch, kind, missing, entry, record_property):
    world, _live = local_lifecycle
    manager = world[0]
    if kind == "start":
        assert manager.request("stop")["status"] == "INSTALLED_STOPPED"
    original_resume = manager.resume
    monkeypatch.setattr(manager, "resume", lambda **kw: {"test_pause": True})
    manager.request(kind)
    monkeypatch.setattr(manager, "resume", original_resume)
    record = manager.read()
    operation = record["pending"]["id"]
    parent = manager.root / "setup-lifecycle-operations"
    path = {"file": parent / operation / "source.json",
            "operation": parent / operation, "parent": parent}[missing]
    path.rename(manager.root / ("retained-" + missing))
    raw = (manager.root / install.RECORD).read_bytes()
    calls = list(manager.scheduler.calls)
    with pytest.raises(install.InstallationError, match="SETUP_LIFECYCLE_SOURCE_PROOF_MISSING"):
        resume = manager.resume if entry == "public" else manager._resume_v2
        resume(timeout=0, expected_operation_id=operation)
    assert (manager.root / install.RECORD).read_bytes() == raw
    assert manager.scheduler.calls == calls
    record_property("missing_proof", {"kind": kind, "missing": missing, "entry": entry,
        "operation_id": operation, "control_sha256": hashlib.sha256(raw).hexdigest(),
        "no_control_change": True, "no_scheduler_effect": True,
        "models": ["fixture OS/Scheduler/ProcessHandle and blocking server"]})


def test_setup_local_transition_and_writer_cannot_forge_authority(local_lifecycle):
    from console_runtime import rollout_finalization
    world, live = local_lifecycle
    manager = world[0]
    original = manager.read()
    forged = copy.deepcopy(original)
    forged["guard"]["revision"] += 1
    forged["guard"]["local_write"]["operation_id"] = "9" * 32
    raw = (manager.root / install.RECORD).read_bytes()
    with rollout_finalization.lifetime(manager), manager.locked(), manager._setup_write_exclusive(original):
        with pytest.raises(install.InstallationError):
            manager.save(forged, intent=install.WriteIntent.V2_TRANSFER_RESUME,
                         expected_control_sha256=hashlib.sha256(raw).hexdigest())
    assert (manager.root / install.RECORD).read_bytes() == raw


def test_setup_local_proof_parent_alias_refuses_before_directory_creation(local_lifecycle, monkeypatch, tmp_path):
    from contextlib import contextmanager
    world, _live = local_lifecycle
    manager = world[0]
    outside_control = tmp_path / "owned-but-outside-control"
    outside_control.mkdir()
    parent = manager.root / "setup-lifecycle-operations"
    parent.symlink_to(outside_control, target_is_directory=True)
    @contextmanager
    def reject_reparse(path):
        path = Path(path)
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise install.InstallationError("REPARSE_POINT_NOT_ALLOWED")
        yield
    # Explicit OS reparse guard model, denying aliases rather than replacing
    # any product authorization/writer result with success.
    monkeypatch.setattr(install.windows, "path_guard", reject_reparse)
    raw = (manager.root / install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError, match="REPARSE_POINT_NOT_ALLOWED"):
        manager.request("stop")
    assert list(outside_control.iterdir()) == []
    assert (manager.root / install.RECORD).read_bytes() == raw


def test_setup_full_lifecycle_boundary_counterexample(world, monkeypatch):
    """A preserved counterexample, not successful FULL reachability."""
    manager, roots, gateway = world
    _enable(world, monkeypatch)
    for n in range(2):
        _full_readback(roots, gateway, gateway.receipts.submit(
            receipt_for("lifecycle-boundary-" + str(n)), transport="CLI"))
    before = (manager.root / install.RECORD).read_bytes()
    selected = manager.read()["current"]
    with pytest.raises(install.InstallationError, match="SETUP_LIFECYCLE_ACTION_NOT_SUPPORTED"):
        manager.request("uninstall")
    assert (manager.root / install.RECORD).read_bytes() == before
    with pytest.raises(install.InstallationError, match="EXPECTED_V1_BINDING_CONFLICT"):
        manager.prepare_v2_rollout(operation_id="f"*32,
            expected_v1_sha256=hashlib.sha256(before).hexdigest(),
            expected_selection_id=selected["selection_id"],
            old_artifact=selected["artifact"], controller_artifact=selected["artifact"],
            application_artifact=selected["artifact"],
            production={"role":"production", **install.production_binding(selected)},
            source_root=str(ROOT), execution_card="isolated-boundary", tunnel={})
    assert (manager.root / install.RECORD).read_bytes() == before
    physical = install.first_write_token(roots.candidate_store_path)["physical_class"]
    assert physical != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"

def _enable(world, monkeypatch):
    manager,roots,gateway=world
    # Only protected artifact/OS launch identity is substituted, not admission,
    # locks, control writer, Candidate, Gateway or Canonical implementation.
    monkeypatch.setattr(install.Installation, "_carrier", lambda self, selected: None)
    monkeypatch.setattr(install.Installation, "_require_setup_ingress",
                        lambda self, record, **kwargs: None)
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    result=manager.initialize_setup_writes(project_id=PROJECT,
        operation_id="e"*32, expected_control_sha256=digest)
    assert result["status"]=="SETUP_WRITES_READY"
    assert not roots.candidate_store_path.exists()
    return digest

def _full_readback(roots,gateway,result):
    assert result["ingestion_status"]=="ACCEPTED", result
    from console_runtime.candidate_store import CandidateStore
    from runtime.engine import JournalEngine
    c=CandidateStore(roots.candidate_store_path,read_only=True).get(result["candidate_id"])
    source=roots.canonical_root/"ingestion"/"evidence"/c["review_packet"]["source_content_hash"]/"source.bin"
    raw=source.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==c["review_packet"]["source_content_hash"]
    src=json.loads(raw)
    claim=gateway.receipts._claim(src,{"status":"NOT_APPLICABLE"})
    engine=JournalEngine(str(roots.canonical_root))
    try:
        engine.open(read_only=True)
        memory=engine.state.get(c["canonical_refs"]["memory_id"])[1]
        assert claim==c["claim"]==memory["claim"]
    finally:
        engine.close()
    return c

def test_setup_first_and_second_different_receipt(world,monkeypatch):
    manager,roots,gateway=world
    digest=_enable(world,monkeypatch)
    for i in range(2):
        result=gateway.receipts.submit(receipt_for("setup-write-"+str(i)),transport="CLI")
        _full_readback(roots,gateway,result)
    before=(manager.root/install.RECORD).read_bytes()
    duplicate=manager.initialize_setup_writes(project_id=PROJECT,
        operation_id="e"*32,expected_control_sha256=digest)
    assert not duplicate["written"]
    assert (manager.root/install.RECORD).read_bytes()==before


def _crash_after_control_publication(root,digest):
    import os
    install.windows.path_guard=lambda path:nullcontext()
    install.windows.current_sid=lambda:"synthetic-owner"
    install.Installation._carrier=lambda self,s:None
    original=install.atomic_record
    def cut(path,body,**kw):
        original(path,body,**kw)
        os._exit(97)
    install.atomic_record=cut
    install.Installation(root,scheduler=object()).initialize_setup_writes(
        project_id=PROJECT,operation_id="e"*32,expected_control_sha256=digest)

def test_real_process_crash_after_control_commit(world,monkeypatch):
    import multiprocessing
    manager,roots,_=world
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    process=multiprocessing.get_context("spawn").Process(
        target=_crash_after_control_publication,args=(str(manager.root),digest))
    process.start()
    process.join(15)
    assert not process.is_alive() and process.exitcode==97
    record=manager.read()
    assert record["guard"]["local_write"]["operation_id"]=="e"*32
    before=(manager.root/install.RECORD).read_bytes()
    monkeypatch.setattr(install.Installation,"_carrier",lambda self,s:None)
    assert manager.initialize_setup_writes(project_id=PROJECT,operation_id="e"*32,
        expected_control_sha256=digest)["written"] is False
    assert (manager.root/install.RECORD).read_bytes()==before
    assert not roots.candidate_store_path.exists()

def test_old_guard_reader_refuses_new_authority(world,monkeypatch):
    import ast
    import subprocess
    manager,_,_=world
    _enable(world,monkeypatch)
    # Immutable pre-setup source; HEAD also contains setup after the first commit.
    source=subprocess.run(["git","show","a7b8a0d:console/console_runtime/installation.py"],
        cwd=ROOT,check=True,stdout=subprocess.PIPE).stdout.decode("utf-8")
    function=next(n for n in ast.parse(source).body
                  if isinstance(n,ast.FunctionDef) and n.name=="validate_guard")
    namespace=dict(vars(install))
    exec(compile(ast.Module(body=[function],type_ignores=[]),"<original-guard>","exec"),namespace)
    with pytest.raises(install.InstallationError,match="CONTROL_GUARD_INVALID"):
        namespace["validate_guard"](manager.read())

def test_full_promotion_keeps_original_live_role_gate(world,monkeypatch,tmp_path):
    from test_cli_generation_admission import _host_contract
    manager,_,_=world
    _enable(world,monkeypatch)
    record=manager.read()
    selection=record["current"]
    full=_host_contract(tmp_path/"full")
    full["selected_manifest_sha256"]=selection["artifact"]["manifest_sha256"]
    full["external_ingress"]["accepted_runtime_manifest_sha256"]=selection["artifact"]["manifest_sha256"]
    full["controller_artifact"]=copy.deepcopy(selection["artifact"])
    full["tasks"]["gateway"]={"name":selection["task_name"],"identity":selection["task_identity"]}
    before=(manager.root/install.RECORD).read_bytes()
    digest=hashlib.sha256(before).hexdigest()
    # Actual full observation cannot find the synthetic three-role deployment.
    with pytest.raises(install.InstallationError,match="SETUP_FORWARD_OPERATION_REQUIRED"):
        manager.promote_setup_writes(host_contract=full,expected_control_sha256=digest)
    assert (manager.root/install.RECORD).read_bytes()==before
    # Transition policy unit check only; not a claim of live FULL deployment.
    monkeypatch.setattr(install.Installation,"production_generation_status",
        lambda self,proposed:{"status":"CONVERGED"})
    with pytest.raises(install.InstallationError,match="SETUP_FORWARD_OPERATION_REQUIRED"):
        manager.promote_setup_writes(host_contract=full,expected_control_sha256=digest)
    assert (manager.root/install.RECORD).read_bytes()==before


def test_concurrent_first_candidate_creation_uses_real_lock(world,monkeypatch):
    import threading
    from console_runtime.candidate_store import CandidateStore
    manager,roots,_=world
    _enable(world,monkeypatch)
    barrier=threading.Barrier(2)
    original=CandidateStore._acquire_process_lock
    def rendezvous(self):
        barrier.wait(5)
        return original(self)
    monkeypatch.setattr(CandidateStore,"_acquire_process_lock",rendezvous)
    results,errors=[],[]
    def append(index):
        try:
            results.append(CandidateStore(roots.candidate_store_path).create(
                candidate_type="RUNTIME_OBSERVATION",project_id=PROJECT,
                room_id=manager.read()["guard"]["local_write"]["initial_state"]["room_id"],
                claim="concurrent synthetic "+str(index),claim_domain="INTERPRETATION",
                evidence={"source":"synthetic"},intake_source={"source_store":"fixture"}))
        except Exception as exc:
            errors.append(exc)
    threads=[threading.Thread(target=append,args=(i,)) for i in range(2)]
    for t in threads:t.start()
    for t in threads:t.join(15)
    assert not errors and all(not t.is_alive() for t in threads)
    assert len({r["candidate_id"] for r in results})==2
    store=CandidateStore(roots.candidate_store_path,read_only=True)
    assert len(store.all())==2 and not store._read_state()[4]

def test_control_change_between_admission_and_store_lock_denies(world,monkeypatch):
    from console_runtime.candidate_store import CandidateStore,CandidateStoreReadOnlyError
    manager,roots,_=world
    _enable(world,monkeypatch)
    original=CandidateStore._acquire_process_lock
    def drift(self):
        lock=original(self)
        record=manager.read()
        record["guard"]["revision"]+=1
        (manager.root/install.RECORD).write_text(json.dumps(record),encoding="utf-8")
        return lock
    monkeypatch.setattr(CandidateStore,"_acquire_process_lock",drift)
    with pytest.raises(CandidateStoreReadOnlyError,match="PRODUCTION_CONTROL_CHANGED"):
        CandidateStore(roots.candidate_store_path).create(
            candidate_type="RUNTIME_OBSERVATION",project_id=PROJECT,room_id="room:fixture",
            claim="synthetic",claim_domain="INTERPRETATION",
            evidence={"source":"fixture"},intake_source={"source_store":"fixture"})
    assert not roots.candidate_store_path.exists()

def test_selected_candidate_hardlink_is_refused(world,monkeypatch,tmp_path):
    import os
    manager,roots,gateway=world
    _enable(world,monkeypatch)
    _full_readback(roots,gateway,gateway.receipts.submit(receipt_for("before-link"),transport="CLI"))
    os.link(roots.candidate_store_path,tmp_path/"candidate-alias")
    with pytest.raises(install.InstallationError,match="SETUP_WRITE_FILE_ALIAS_REJECTED"):
        install.candidate_mutation_context(roots.candidate_store_path)



def test_setup_product_new_instance_enters_same_authority(world,monkeypatch,tmp_path):
    from console_runtime.setup import orchestrate_setup_product
    manager,oldroots,_=world
    record=manager.read()
    roots=ResolvedEmhRoots.resolve(state_root=tmp_path/"new-state",
        install_root=oldroots.install_root,resource_root=oldroots.resource_root)
    record["current"]["roots"].update(data_root=str(roots.data_root),
        config_root=str(roots.config_root),runtime_root=str(roots.run_root))
    # Synthetic selected installation; Setup below creates all new state through
    # its real production initialization path, not a copied Canonical fixture.
    (manager.root/install.RECORD).write_text(json.dumps(record),encoding="utf-8")
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    monkeypatch.setattr(install.Installation,"_carrier",lambda self,s:None)
    monkeypatch.setattr(install.Installation,"_require_setup_ingress",lambda self,r,**kw:None)
    result=orchestrate_setup_product(roots,project_id=PROJECT,actor_id=ACTOR,
        actor_role="OWNER",credential=secrets.token_urlsafe(32),
        installation_control_root=manager.root,
        write_admission={"operation_id":"e"*32,"expected_control_sha256":digest},
        _gateway_probe=lambda r:{"startability_verified":True})
    assert result["state_before"]=="ABSENT"
    assert result["write_admission"]["status"]=="SETUP_WRITES_READY"
    gateway=OrchestratorGateway(root_routes=roots,delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    for i in range(2):
        _full_readback(roots,gateway,gateway.receipts.submit(
            receipt_for("new-instance-"+str(i)),transport="CLI"))




@pytest.mark.parametrize("transport", ["CLI", "MCP"])
def test_shared_gateway_first_two_and_lost_response_readback(world,monkeypatch,transport):
    manager,roots,gateway=world
    _enable(world,monkeypatch)
    first=gateway.receipts.submit(receipt_for("lost-response"),transport=transport,
        transport_actor=ACTOR if transport=="MCP" else None)
    # Consumer response loss: resolve the exact durable result without resubmit.
    c=_full_readback(roots,gateway,first)
    found=gateway.write_loop.store.by_receipt_id(first["receipt_id"])
    assert len(found)==1 and found[0]["candidate_id"]==c["candidate_id"]
    second=gateway.receipts.submit(receipt_for("after-readback"),transport=transport,
        transport_actor=ACTOR if transport=="MCP" else None)
    assert second["receipt_id"]!=first["receipt_id"]
    _full_readback(roots,gateway,second)

@pytest.mark.parametrize("fault", ["digest", "project", "business", "unknown", "journal"])
def test_initialization_refuses_conflicting_current_state(world,monkeypatch,fault):
    manager,roots,gateway=world
    monkeypatch.setattr(install.Installation,"_carrier",lambda self,s:None)
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    if fault=="business":
        roots.candidate_store_path.parent.mkdir(parents=True,exist_ok=True)
        roots.candidate_store_path.write_bytes(b"")
    elif fault=="unknown":
        (roots.state_root/"unexpected").write_bytes(b"unknown")
    elif fault=="journal":
        with (roots.canonical_root/"events.jsonl").open("ab") as handle:
            handle.write(b"broken\n")
    before=(manager.root/install.RECORD).read_bytes()
    with pytest.raises(install.InstallationError):
        manager.initialize_setup_writes(project_id="project:wrong" if fault=="project" else PROJECT,
            operation_id="e"*32,expected_control_sha256="0"*64 if fault=="digest" else digest)
    assert (manager.root/install.RECORD).read_bytes()==before

@pytest.mark.parametrize("fault", ["missing_candidates", "partial", "corrupt", "selection", "root", "genesis"])
def test_later_damage_refused_without_repair(world,monkeypatch,fault):
    manager,roots,gateway=world
    _enable(world,monkeypatch)
    _full_readback(roots,gateway,gateway.receipts.submit(receipt_for("before-damage"),transport="CLI"))
    if fault=="missing_candidates":
        roots.candidate_store_path.unlink()
    elif fault in ("partial","corrupt"):
        with roots.candidate_store_path.open("ab") as handle:
            handle.write(b'{' if fault=="partial" else b'{}\n')
    elif fault=="selection":
        record=manager.read()
        record["current"]["selection_id"]="f"*32
        (manager.root/install.RECORD).write_text(json.dumps(record),encoding="utf-8")
    elif fault=="genesis":
        record=manager.read()
        record["guard"]["local_write"]["initial_state"]["genesis_event_digest"]="f"*64
        (manager.root/install.RECORD).write_text(json.dumps(record),encoding="utf-8")
    else:
        original=roots.config_root.with_name("config-original")
        roots.config_root.rename(original)
        import shutil
        shutil.copytree(original,roots.config_root)
    candidate_bytes=roots.candidate_store_path.read_bytes() if roots.candidate_store_path.exists() else None
    control_bytes=(manager.root/install.RECORD).read_bytes()
    journal_bytes=(roots.canonical_root/"events.jsonl").read_bytes()
    with pytest.raises(Exception):
        install.candidate_mutation_context(roots.candidate_store_path)
    assert (roots.candidate_store_path.read_bytes() if roots.candidate_store_path.exists() else None)==candidate_bytes
    assert (manager.root/install.RECORD).read_bytes()==control_bytes
    assert (roots.canonical_root/"events.jsonl").read_bytes()==journal_bytes

def test_control_response_loss_resolved_by_same_operation(world,monkeypatch):
    manager,roots,gateway=world
    monkeypatch.setattr(install.Installation,"_carrier",lambda self,s:None)
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    original=install.atomic_record
    def lost(path,body,**kw):
        original(path,body,**kw)
        raise OSError("synthetic post-publication response loss")
    monkeypatch.setattr(install,"atomic_record",lost)
    with pytest.raises(OSError):
        manager.initialize_setup_writes(project_id=PROJECT,operation_id="e"*32,
                                       expected_control_sha256=digest)
    assert manager.read()["guard"]["local_write"]["operation_id"]=="e"*32
    before=(manager.root/install.RECORD).read_bytes()
    # No atomic writer is called: it would raise again.
    result=manager.initialize_setup_writes(project_id=PROJECT,operation_id="e"*32,
                                          expected_control_sha256=digest)
    assert not result["written"] and (manager.root/install.RECORD).read_bytes()==before

def test_concurrent_initializers_share_real_control_lock(world,monkeypatch):
    import threading
    from runtime.writer_lock import WriterAlreadyActiveError
    manager,roots,_=world
    monkeypatch.setattr(install.Installation,"_carrier",lambda self,s:None)
    digest=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest()
    barrier=threading.Barrier(2)
    results=[]
    def work():
        barrier.wait(5)
        try:
            results.append(manager.initialize_setup_writes(project_id=PROJECT,
                operation_id="e"*32,expected_control_sha256=digest))
        except WriterAlreadyActiveError:
            results.append("LOCK_BUSY")
    threads=[threading.Thread(target=work) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join(10)
    assert all(not t.is_alive() for t in threads)
    assert sum(isinstance(r,dict) and r["written"] for r in results)==1
    assert len(results)==2 and not roots.candidate_store_path.exists()
    assert manager.initialize_setup_writes(project_id=PROJECT,operation_id="e"*32,
        expected_control_sha256=digest)["written"] is False

@pytest.mark.parametrize("fault", ["root","executable","module","launcher"])
def test_setup_ingress_rejects_unselected_carriers(world,fault):
    manager,roots,_=world
    values=dict(carrier_root=roots.install_root,executable=roots.install_root/"python.exe",
        launcher=roots.install_root/"console/emh.py",
        module_origins={n:roots.install_root/n for n in install.generations.LOCAL_CLI_MODULES},
        require_cli_launcher=True)
    manager._require_setup_ingress(manager.read(),**values)
    if fault=="root":values["carrier_root"]=roots.state_root
    elif fault=="executable":values["executable"]=sys.executable
    elif fault=="module":values["module_origins"]={}
    else:values["launcher"]=roots.state_root/"emh.py"
    with pytest.raises(install.InstallationError,match="SETUP_WRITE_CARRIER_MISMATCH"):
        manager._require_setup_ingress(manager.read(),**values)

def test_sealed_authority_cannot_be_minted_by_legacy_intent(world,monkeypatch):
    manager,roots,_=world
    old=manager.read()
    _enable(world,monkeypatch)
    new=manager.read()
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(install.WriteIntent.V1_TO_V2_GUARD_ESTABLISH,old,new)
    with pytest.raises(install.InstallationError):
        install.authorize_control_write("V1_SETUP_WRITE_ESTABLISH",old,new)
    with manager.locked(),pytest.raises(install.InstallationError,match="SETUP_WRITE_LOCKS_REQUIRED"):
        manager.save(new,intent=install.WriteIntent.V1_SETUP_WRITE_ESTABLISH,
                     expected_control_sha256=hashlib.sha256((manager.root/install.RECORD).read_bytes()).hexdigest())
