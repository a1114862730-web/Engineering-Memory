"""Owner migration protocol: durable intent, exact policy edges and restart refusal."""
import contextlib
import copy
import json
import pathlib
import subprocess
import sys
import uuid
import zipfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402


class StoppedScheduler:
    def __init__(self):
        self.task = None

    def observe(self, name):
        return self.task


def selection(root, data, run, artifact):
    return {
        "selection_id": "b" * 32,
        "artifact": {"archive_sha256": "a" * 64, "manifest_sha256": "c" * 64},
        "layout": "legacy",
        "roots": {"install_root": str(artifact), "resource_root": str(artifact),
                  "data_root": str(data), "runtime_root": str(run),
                  "config_root": str(run)},
        "task_name": "ISOLATED-P6B0-MIGRATION", "task_identity": "d" * 64,
        "port": 19191, "delegation_mode": "MANUAL", "projection_restore": False,
        "release_order": 1, "locator_path": str(root / "locator.json")}


@pytest.fixture
def world(tmp_path, monkeypatch):
    # Temporary-directory ACL is unrelated to the migration protocol; the
    # installation writer, lock, CAS and atomic replacement remain real.
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    control = tmp_path / "control"
    control.mkdir()
    data = tmp_path / "data"
    run = data / "console" / "run"
    run.mkdir(parents=True)
    artifact = control / "artifacts" / ("a" * 64)
    artifact.mkdir(parents=True)
    scheduler = StoppedScheduler()
    manager = install.Installation(control, scheduler=scheduler)
    v1 = {"version": install.VERSION, "owner_sid": "synthetic-owner",
          "current": selection(tmp_path, data, run, artifact),
          "pending": None, "release_floor": 1}
    with manager.locked():
        manager.save(v1, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    manager.establish_guard()
    return manager, control / install.RECORD, scheduler


def sha(path):
    return install.artifacts.digest_bytes(path.read_bytes())


def open_intent(world):
    manager, path, _ = world
    return manager.migrate_v3_state(expected_control_sha256=sha(path))


def refusal(code, callable_):
    with pytest.raises(install.InstallationError) as failure:
        callable_()
    assert failure.value.code == code


def test_open_restart_recover_commit_and_terminal_replay(world):
    manager, path, scheduler = world
    original = manager.read()
    opened = open_intent(world)
    assert opened["status"] == "MIGRATION_INTENT_PERSISTED"
    assert opened["written"] is True
    assert opened["recovery_required"] is True
    assert opened["control_sha256"] == sha(path)
    intent = manager.read()
    assert set(intent) == set(original) | {"migration"}
    assert intent["guard"]["revision"] == original["guard"]["revision"] + 1
    assert install.classify_control_record(intent) == "V2_MIGRATION_INTENT"
    assert intent["migration"]["operation_id"] == opened["operation_id"]
    assert uuid.UUID(hex=opened["operation_id"]).version == 4
    assert intent["migration"]["source_control_sha256"] == opened["source_control_sha256"]
    assert manager.status()["status"] == "RECOVERY_REQUIRED"
    # A new process would have no in-memory migration authority; the persisted
    # record and caller's compare-only ID suffice for this new manager.
    restarted = install.Installation(manager.root, scheduler=scheduler)
    committed = restarted.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=sha(path))
    assert committed["status"] == "V3_PERSISTED_VALID"
    assert committed["control_sha256"] == sha(path)
    v3 = restarted.read()
    assert install.classify_control_record(v3) == "V3_PRISTINE"
    assert set(v3) == {"version", "owner_sid", "current", "pending", "release_floor",
                       "guard", "current_generation", "accepted_baseline", "rollback_target"}
    assert "migration" not in v3
    assert v3["owner_sid"] == original["owner_sid"]
    assert v3["release_floor"] == original["release_floor"]
    settled = path.read_bytes()
    assert restarted.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=sha(path))["written"] is False
    assert path.read_bytes() == settled


def test_open_refuses_caller_id_stale_digest_and_second_operation(world):
    manager, path, _ = world
    before = path.read_bytes()
    refusal("MIGRATION_CALLER_OPERATION_ID_FORBIDDEN", lambda: manager.migrate_v3_state(
        expected_control_sha256=sha(path), operation_id=uuid.uuid4().hex))
    refusal("CONTROL_DIGEST_CONFLICT", lambda: manager.migrate_v3_state(
        expected_control_sha256="0" * 64))
    assert path.read_bytes() == before
    opened = open_intent(world)
    intent_bytes = path.read_bytes()
    refusal("MIGRATION_OPERATION_ALREADY_ACTIVE", lambda: manager.migrate_v3_state(
        expected_control_sha256=sha(path)))
    assert path.read_bytes() == intent_bytes
    assert opened["operation_id"] != "0" * 32


def test_recovery_refuses_wrong_id_and_current_raw_cas(world):
    manager, path, _ = world
    opened = open_intent(world)
    before = path.read_bytes()
    refusal("MIGRATION_OPERATION_IDENTITY_CONFLICT", lambda: manager.recover_v3_migration(
        expected_operation_id=uuid.uuid4().hex, expected_control_sha256=sha(path)))
    refusal("CONTROL_DIGEST_CONFLICT", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"], expected_control_sha256="0" * 64))
    assert path.read_bytes() == before


def test_a_operation_id_cannot_commit_a_distinct_b_intent(world):
    manager, path, _ = world
    v2_image = path.read_bytes()
    operation_a = open_intent(world)["operation_id"]
    # Test image reset models a separate operation history.  Product code has
    # no V2 rollback edge and performs neither this write nor the substitution.
    path.write_bytes(v2_image)
    operation_b = open_intent(world)["operation_id"]
    assert operation_a != operation_b
    b_image = path.read_bytes()
    refusal("MIGRATION_OPERATION_IDENTITY_CONFLICT", lambda: manager.recover_v3_migration(
        expected_operation_id=operation_a, expected_control_sha256=sha(path)))
    assert path.read_bytes() == b_image
    assert manager.read()["migration"]["operation_id"] == operation_b


@pytest.mark.parametrize("mutation", ["extra", "pending", "operation", "mode", "selection", "root"])
def test_malformed_or_mixed_intent_is_invalid_before_classification(world, mutation):
    manager, path, _ = world
    open_intent(world)
    record = manager.read()
    changed = copy.deepcopy(record)
    if mutation == "extra":
        changed["migration"]["unknown"] = True
    elif mutation == "pending":
        changed["pending"] = {}
    elif mutation == "operation":
        changed["guard"]["operation"] = {}
    elif mutation == "mode":
        changed["guard"]["mode"] = "V2_WRITABLE"
    elif mutation == "selection":
        changed["migration"]["selection_identity"]["current_selection_id"] = "c" * 32
    else:
        changed["migration"]["installation_identity"]["control_root"] = str(path.parent.parent)
    refusal("CONTROL_RECORD_INVALID", lambda: install.validate_migration_intent(
        changed, control_root=manager.root))
    if mutation != "root":
        refusal("CONTROL_RECORD_INVALID", lambda: install.classify_control_record(changed))


def test_no_direct_edge_and_no_ordinary_intent_mutation(world):
    manager, path, _ = world
    v2 = manager.read()
    opened = open_intent(world)
    intent = manager.read()
    v3 = copy.deepcopy(intent)
    del v3["migration"]
    v3.update(version=install.VERSION_V3,
              current_generation={"installed_generation_id": None, "active_generation_id": None},
              accepted_baseline=None, rollback_target=None)
    v3["guard"]["generation"] = None
    refusal("WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", lambda: install.authorize_control_write(
        install.WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3, v2, v3))
    modified = copy.deepcopy(intent)
    modified["migration"]["operation_id"] = uuid.uuid4().hex
    refusal("WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", lambda: install.authorize_control_write(
        install.WriteIntent.V2_MIGRATION_INTENT_OPEN, intent, modified))
    assert path.read_bytes()
    assert opened["operation_id"] == intent["migration"]["operation_id"]


def test_both_commit_branch_signatures_are_exact(world):
    manager, _, _ = world
    open_intent(world)
    intent = manager.read()
    branches = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3]
    assert {frozenset(branch["fields"]) for branch in branches} == {
        frozenset(("/version", "/migration", "/current_generation",
                   "/accepted_baseline", "/rollback_target")),
        frozenset(("/version", "/migration", "/guard/generation",
                   "/current_generation", "/accepted_baseline", "/rollback_target")),
    }
    # A V2 guard with generation=null is not a valid legacy guard.  Both exact
    # branch signatures remain pinned, and the reachable absent-slot branch
    # must select only its matching variant (the one adding /guard/generation).
    target = copy.deepcopy(intent)
    del target["migration"]
    target.update(version=install.VERSION_V3,
                  current_generation={"installed_generation_id": None,
                                      "active_generation_id": None},
                  accepted_baseline=None, rollback_target=None)
    target["guard"]["generation"] = None
    assert install.authorize_control_write(
        install.WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3, intent, target) is None


@pytest.mark.parametrize("task", [
    {"state": 4, "instances": []},
    {"state": 3, "instances": [{"engine_pid": 42}]},
])
def test_open_refuses_running_application_before_intent(world, task):
    manager, path, scheduler = world
    scheduler.task = {**task, "identity": manager.read()["current"]["task_identity"]}
    before = path.read_bytes()
    refusal("MIGRATION_APPLICATION_RUNNING", lambda: open_intent(world))
    assert path.read_bytes() == before


def test_commit_refuses_running_application_before_v3(world):
    manager, path, scheduler = world
    opened = open_intent(world)
    scheduler.task = {"state": 4, "instances": [],
                      "identity": manager.read()["current"]["task_identity"]}
    before = path.read_bytes()
    refusal("MIGRATION_APPLICATION_RUNNING", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"], expected_control_sha256=sha(path)))
    assert path.read_bytes() == before


def test_open_refuses_selected_task_identity_drift(world):
    manager, path, scheduler = world
    scheduler.task = {"identity": "f" * 64, "state": 3, "instances": []}
    before = path.read_bytes()
    refusal("MIGRATION_TASK_IDENTITY_CONFLICT", lambda: open_intent(world))
    assert path.read_bytes() == before


@pytest.mark.parametrize("residue", [install.LAUNCH_INTENT, install.RUNTIME_RECORD,
                                     install.RUNTIME_RECORD_V2])
def test_open_refuses_runtime_residue(world, residue):
    manager, path, _ = world
    (manager.root / residue).write_text("{}", encoding="utf-8")
    before = path.read_bytes()
    refusal("MIGRATION_RUNTIME_RESIDUE", lambda: open_intent(world))
    assert path.read_bytes() == before


def test_missing_target_and_temp_never_authorize_reconstruction(world):
    manager, path, _ = world
    opened = open_intent(world)
    temp = manager.root / ("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_bytes(path.read_bytes())
    path.unlink()
    refusal("MIGRATION_CONTROL_STORAGE_UNAVAILABLE", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=opened["control_sha256"]))
    assert not path.exists()
    assert temp.exists()


def test_corrupt_target_and_temp_never_authorize_reconstruction(world):
    manager, path, _ = world
    opened = open_intent(world)
    temp = manager.root / ("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_bytes(path.read_bytes())
    path.write_bytes(b"{corrupt")
    refusal("CONTROL_RECORD_CORRUPT", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=opened["control_sha256"]))
    assert path.read_bytes() == b"{corrupt"
    assert temp.exists()


def test_valid_target_ignores_temp_residue(world):
    manager, path, _ = world
    opened = open_intent(world)
    temp = manager.root / ("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_bytes(path.read_bytes())
    result = manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"], expected_control_sha256=sha(path))
    assert result["status"] == "V3_PERSISTED_VALID"
    assert temp.exists()


def test_current_intent_raw_bytes_change_refuses_commit(world):
    manager, path, _ = world
    opened = open_intent(world)
    path.write_bytes(path.read_bytes() + b"\n")
    changed = path.read_bytes()
    assert manager.read()["migration"]["operation_id"] == opened["operation_id"]
    refusal("CONTROL_DIGEST_CONFLICT", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=opened["control_sha256"]))
    assert path.read_bytes() == changed


def test_unreadable_target_refuses_before_operation_inference(world, monkeypatch):
    manager, path, _ = world
    opened = open_intent(world)
    original = pathlib.Path.read_bytes

    def unreadable(candidate):
        if candidate == path:
            raise PermissionError("injected unreadable target")
        return original(candidate)

    monkeypatch.setattr(pathlib.Path, "read_bytes", unreadable)
    refusal("MIGRATION_CONTROL_STORAGE_UNAVAILABLE", lambda: manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=opened["control_sha256"]))


def test_ordinary_effectful_entry_refuses_intent_before_callback(world):
    manager, path, _ = world
    open_intent(world)
    called = []
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: manager.block_writes(
        durable_begin=lambda: called.append("effect")))
    assert called == []
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: manager.establish_guard())
    assert install.classify_control_record(manager.read()) == "V2_MIGRATION_INTENT"


@pytest.mark.parametrize("entry", [
    "prepare_v2_rollout", "continue_v2_rollout", "_rollout", "establish_guard",
    "block_writes", "_publish_writer_suppression", "flatten_selected",
    "publish_write_mode", "select_application", "recover_control", "select",
    "_transfer_eligibility", "request", "abort", "resume", "verify_setup_target",
])
def test_ordinary_installation_entries_fence_before_control_write(world, monkeypatch, entry):
    manager, path, _ = world
    open_intent(world)
    before = path.read_bytes()

    def poison(*args, **kwargs):
        raise AssertionError("ordinary control write reached")

    monkeypatch.setattr(manager, "save", poison)
    # Retained-owner proof is an independent read-only precondition; simulate
    # its success to reach the migration fence in these helper-level tests.
    monkeypatch.setattr(manager, "_retained_owner", lambda *args: None)
    calls = {
        "prepare_v2_rollout": lambda: manager.prepare_v2_rollout(
            operation_id="e" * 32, expected_v1_sha256="0" * 64,
            expected_selection_id="b" * 32, old_artifact={}, controller_artifact={},
            application_artifact={}, production={}, source_root=None,
            execution_card={}, tunnel={}),
        "continue_v2_rollout": lambda: manager.continue_v2_rollout(
            operation_id="e" * 32, phase="suppress-writers", expected_revision=1,
            expected_control_sha256=sha(path)),
        "_rollout": lambda: manager._rollout("e" * 32),
        "establish_guard": manager.establish_guard,
        "block_writes": manager.block_writes,
        "_publish_writer_suppression": manager._publish_writer_suppression,
        "flatten_selected": lambda: manager.flatten_selected(
            runtime_owner=None, controller_identity=None),
        "publish_write_mode": lambda: manager.publish_write_mode(
            "V2_WRITABLE", runtime_owner=None, controller_identity=None),
        "select_application": lambda: manager.select_application(None),
        "recover_control": lambda: manager.recover_control(expected_operation_id="e" * 32),
        "select": lambda: manager.select(),
        "_transfer_eligibility": lambda: manager._transfer_eligibility(
            archive=None, archive_sha256="0" * 64, manifest_sha256="0" * 64,
            layout="legacy", data_root=None, run_root=None, config_root=None,
            release_order=1),
        "request": lambda: manager.request("start"),
        "abort": manager.abort,
        "resume": manager.resume,
        "verify_setup_target": lambda: manager.verify_setup_target(None),
    }
    refusal("MIGRATION_OPERATION_ACTIVE", calls[entry])
    assert path.read_bytes() == before


def test_selected_ingress_fences_before_runtime_owner_or_gateway_attempt(world, monkeypatch):
    manager, path, _ = world
    open_intent(world)
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(manager.root))
    production = pathlib.Path(manager.read()["guard"]["production"]["path"])
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.first_write_request_gate(production))

    def attempt():
        with install.gateway_attempt_scope(production, "attempt", "0" * 64, "receipt"):
            raise AssertionError("gateway admitted an ordinary attempt")

    refusal("MIGRATION_OPERATION_ACTIVE", attempt)
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.candidate_mutation_context(production))
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.require_local_cli_write_generation(
        production, carrier_root=manager.read()["current"]["roots"]["install_root"],
        executable=sys.executable, launcher="cli", module_origins={}))
    carrier = pathlib.Path(manager.read()["current"]["roots"]["install_root"])
    (carrier / "runtime-manifest.json").write_text("{}", encoding="utf-8")
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.selected_cli_routes(
        carrier, control_root=manager.root,
        migration_read_only=False))
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.run_selected(
        manager.root, manager.read()["current"]["selection_id"]))
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.run_controller(manager, manager.read()))


def test_emh_cli_preserves_one_argument_selection_and_migration_classification(
        world, monkeypatch, capsys):
    import emh

    manager, path, _ = world
    open_intent(world)
    before = path.read_bytes()
    carrier = pathlib.Path(manager.read()["current"]["roots"]["install_root"])
    (carrier / "runtime-manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(emh, "__file__", str(carrier / "console" / "emh.py"))
    monkeypatch.setattr(install, "default_control_root", lambda: manager.root)
    monkeypatch.setattr(install.Installation, "_verify", lambda *args: None)
    monkeypatch.setattr(emh, "cmd_projects", lambda args: 0)
    monkeypatch.setattr(emh, "cmd_remember", lambda args: (_ for _ in ()).throw(
        AssertionError("write callback reached")))

    assert emh.main(["projects"]) == 0
    assert emh.main(["remember", "blocked claim"]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "MIGRATION_OPERATION_ACTIVE"
    assert path.read_bytes() == before


def test_gateway_lifecycle_rejects_mutation_before_request(world, monkeypatch):
    from console_runtime import gateway_lifecycle

    manager, path, _ = world
    open_intent(world)
    before = path.read_bytes()
    monkeypatch.setattr(install, "Installation", lambda *args, **kwargs: manager)
    monkeypatch.setattr(manager, "request", lambda *args: (_ for _ in ()).throw(
        AssertionError("request reached")))
    with pytest.raises(gateway_lifecycle.GatewayLifecycleError) as failure:
        gateway_lifecycle._selected_action(None, "start")
    assert failure.value.code == "MIGRATION_OPERATION_ACTIVE"
    assert path.read_bytes() == before


def test_run_selected_fence_precedes_runtime_owner_acquisition(world, monkeypatch):
    manager, path, _ = world
    open_intent(world)
    before = path.read_bytes()
    monkeypatch.setattr(install.WriterLock, "acquire", lambda self: (_ for _ in ()).throw(
        AssertionError("runtime-owner lock acquired")))
    refusal("MIGRATION_OPERATION_ACTIVE", lambda: install.run_selected(
        manager.root, manager.read()["current"]["selection_id"]))
    assert path.read_bytes() == before


def test_dedicated_recovery_does_not_invoke_c2b_c4_suppression(world, monkeypatch):
    manager, path, _ = world
    opened = open_intent(world)
    monkeypatch.setattr(manager, "block_writes", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("C2B/C4 suppression reached")))
    monkeypatch.setattr(manager, "recover_control", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("C2B/C4 recovery reached")))
    result = manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"], expected_control_sha256=sha(path))
    assert result["status"] == "V3_PERSISTED_VALID"


def _reviewed_materialization_fixture(world, tmp_path, monkeypatch, *, register_source):
    manager, _, _ = world
    source = tmp_path / "reviewed-source"
    module = source / "console" / "console_runtime" / "installation.py"
    module.parent.mkdir(parents=True)
    module.write_text("reviewed source\n", encoding="utf-8")
    python = source / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"fixture interpreter")

    def git(*args):
        return subprocess.run(["git", "-C", str(source), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-b", "codex/reviewed")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "add", "console/console_runtime/installation.py", ".venv/Scripts/python.exe")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "reviewed source")
    commit, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
    assert git("branch", "--show-current") == "codex/reviewed"
    assert git("status", "--porcelain=v1", "--untracked-files=all") == ""

    config = pathlib.Path(manager.read()["current"]["roots"]["config_root"])
    if register_source:
        (config / install.projects.REGISTRY_FILENAME).write_text(json.dumps({
            "registry_version": install.projects.PROJECT_REGISTRY_VERSION,
            "projects": {"project:fixture": {"directories": [str(source)]}},
        }), encoding="utf-8")
        binding = install.projects.validate_project_worktree(
            "project:fixture", working_dir=str(source), run_dir_path=config)
        assert binding["root"] == source.resolve()

    members = {name: b"not executable test bytes" for name in (
        "python.exe", "pythonw.exe", "console/emh.py",
        "console/console_runtime/gateway_lifecycle.py",
        "console/console_runtime/installation.py")}
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "source": {"commit": commit, "tree": tree},
        "files": [{"path": name, "size": len(data),
                   "sha256": install.artifacts.digest_bytes(data)}
                  for name, data in members.items()]}
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    archive = tmp_path / "reviewed.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
        bundle.writestr("runtime-manifest.json", manifest_bytes)
    archive_sha256 = install.artifacts.digest_file(archive)
    manifest_sha256 = install.artifacts.digest_bytes(manifest_bytes)
    verified = install.artifacts.verify_archive(
        archive, archive_sha256=archive_sha256, manifest_sha256=manifest_sha256)
    assert verified["source"] == {"commit": commit, "tree": tree}

    monkeypatch.setattr(install, "__file__", str(module))
    monkeypatch.setattr(sys, "executable", str(python))
    operation = uuid.uuid4().hex
    return dict(archive=archive, archive_sha256=archive_sha256,
                manifest_sha256=manifest_sha256, operation_id=operation,
                execution_card={"operation_id": operation,
                                "action": "materialize-reviewed-artifact",
                                "source_root": str(source), "commit": commit, "tree": tree})


def _assert_materialization_refusal_without_mutation(world, monkeypatch, kwargs, reason):
    manager, path, _ = world
    before = path.read_bytes()
    artifact_root = manager.root / "artifacts"
    before_artifacts = sorted(str(item.relative_to(artifact_root))
                              for item in artifact_root.rglob("*"))
    mutation_calls = []

    def poison(*args, **kwargs):
        mutation_calls.append((args, kwargs))
        raise AssertionError("artifact filesystem mutation reached")

    monkeypatch.setattr(install.windows, "protect_new_directory", poison)
    monkeypatch.setattr(install.artifacts, "materialize", poison)
    refusal(reason, lambda: manager.materialize_reviewed_artifact(**kwargs))
    assert mutation_calls == []
    assert path.read_bytes() == before
    assert sorted(str(item.relative_to(artifact_root))
                  for item in artifact_root.rglob("*")) == before_artifacts


def test_unregistered_materialization_source_refused_before_directory_mutation(
        world, tmp_path, monkeypatch):
    kwargs = _reviewed_materialization_fixture(
        world, tmp_path, monkeypatch, register_source=False)
    _assert_materialization_refusal_without_mutation(
        world, monkeypatch, kwargs, "REVIEWED_SOURCE_PROJECT_IDENTITY_UNBOUND")


@pytest.mark.parametrize("migration_claim,reason", [
    ("valid", "MIGRATION_OPERATION_ACTIVE"),
    ("malformed", "CONTROL_RECORD_INVALID"),
])
def test_artifact_materialization_fence_precedes_directory_mutation(
        world, tmp_path, monkeypatch, migration_claim, reason):
    manager, path, _ = world
    kwargs = _reviewed_materialization_fixture(
        world, tmp_path, monkeypatch, register_source=True)
    open_intent(world)
    if migration_claim == "malformed":
        record = json.loads(path.read_bytes())
        record["migration"]["unexpected_authority"] = True
        path.write_bytes(json.dumps(record, sort_keys=True).encode("utf-8"))
    _assert_materialization_refusal_without_mutation(world, monkeypatch, kwargs, reason)


@pytest.mark.parametrize("record_shape", ["v2", "v3", "absent", "unsupported"])
def test_materialize_detector_only_classifies_migration_claim(world, record_shape):
    manager, path, _ = world
    if record_shape == "v3":
        opened = open_intent(world)
        manager.recover_v3_migration(
            expected_operation_id=opened["operation_id"],
            expected_control_sha256=sha(path))
    elif record_shape == "absent":
        path.unlink()
    elif record_shape == "unsupported":
        path.write_bytes(b'{"sentinel":"unchanged"}')
    before = path.read_bytes() if path.exists() else None

    install.require_no_migration_claim_on_disk(manager.root)

    assert (path.read_bytes() if path.exists() else None) == before


def test_mcp_production_write_refuses_intent_before_generation_admission(
        world, tmp_path, monkeypatch):
    import anyio
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from console_runtime import generation_convergence as generations
    from console_runtime.mcp_server import build_mcp_server
    from tools.sqlite_restore_lab import freeze_seed, receipt_for

    manager, path, _ = world
    open_intent(world)
    before = path.read_bytes()
    original_installation = install.Installation
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(manager.root))

    def selected_installation(*args, **kwargs):
        if not kwargs and (not args or args in ((None,), (str(manager.root),))):
            return manager
        return original_installation(*args, **kwargs)

    monkeypatch.setattr(install, "Installation", selected_installation)
    monkeypatch.setattr(generations, "runtime_contract", lambda *args, **kwargs: None)
    root = tmp_path / "mcp-world"
    freeze_seed(root)
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(root / "canonical"), run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"), projection_restore_enabled=True)
    gateway.actors.register("MIGRATION_FENCE_TEST", credential="migration-fence-test-credential")
    gateway.bind_actor_project("MIGRATION_FENCE_TEST", "project:sandbox-alpha")
    app = mcp.streamable_http_app()

    async def call():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1:8790",
                    headers={"Authorization": "Bearer migration-fence-test-credential"}) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        return await session.call_tool(
                            "emh_submit_engineering_receipt",
                            {"receipt": receipt_for("MIGRATION-FENCE")})

    result = anyio.run(call)
    assert result.structuredContent is not None, result
    assert result.structuredContent["status"] == "MIGRATION_OPERATION_ACTIVE"
    assert gateway.write_loop.store.all() == []
    assert path.read_bytes() == before
