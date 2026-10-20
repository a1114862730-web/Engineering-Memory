"""Version-bound launcher observation. Native processes/Tasks/ACL are disclosed models.

Manifest parsing, full closure bytes, fixed-member parsing and argv predicates
are real. No live installation, service, process or business root is consulted.
"""
import copy
import hashlib
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]
from console_runtime import installation as i

# Exact static data from frozen e821 installation.py SHA9e13e724...85125.
# Never execute/import that historical module.
OLD_ENTRY = "\nimport json, os, sys\nfrom pathlib import Path\nfrom console_runtime import mcp_server, installation, candidate_store\nfrom console_runtime.paths import ResolvedEmhRoots\np = json.loads(sys.argv[1])\nroot = Path(p[\"roots\"][\"install_root\"])\nfor module in (mcp_server, installation, candidate_store):\n    if not Path(module.__file__).resolve().is_relative_to(root.resolve()):\n        raise RuntimeError(\"APPLICATION_MODULE_ORIGIN_MISMATCH\")\nruntime = installation.read_record(Path(p[\"control_root\"]) / \"incarnation.json\")\nif not runtime or runtime[\"selection_id\"] != p[\"selection_id\"] or runtime[\"incarnation\"] != p[\"incarnation\"]:\n    raise RuntimeError(\"STOP_IDENTITY_UNAVAILABLE\")\nwith installation.windows.ProcessHandle(os.getpid()) as handle:\n    if runtime[\"process\"] != handle.identity():\n        raise RuntimeError(\"STOP_IDENTITY_UNAVAILABLE\")\nidentity = dict(runtime, control_root=p[\"control_root\"])\nroutes = None\nif p[\"layout\"] == \"split_setup\":\n    r = p[\"roots\"]\n    routes = ResolvedEmhRoots.resolve(state_root=Path(r[\"runtime_root\"]).parent,\n        install_root=r[\"install_root\"], resource_root=r[\"resource_root\"],\n        data_root=r[\"data_root\"], config_root=r[\"config_root\"], run_root=r[\"runtime_root\"])\nmcp_server.main(p[\"arguments\"], root_routes=routes, stop_identity=identity,\n                locator_path=Path(p[\"locator_path\"]))\n"
OLD_ENTRY_SHA256 = "5b4e0c35e1f90b22795e476e2c79e7382b1b2aa8c751a243ec3d477b24054995"


def producer_tree(root, entry, label):
    root.mkdir(parents=True)
    data = {
        "python.exe": b"synthetic interpreter, never executed",
        "pythonw.exe": b"synthetic GUI interpreter, never executed",
        "console/emh.py": b"# synthetic CLI, never executed\n",
        "console/console_runtime/gateway_lifecycle.py": b"# fixture\n",
        "console/console_runtime/installation.py":
            ("CHILD_ENTRY = " + repr(entry) +
             "\nraise RuntimeError('HISTORICAL_MODULE_MUST_NOT_EXECUTE')\n").encode(),
    }
    for name, raw in data.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return publish_tree(root, label)


def publish_tree(root, label):
    files = [{"path": p.relative_to(root).as_posix(), "size": p.stat().st_size,
              "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
             for p in sorted(root.rglob("*")) if p.is_file() and p.name != "runtime-manifest.json"]
    apps = [r for r in files if r["path"].endswith(".py")]
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
                "files": files, "application_paths": [r["path"] for r in apps],
                "application_identity": i.artifacts.application_identity(apps)}
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (root / "runtime-manifest.json").write_bytes(raw)
    return {"archive_sha256": hashlib.sha256(label.encode()).hexdigest(),
            "manifest_sha256": hashlib.sha256(raw).hexdigest()}


@pytest.fixture
def launcher_world(tmp_path, monkeypatch, record_property):
    base = tmp_path / "w"
    control = base / "c"
    control.mkdir(parents=True)
    owner_sid = "LC20-SYNTHETIC-OWNER"
    monkeypatch.setattr(i.windows, "current_sid", lambda: owner_sid)
    # Only Windows ancestry ACL/Task/process providers are modeled.
    # Actual closure/member hashes and the dependency-file read pin stay real.
    def owned(path, *args, **kwargs):
        value = Path(path).resolve()
        if not (value.is_relative_to(base.resolve()) or base.resolve().is_relative_to(value)):
            raise RuntimeError("LC20_HOST_PATH_CONSULTED")
    monkeypatch.setattr(i.windows, "assert_acl", owned)
    monkeypatch.setattr(i.windows, "path_guard",
                        lambda path: (owned(path), nullcontext())[1])
    monkeypatch.setattr(i, "default_control_root", lambda: (_ for _ in ()).throw(
        RuntimeError("LC20_DEFAULT_CONTROL_ROOT_CONSULTED")))
    data = base / "d"
    run = data / "console/run"
    run.mkdir(parents=True)

    def world(entry=OLD_ENTRY, application_entry=None):
        controller_root = control / "artifacts" / hashlib.sha256(b"controller-fixture").hexdigest()
        controller_artifact = producer_tree(controller_root, entry, "controller-fixture")
        app_root = controller_root
        app_artifact = controller_artifact
        if application_entry is not None:
            app_root = control / "artifacts" / hashlib.sha256(b"application-fixture").hexdigest()
            app_artifact = producer_tree(app_root, application_entry, "application-fixture")
        def selection(root, artifact):
            return {"selection_id": "b" * 32, "artifact": artifact, "layout": "legacy",
                "roots": {"install_root": str(root), "resource_root": str(root),
                          "data_root": str(data), "runtime_root": str(run), "config_root": str(run)},
                "task_name": "LC20-SYNTHETIC-GATEWAY", "task_identity": "d" * 64,
                "port": 19321, "delegation_mode": "MANUAL", "projection_restore": False,
                "release_order": 1, "locator_path": str(base / "locator.json")}
        controller = selection(controller_root, controller_artifact)
        app = selection(app_root, app_artifact)
        record = {"version": i.VERSION_V2, "owner_sid": owner_sid, "current": app,
                  "pending": None, "release_floor": 1,
                  "guard": {"controller": controller, "production": i.production_binding(app),
                            "mode": "V2_WRITABLE", "revision": 1, "operation": None}}
        owner = {"pid": 101, "creation_time": 1001,
                 "executable": str(controller_root / "pythonw.exe"), "owner_sid": owner_sid}
        child = {"pid": 102, "creation_time": 1002,
                 "executable": str(app_root / "pythonw.exe"), "owner_sid": owner_sid}
        incarnation = "e" * 32
        actual = i.child_launch_spec(app, control, incarnation)
        actual[4] = entry
        controller_argv = i.controller_launch_spec(controller, control)
        runtime = {"version": i.VERSION_V2, "controller": owner, "application": child,
            "incarnation": incarnation, "control_root": str(control), "selection_id": app["selection_id"],
            "launch_control_revision": 1, "controller_artifact": controller_artifact,
            "application_artifact": app_artifact}
        intent = {"operation_id": "f" * 32, "selection_id": app["selection_id"],
            "application_artifact": app_artifact, "launch_incarnation": incarnation,
            "expected_child_spec": copy.deepcopy(actual), "controller_identity": owner,
            "control_revision": 1, "status": "LAUNCH_COMPLETE"}
        legacy = {"version": i.VERSION, "selection_id": app["selection_id"],
                  "incarnation": incarnation, "process": child}
        task = {"identity": controller["task_identity"], "enabled": True, "state": 4,
                "instances": [{"engine_pid": 101}],
                "actions": [{"path": controller_argv[0], "arguments": controller_argv[1:]}]}
        processes = {101: copy.deepcopy(owner), 102: copy.deepcopy(child)}
        listeners = [102]
        parents = {101: 99, 102: 101}
        class Process:
            def __init__(self, pid):
                self.pid = pid
                if pid not in processes:
                    raise i.windows.ProcessNotRunning()
                self.sid = processes[pid]["owner_sid"]
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def identity(self): return copy.deepcopy(processes[self.pid])
            def exited(self): return False
        monkeypatch.setattr(i.windows, "ProcessHandle", Process)
        monkeypatch.setattr(i.windows, "listener_pids", lambda port: list(listeners))
        monkeypatch.setattr(i.windows, "process_details", lambda pid: {
            "parent_pid": parents[pid],
            "argv": copy.deepcopy(controller_argv if pid == 101 else actual)})
        scheduler = SimpleNamespace(observe=lambda name: copy.deepcopy(task))
        manager = i.Installation(control, scheduler=scheduler)
        def save_inputs():
            for name, value in [(i.RECORD, record), (i.RUNTIME_RECORD_V2, runtime),
                                (i.LAUNCH_INTENT, intent), (i.RUNTIME_RECORD, legacy)]:
                (control / name).write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        save_inputs()
        assert manager.read() == record
        record_property("LC20_layers", {
            "source_module": i.__file__, "source_sha256": hashlib.sha256(Path(i.__file__).read_bytes()).hexdigest(),
            "real": ["Installation.read", "observe_controller_child", "validate_guard",
                     "artifact manifest/member bytes", "full argv comparison"],
            "substitutions": ["Windows ancestry ACL", "Task and ProcessHandle/WMI/listener inputs",
                              "synthetic interpreter files never executed"],
            "native_lifecycle_acceptance": False,
            "legacy_template_sha256": hashlib.sha256(OLD_ENTRY.encode()).hexdigest()})
        return SimpleNamespace(manager=manager, record=record, runtime=runtime, intent=intent,
            legacy=legacy, task=task, processes=processes, listeners=listeners, parents=parents,
            actual=actual, controller_root=controller_root, app_root=app_root,
            save_inputs=save_inputs, control=control)
    return world


def observe(w):
    return i.observe_controller_child(w.manager, copy.deepcopy(w.record))


def test_source_e821_launcher_template_is_observed_by_new_version(launcher_world):
    assert hashlib.sha256(OLD_ENTRY.encode()).hexdigest() == OLD_ENTRY_SHA256
    w = launcher_world()
    before = {p.name: p.read_bytes() for p in w.control.iterdir() if p.is_file()}
    assert observe(w)["status"] == "RUNNING"
    assert before == {p.name: p.read_bytes() for p in w.control.iterdir() if p.is_file()}


@pytest.mark.parametrize("entry", [i.CHILD_ENTRY,
    i.CHILD_ENTRY.replace("from pathlib import Path", "from pathlib import Path\n# synthetic successor")],
    ids=["same_version", "synthetic_successor"])
def test_same_and_explicit_synthetic_successor_producers(launcher_world, entry):
    assert observe(launcher_world(entry))["status"] == "RUNNING"


def test_controller_produces_launch_spec_when_application_artifact_differs(launcher_world):
    w = launcher_world(OLD_ENTRY, i.CHILD_ENTRY)
    assert w.record["guard"]["controller"]["artifact"] != w.record["current"]["artifact"]
    assert observe(w)["status"] == "RUNNING"


@pytest.mark.parametrize("attack", [
    "joint_template", "joint_payload", "actual_payload", "actual_executable", "selection",
    "incarnation", "birth", "parent", "sid", "task_identity", "task_engine", "listener",
    "legacy_runtime", "runtime_controller_artifact", "runtime_application_artifact"])
def test_forged_or_mismatched_ownership_never_reports_running(launcher_world, attack):
    w = launcher_world(i.CHILD_ENTRY)
    if attack == "joint_template":
        w.actual[4] += "\n# forged even when stored intent agrees"
        w.intent["expected_child_spec"] = copy.deepcopy(w.actual)
    elif attack == "joint_payload":
        w.actual[5] += " "
        w.intent["expected_child_spec"] = copy.deepcopy(w.actual)
    elif attack == "actual_payload": w.actual[5] += " "
    elif attack == "actual_executable": w.actual[0] = str(w.app_root / "foreign.exe")
    elif attack == "selection": w.runtime["selection_id"] = "a" * 32
    elif attack == "incarnation": w.runtime["incarnation"] = "a" * 32
    elif attack == "birth": w.processes[102]["creation_time"] += 1
    elif attack == "parent": w.parents[102] = 999
    elif attack == "sid": w.processes[102]["owner_sid"] = "foreign"
    elif attack == "task_identity": w.task["identity"] = "0" * 64
    elif attack == "task_engine": w.task["instances"][0]["engine_pid"] = 999
    elif attack == "listener": w.listeners[:] = [999]
    elif attack == "legacy_runtime": w.legacy["process"] = dict(w.processes[102], creation_time=999)
    elif attack == "runtime_controller_artifact": w.runtime["controller_artifact"] = dict(w.runtime["controller_artifact"], archive_sha256="0" * 64)
    else: w.runtime["application_artifact"] = dict(w.runtime["application_artifact"], archive_sha256="0" * 64)
    w.save_inputs()
    before = (w.control / i.RECORD).read_bytes()
    assert observe(w)["status"] != "RUNNING"
    assert (w.control / i.RECORD).read_bytes() == before


@pytest.mark.parametrize("attack", ["member_drift", "missing_member", "manifest_drift", "missing_manifest"])
def test_producer_closure_must_be_proven(launcher_world, attack):
    w = launcher_world(i.CHILD_ENTRY)
    member = w.controller_root / "console/console_runtime/installation.py"
    manifest = w.controller_root / "runtime-manifest.json"
    if attack == "member_drift": member.write_bytes(member.read_bytes() + b"\n# drift")
    elif attack == "missing_member": member.unlink()
    elif attack == "manifest_drift": manifest.write_bytes(manifest.read_bytes() + b" ")
    else: manifest.unlink()
    try:
        result = observe(w)
    except (i.InstallationError, i.artifacts.ArtifactVerificationError, OSError):
        return
    assert result["status"] != "RUNNING"


@pytest.mark.parametrize("body", [
    "CHILD_ENTRY = make_entry()\n",
    "CHILD_ENTRY = 'first'\nCHILD_ENTRY = 'second'\n",
    "CHILD_ENTRY: str = 'annotated'\n",
    "CHILD_ENTRY = 'first'\nCHILD_ENTRY += 'second'\n",
    "CHILD_ENTRY = 'first'\ndel CHILD_ENTRY\n",
    "CHILD_ENTRY = 'first'\nimport os as CHILD_ENTRY\n",
    "CHILD_ENTRY = 'first'\ndef CHILD_ENTRY(): pass\n",
    "CHILD_ENTRY = 'first'\ndef rebind():\n CHILD_ENTRY = 'second'\n",
    "OTHER_ENTRY = 'not the fixed name'\n",
    "CHILD_ENTRY = 7\n",
    "CHILD_ENTRY = ''\n",
    "CHILD_ENTRY = OTHER_ENTRY = 'ambiguous binding'\n",
    "CHILD_ENTRY = " + repr("x" * (16 * 1024 + 1)) + "\n",
    "CHILD_ENTRY = '\\ud800'\n",
    "#" + "x" * (2 * 1024 * 1024) + "\nCHILD_ENTRY = 'oversized source'\n",
], ids=["dynamic", "duplicate", "annotation", "augmented", "deleted", "import_shadow",
        "function_shadow", "nested_rebind", "missing", "non_string", "empty", "multiple_targets", "large_template",
        "invalid_unicode", "large_source"])
def test_template_is_one_bounded_static_string(launcher_world, body):
    w = launcher_world(i.CHILD_ENTRY)
    (w.controller_root / "console/console_runtime/installation.py").write_bytes(body.encode())
    artifact = publish_tree(w.controller_root, "controller-fixture")
    w.record["guard"]["controller"]["artifact"].update(artifact)
    w.save_inputs()
    before = (w.control / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match="LAUNCH_PRODUCER_TEMPLATE_UNPROVEN"):
        observe(w)
    assert (w.control / i.RECORD).read_bytes() == before


def test_fixed_member_must_belong_to_declared_application_identity(launcher_world):
    w = launcher_world(i.CHILD_ENTRY)
    path = w.controller_root / "runtime-manifest.json"
    manifest = json.loads(path.read_bytes())
    member = "console/console_runtime/installation.py"
    manifest["application_paths"].remove(member)
    rows = [r for r in manifest["files"] if r["path"] in manifest["application_paths"]]
    manifest["application_identity"] = i.artifacts.application_identity(rows)
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(raw)
    w.record["guard"]["controller"]["artifact"]["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
    w.save_inputs()
    with pytest.raises(i.InstallationError, match="LAUNCH_PRODUCER_TEMPLATE_UNPROVEN"):
        observe(w)


def test_missing_controller_proof_never_falls_back_to_application(launcher_world):
    w = launcher_world(OLD_ENTRY, i.CHILD_ENTRY)
    (w.controller_root / "console/console_runtime/installation.py").unlink()
    with pytest.raises((i.artifacts.ArtifactVerificationError, OSError)):
        observe(w)


def test_stale_control_preimage_does_not_report_running(launcher_world):
    w = launcher_world(i.CHILD_ENTRY)
    stale = copy.deepcopy(w.record)
    w.record["guard"]["revision"] += 1
    w.save_inputs()
    assert i.observe_controller_child(w.manager, stale)["status"] != "RUNNING"


def test_same_revision_raw_flip_after_producer_proof_does_not_report_running(launcher_world, monkeypatch):
    w = launcher_world(i.CHILD_ENTRY)
    original = i._controller_child_entry
    hits = []
    def flip(controller):
        entry = original(controller)
        if not hits:
            path = w.control / i.RECORD
            path.write_bytes(path.read_bytes() + b" ")
            hits.append(1)
        return entry
    monkeypatch.setattr(i, "_controller_child_entry", flip)
    assert observe(w)["status"] != "RUNNING"
    assert hits == [1]


def test_fixed_template_source_is_pinned_against_in_place_write(launcher_world, monkeypatch):
    w = launcher_world(i.CHILD_ENTRY)
    path = w.controller_root / "console/console_runtime/installation.py"
    original_raw = path.read_bytes()
    parse = i.ast.parse
    denied = []
    def attempt(*args, **kwargs):
        tree = parse(*args, **kwargs)
        try:
            path.write_bytes(b"foreign writer")
        except PermissionError:
            denied.append(1)
        else:
            raise RuntimeError("LC20_DEPENDENCY_PIN_DID_NOT_EXCLUDE_WRITER")
        return tree
    monkeypatch.setattr(i.ast, "parse", attempt)
    assert observe(w)["status"] == "RUNNING"
    assert denied and path.read_bytes() == original_raw
