"""Cross-boundary construction and interruption probes, using synthetic stores."""
import copy
import hashlib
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


@pytest.mark.parametrize("inherited", [None, "", "foreign", "correct", "alias"])
def test_qi18_selected_start_binds_verified_root_without_inherited_environment(
        coordinator, monkeypatch, inherited, record_property):
    """Real selected dispatcher/lifecycle; disclosed OS and service endpoint."""
    manager, backend, proposal = coordinator
    manager.select(**proposal)
    manager.resume()
    selection = manager.read()["current"]
    expected = manager.root
    if inherited is None:
        monkeypatch.delenv("EMH_CONTROL_ROOT", raising=False)
    else:
        value = str(expected) if inherited == "correct" else (
            str(expected / ".." / "foreign") if inherited == "alias"
            else "" if inherited == "" else str(expected.parent / "foreign"))
        monkeypatch.setenv("EMH_CONTROL_ROOT", value)
    original_environment = os.environ.get("EMH_CONTROL_ROOT")
    for name in install._roots(selection).release_environment():
        monkeypatch.setenv(name, "QI18_PREVIOUS_ROUTING_VALUE")
    backend.row["instances"] = [{"engine_pid": os.getpid()}]

    class Process:
        def __init__(self, pid): self.pid = pid
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def identity(self):
            return {"pid": self.pid, "creation_time": 101,
                    "executable": str(Path(selection["roots"]["install_root"]) / "pythonw.exe"),
                    "owner_sid": "synthetic-sid"}

    def selected_manager(root):
        if Path(root) != expected:
            raise RuntimeError("QI18_DEFAULT_OR_FOREIGN_ROOT_CONSULTED")
        return manager

    monkeypatch.setattr(install, "Installation", selected_manager)
    monkeypatch.setattr(install, "default_control_root", lambda: (_ for _ in ()).throw(
        RuntimeError("QI18_HOST_DEFAULT_CONSULTED")))
    monkeypatch.setattr(install.windows, "ProcessHandle", Process)
    monkeypatch.setattr(sys, "executable", str(Path(selection["roots"]["install_root"]) / "pythonw.exe"))
    seen = {}

    def endpoint(arguments, **kwargs):
        seen.update(kwargs)
        return "QI18_SERVICE_ENDPOINT_ONLY"

    monkeypatch.setattr(mcp_server, "main", endpoint)
    assert install.run_selected(expected, selection["selection_id"]) == "QI18_SERVICE_ENDPOINT_ONLY"
    assert seen.get("installation_control_root") == expected
    assert seen["stop_identity"]["control_root"] == str(expected)
    assert seen["root_routes"].data_root == Path(selection["roots"]["data_root"])
    assert os.environ.get("EMH_CONTROL_ROOT") == original_environment
    record_property("qi18_root_binding", {"inherited": inherited,
        "explicit_root": str(seen["installation_control_root"]),
        "actual": ["run_selected", "gateway_lifecycle.run", "DistributionRoots.release_environment"],
        "substitutions": ["Scheduler", "ProcessHandle/SID/ACL", "artifact/store qualification", "blocking MCP endpoint"],
        "native_acceptance": False})


def plant(manager, value, *, intent=None, **kwargs):
    """Persist a fixture control-record IMAGE for reader-boundary tests.

    C2B note (construction finding, recorded in the construction dossier): these
    tests exercise the READER's refusal of malformed or unauthorized control
    images, so their fixture is by construction NOT producible by a legal
    lifecycle transition -- that is the subject under test.  Routing such a
    fixture through the sanctioned writer is therefore impossible by design now
    that the writer enforces transition authority, and it was always the wrong
    seam: a reader-boundary test should not depend on the writer at all.

    So this helper writes the fixture image DIRECTLY to the record path.  That is
    not a weakened product contract:

    * the C2A capability is untouched -- `atomic_record` still refuses a direct
      write of the authoritative record, and this helper never obtains, forges or
      monkeypatches it (proved by the frozen C2A suite);
    * the sanctioned writer is untouched -- any production caller that omits or
      misuses an intent still fails;
    * the intent keyword is retained so that a caller which DOES want the
      sanctioned writer can pass one, and the writer path is then exercised
      exactly as production does.

    Fixtures that must be produced the way production produces them call
    `manager.save(...)` themselves, which is where writer coverage belongs.
    """
    if intent is not None:
        with manager.locked():
            return manager.save(value, intent=intent, **kwargs)
    manager.root.mkdir(parents=True, exist_ok=True)
    body = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"
    (manager.root / install.RECORD).write_bytes(body)
    return body


@pytest.fixture
def m7_control(tmp_path, monkeypatch):
    return _m7_rollout_control(tmp_path, monkeypatch)


def _m7_rollout_control(root_parent, monkeypatch, seed=None):
    from test_candidate_store_write_fence import make_control
    manager, path, original = seed if seed is not None else make_control(root_parent, monkeypatch)
    path.write_bytes(b"")
    calls = []
    tasks = {name: {"identity": original["current"]["task_identity"], "enabled": True,
        "instances": [], "state": 3} for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart", "ISOLATED-TASK")}
    def observe(name): return copy.deepcopy(tasks.get(name))
    def enable(name, identity, value):
        assert tasks[name]["identity"] == identity
        calls.append(("enable", name, value))
        tasks[name]["enabled"] = value
    def register(name, xml, expected_identity=None):
        import xml.etree.ElementTree as ET
        before = tasks.get(name)
        assert (before or {}).get("identity") == expected_identity
        assert ET.fromstring(xml).find("{*}Settings/{*}Enabled").text == "false"
        calls.append(("register", name, False))
        tasks[name] = {"identity": "9" * 64, "enabled": False,
                       "instances": [], "state": 3}
    manager.scheduler = SimpleNamespace(observe=observe, enable=enable, register=register,
        plan=lambda xml: {"identity": "9" * 64}, start=lambda *args: calls.append(("start", *args)))
    monkeypatch.setattr(manager, "_verify", lambda selection: None)
    monkeypatch.setattr(manager, "_verify_stores", lambda selection: None)
    monkeypatch.setattr(manager, "_carrier", lambda selection: None)
    monkeypatch.setattr(manager, "_rollout_health", lambda record: {"status": "OK"})
    monkeypatch.setattr(manager, "production_generation_status", lambda record=None: {
        "status": "CONVERGED", "reason_code": None,
        "selected_generation": {}, "carriers": {}})
    # Deliberately NO stub for `_require_rollback_generation_closure`.  It is a
    # fail-closed placeholder and therefore never the barrier that decides an
    # OLD_B rollback attempt: the exact-commit Model D denial is.  Stubbing it
    # here would let this fixture impersonate a generation-VIABLE legacy target.
    monkeypatch.setattr(install, "application_write_mode", lambda selection: "V2_WRITABLE")
    monkeypatch.setattr(install.windows, "boot_identity", lambda: "boot-before")
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    monkeypatch.setattr(install.windows, "cold_listener_pids", lambda port: install.windows.listener_pids(port))
    monkeypatch.setattr(install.windows, "writer_process_rows", lambda candidate_pids: [])
    dependency_root = manager.external_dependency_root
    tunnel_client = dependency_root / "tunnel-client" / "tunnel-client.exe"
    tunnel_client.parent.mkdir(parents=True, exist_ok=True)
    tunnel_client.write_bytes(b"generation-bound-tunnel-client")
    bundled_cloudflared = {
        "name": "cloudflared",
        "bundling": "BUNDLED_IN_TUNNEL_CLIENT",
        "version": "2026.7.2",
        "module": "github.com/cloudflare/cloudflared@"
                  "v0.0.0-20260715110107-8679787525ed",
        "release_commit": "8679787525edc8575b2948a7c4a50b6292c6d426",
        "inspection_source": "tunnel-client cloudflared version",
        "provenance": "CLOUDFLARE_BUNDLED_RELEASE:2026.7.2",
    }
    tunnel = {"profile": "production", "runtime_key_file": str(
        Path(str(root_parent)) / "runtime.key"),
        "actor_credential_target": "EMH/WEB_CHATGPT",
        "run_dir": original["current"]["roots"]["runtime_root"],
        "external_dependency_root": str(dependency_root),
        "bundled_cloudflared": bundled_cloudflared,
        "external_dependencies": [
            {"name": "tunnel-client", "locator": str(tunnel_client),
             "sha256": hashlib.sha256(tunnel_client.read_bytes()).hexdigest(),
             "version": "fixture", "provenance":
                 "OPENAI_TUNNEL_CLIENT_RELEASE:fixture"}]}
    source = {"repository": "Engineering-Memory", "commit": "1" * 40,
              "tree": "2" * 40}
    files = [{"path": path, "sha256": str(index + 3) * 64, "size": 1}
             for index, path in enumerate((
                 "console/console_runtime/installation.py",
                 "console/console_runtime/server.py",
                 "console/console_runtime/resident.py",
                 "console/console_runtime/tunnel_resident.py"))]
    artifact_contract = install.generations.build_artifact_contract(
        source=source, files=files, application_identity={"fixture": True})
    tunnel["expected_generation"] = artifact_contract["generation_id"]
    monkeypatch.setattr(
        install.generations, "require_external_dependencies",
        lambda dependencies, *, dependency_root: [
            {**item, "status": "MATCH"} for item in dependencies])
    def generation_contract(selection, *, controller_artifact, tasks, tunnel,
                            legacy_tasks):
        roots = install._roots(selection)
        dependencies = tunnel["external_dependencies"]
        restart = {
            "interpreter": "pythonw.exe",
            "wrapper_module": "console_runtime.tunnel_resident",
            "selected_runtime_root": str(roots.install_root),
            "generation_id": tunnel["expected_generation"],
            "external_dependency_contract_sha256":
                install.generations.external_dependency_contract_sha256(
                    dependencies),
            "external_dependency_root": tunnel["external_dependency_root"],
            "runtime_attestation_locator": str(
                roots.runtime_root / install.TUNNEL_RUNTIME_ATTESTATION),
            "task_identity": tasks["tunnel"]["identity"],
            "task_name": tasks["tunnel"]["name"],
            "tunnel_dependencies": dependencies,
            "bundled_cloudflared": tunnel["bundled_cloudflared"],
        }
        return install.generations.build_host_contract(
            artifact_contract=artifact_contract,
            selected_manifest_sha256=selection["artifact"]["manifest_sha256"],
            controller_artifact=controller_artifact,
            tasks=tasks, tunnel_dependencies=dependencies,
            tunnel_dependency_root=tunnel["external_dependency_root"],
            bundled_cloudflared=tunnel["bundled_cloudflared"],
            tunnel_restart=restart, legacy_tasks=legacy_tasks)
    monkeypatch.setattr(manager, "_generation_contract", generation_contract)
    # The later controller observer needs actual producer bytes. Construct this
    # synthetic successor before its identity enters any control/history record.
    from test_launcher_observation_compatibility import publish_tree
    producer = manager.root / 'artifacts' / ('f' * 64)
    if producer.exists():
        raise RuntimeError('LC20_M7_PRODUCER_PREEXISTS')
    payload = {'python.exe': b'synthetic interpreter, never executed',
        'pythonw.exe': b'synthetic interpreter, never executed',
        'console/emh.py': b'# synthetic CLI, never executed\n',
        'console/console_runtime/gateway_lifecycle.py': b'# synthetic lifecycle, never executed\n',
        'console/console_runtime/installation.py': Path(install.__file__).read_bytes()}
    for name, raw in payload.items():
        member = producer / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(raw)
    manifest_sha256 = publish_tree(producer, 'LC20-M7-successor')['manifest_sha256']
    original_assert_acl = install.windows.assert_acl
    def producer_acl(path, **kwargs):
        value = Path(path).resolve()
        own = producer.resolve()
        if not (value.is_relative_to(own) or own.is_relative_to(value)):
            return original_assert_acl(path, **kwargs)
    # Existing OS/generation layers remain synthetic. Hash/manifest validation
    # and the native dependency-file read pin are real and are not substituted.
    monkeypatch.setattr(install.windows, 'assert_acl', producer_acl)
    proposal = dict(operation_id="e" * 32, expected_v1_sha256=install.artifacts.digest_file(manager.root / install.RECORD),
        expected_selection_id=original["current"]["selection_id"], old_artifact=original["current"]["artifact"],
        controller_artifact={"archive_sha256": "f" * 64, "manifest_sha256": manifest_sha256},
        application_artifact={"archive_sha256": "f" * 64, "manifest_sha256": manifest_sha256},
        production={"role": "production", **install.production_binding(original["current"])},
        source_root=str(Path(str(root_parent)) / "source"), execution_card="external:M7-isolated-card",
        tunnel=tunnel)
    return manager, path, original, proposal, tasks, calls


def m7_phase(manager, phase, **kwargs):
    record = manager.read()
    return manager.continue_v2_rollout(operation_id=record["pending"]["id"], phase=phase,
        expected_revision=record["guard"]["revision"],
        expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD), **kwargs)


def _generation_v3_record(m7_control):
    manager, _path, _original, proposal, _tasks, _calls = m7_control
    manager.prepare_v2_rollout(**proposal)
    control = manager.read()
    host = copy.deepcopy(control["guard"]["generation"])
    generation_id = host["generation_id"]
    target = control["pending"]["target"]
    baseline = {
        "generation_id": generation_id,
        "source": copy.deepcopy(host["artifact_contract"]["source"]),
        "artifact": {
            **copy.deepcopy(target["artifact"]),
            "retained_archive_locator": str(manager.root / "retained" / "target.zip"),
            "materialized_install_root": target["roots"]["install_root"],
        },
        "controller_artifact": {**copy.deepcopy(proposal["controller_artifact"]),
            "generation_id": generation_id,
            "retained_archive_locator": str(manager.root / "retained" / "controller.zip"),
            "materialized_install_root": target["roots"]["install_root"]},
        "application_artifact": {**copy.deepcopy(proposal["application_artifact"]),
            "generation_id": generation_id,
            "retained_archive_locator": str(manager.root / "retained" / "target.zip"),
            "materialized_install_root": target["roots"]["install_root"]},
        "host_contract": host,
        "host_contract_sha256": install.generations.contract_sha256(host),
        "selection_id": target["selection_id"],
        "accepted_operation_id": proposal["operation_id"],
        "accepted_control_revision": control["guard"]["revision"],
        "accepted_control_sha256": install.artifacts.digest_file(manager.root / install.RECORD),
        "state_compatibility": copy.deepcopy(
            host["artifact_contract"]["state_compatibility"]),
        "restart_acceptance": "PASS",
        "retention": {"lease_id": "a" * 32,
                      "role": install.ACCEPTED_ROLLBACK_RETENTION_ROLE,
                      "deletion_forbidden": True},
    }
    return {
        "version": install.VERSION_V3,
        "current_generation": {
            "installed_generation_id": generation_id,
            "active_generation_id": generation_id,
        },
        "accepted_baseline": baseline,
        "rollback_target": {
            "accepted_baseline_sha256": install.accepted_baseline_sha256(baseline),
            "generation_id": generation_id,
        },
        "pending": None,
        "guard": {"mode": "V3_WRITABLE", "revision": 1,
                  "generation": generation_id, "operation": None},
    }


def test_p6_generation_v3_resolves_only_the_sealed_accepted_baseline(m7_control):
    record = _generation_v3_record(m7_control)
    resolved = install.resolve_generation_rollback_target(record)
    assert resolved == record["accepted_baseline"]
    assert resolved is not record["accepted_baseline"]


@pytest.mark.parametrize("attack", [
    "accepted-missing", "target-mismatch", "generation-not-recomputed",
    "controller-application-mismatch", "retention-lease-missing",
    "state-unknown", "recovery-capability-missing", "stale-baseline-digest",
    "current-without-accepted", "installed-without-active-or-accepted",
])
def test_p6_generation_v3_state_attacks_fail_closed(m7_control, attack):
    record = _generation_v3_record(m7_control)
    baseline = record["accepted_baseline"]
    if attack == "accepted-missing":
        record["accepted_baseline"] = None
    elif attack == "target-mismatch":
        record["rollback_target"]["generation_id"] = "f" * 64
    elif attack == "generation-not-recomputed":
        baseline["host_contract"]["artifact_contract"]["source"]["tree"] = "f" * 40
    elif attack == "controller-application-mismatch":
        baseline["controller_artifact"]["generation_id"] = "f" * 64
    elif attack == "retention-lease-missing":
        del baseline["retention"]["lease_id"]
    elif attack == "state-unknown":
        baseline["state_compatibility"]["candidate_store_format"] = "UNKNOWN"
    elif attack == "recovery-capability-missing":
        del baseline["host_contract"]["artifact_contract"]["recovery_protocol"]
    elif attack == "stale-baseline-digest":
        record["rollback_target"]["accepted_baseline_sha256"] = "f" * 64
    elif attack == "current-without-accepted":
        record["accepted_baseline"] = None
    else:
        record["current_generation"]["active_generation_id"] = None
        record["accepted_baseline"] = None
        record["rollback_target"] = None
        record["guard"]["generation"] = None
    with pytest.raises(install.InstallationError):
        install.validate_generation_state_v3(record)


@pytest.mark.parametrize("legacy_version", [install.VERSION, install.VERSION_V2])
def test_p6_legacy_selection_cannot_be_promoted_to_generation_baseline(
        m7_control, legacy_version):
    record = _generation_v3_record(m7_control)
    record["version"] = legacy_version
    with pytest.raises(install.InstallationError,
                       match="GENERATION_BASELINE_V3_REQUIRED"):
        install.resolve_generation_rollback_target(record)


def test_p6_caller_generation_label_cannot_override_control_record(m7_control):
    record = _generation_v3_record(m7_control)
    with pytest.raises(install.InstallationError,
                       match="CALLER_GENERATION_OVERRIDE_DENIED"):
        install.resolve_generation_rollback_target(
            record, expected_generation_id="f" * 64)


def test_p6_old_b_identity_is_terminally_denied(m7_control, monkeypatch):
    record = _generation_v3_record(m7_control)
    monkeypatch.setattr(install, "EXACT_LEGACY_COMMIT",
                        record["accepted_baseline"]["source"]["commit"])
    with pytest.raises(install.InstallationError,
                       match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
        install.resolve_generation_rollback_target(record)


@pytest.mark.parametrize("attack", [
    "manifest-source", "archive-missing", "archive-digest", "application-drift",
    "generation-mismatch",
])
def test_p6_static_rollback_validator_attacks_fail_closed(
        m7_control, monkeypatch, attack):
    record = _generation_v3_record(m7_control)
    contract = copy.deepcopy(
        record["accepted_baseline"]["host_contract"]["artifact_contract"])
    manifest = {"production_generation_contract": contract}
    if attack == "archive-missing":
        monkeypatch.setattr(install.artifacts, "verify_archive",
                            lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    elif attack == "archive-digest":
        monkeypatch.setattr(install.artifacts, "verify_archive",
            lambda *a, **kw: (_ for _ in ()).throw(
                install.artifacts.ArtifactVerificationError(
                    "EXTERNAL_ARCHIVE_DIGEST_MISMATCH")))
    else:
        monkeypatch.setattr(install.artifacts, "verify_archive",
                            lambda *a, **kw: copy.deepcopy(manifest))
    monkeypatch.setattr(install.artifacts, "verify_directory",
                        lambda *a, **kw: copy.deepcopy(manifest))
    if attack == "application-drift":
        monkeypatch.setattr(install.artifacts, "verify_generation_contract",
            lambda *a, **kw: (_ for _ in ()).throw(
                install.artifacts.ArtifactVerificationError(
                    "GENERATION_MANIFEST_BINDING_MISMATCH")))
    else:
        observed = copy.deepcopy(contract)
        if attack == "manifest-source":
            observed["source"] = {**observed["source"], "commit": "f" * 40}
        elif attack == "generation-mismatch":
            observed["generation_id"] = "f" * 64
        monkeypatch.setattr(install.artifacts, "verify_generation_contract",
                            lambda *a, **kw: observed)
    with pytest.raises(install.InstallationError):
        install.validate_static_rollback_target(record)


def test_p6_static_pass_does_not_enable_production_rollback(m7_control, monkeypatch):
    record = _generation_v3_record(m7_control)
    contract = record["accepted_baseline"]["host_contract"]["artifact_contract"]
    manifest = {"production_generation_contract": contract}
    monkeypatch.setattr(install.artifacts, "verify_archive", lambda *a, **kw: manifest)
    monkeypatch.setattr(install.artifacts, "verify_directory", lambda *a, **kw: manifest)
    monkeypatch.setattr(install.artifacts, "verify_generation_contract",
                        lambda *a, **kw: contract)
    result = install.validate_static_rollback_target(record)
    assert result["status"] == "STATIC_ROLLBACK_TARGET_VALID"
    assert result["production_lifecycle_enabled"] is False
    manager = m7_control[0]
    with pytest.raises(install.InstallationError,
                       match=install.GENERAL_GENERATION_ROLLBACK_LIFECYCLE_NOT_ENABLED):
        manager._require_rollback_generation_closure(m7_control[2]["current"])


def test_p6_v3_foundation_is_not_accepted_by_the_production_reader(m7_control):
    """The production reader recognises V3 as a VERSION, never as AUTHORITY.

    Two fail-closed outcomes are pinned here, both exact:
    * the six-key V3 *foundation* body is not a closed control shape at all, so
      the reader refuses it as an invalid control record;
    * the same body closed to the full nine-key control shape (legacy authority
      fields included) is refused by the P6-B0 V3 authority boundary itself.
    """
    manager = m7_control[0]
    record = _generation_v3_record(m7_control)
    plant(manager, record)
    with pytest.raises(install.InstallationError, match="CONTROL_RECORD_INVALID"):
        manager.read()
    closed = {**record, "owner_sid": "synthetic-owner",
              "current": copy.deepcopy(m7_control[2]["current"]), "release_floor": 1}
    assert set(closed) == {"version", "owner_sid", "current", "pending",
                           "release_floor", "guard", "current_generation",
                           "accepted_baseline", "rollback_target"}
    plant(manager, closed)
    with pytest.raises(install.InstallationError,
                       match="V3_GENERATION_AUTHORITY_NOT_ENABLED"):
        manager.read()


def test_p6_arbitrary_file_path_cannot_become_a_rollback_target(m7_control):
    record = _generation_v3_record(m7_control)
    baseline = record["accepted_baseline"]
    baseline["controller_artifact"]["retained_archive_locator"] = str(
        m7_control[0].root / install.RECORD)
    record["rollback_target"]["accepted_baseline_sha256"] = \
        install.accepted_baseline_sha256(baseline)
    with pytest.raises(install.InstallationError):
        install.validate_static_rollback_target(record)


def test_p6_materialized_directory_does_not_replace_missing_archive(m7_control):
    record = _generation_v3_record(m7_control)
    baseline = record["accepted_baseline"]
    baseline["controller_artifact"]["retained_archive_locator"] = str(
        m7_control[0].root / "missing-controller.zip")
    baseline["controller_artifact"]["materialized_install_root"] = str(
        m7_control[0].root)
    record["rollback_target"]["accepted_baseline_sha256"] = \
        install.accepted_baseline_sha256(baseline)
    with pytest.raises(install.InstallationError,
                       match="RETAINED_ARTIFACT_UNAVAILABLE"):
        install.validate_static_rollback_target(record)


def test_p6_controller_and_application_bytes_must_resolve_same_generation(
        m7_control, monkeypatch):
    record = _generation_v3_record(m7_control)
    expected = record["accepted_baseline"]["host_contract"]["artifact_contract"]
    manifest = {"production_generation_contract": expected}
    monkeypatch.setattr(install.artifacts, "verify_archive", lambda *a, **kw: manifest)
    monkeypatch.setattr(install.artifacts, "verify_directory", lambda *a, **kw: manifest)
    calls = []
    def generation(*args, **kwargs):
        calls.append(True)
        return expected if len(calls) == 1 else {**expected, "generation_id": "f" * 64}
    monkeypatch.setattr(install.artifacts, "verify_generation_contract", generation)
    with pytest.raises(install.InstallationError,
                       match="STATIC_ROLLBACK_GENERATION_MISMATCH"):
        install.validate_static_rollback_target(record)
    assert len(calls) == 2


def _g1_live_control(control, tmp_path, monkeypatch):
    from test_windows_installation import g1_os_world
    manager,path,original,proposal,tasks,calls = control
    world = g1_os_world(tmp_path,monkeypatch,source=proposal["source_root"],before=original["current"])
    tasks["EMH-Console-Autostart"] = world.task
    manager.scheduler.stop_instance = world.stop
    manager.prepare_v2_rollout(**proposal)
    return manager,world,path


def test_g1_supported_console_stops_and_synthetic_store_unchanged(m7_control,tmp_path,monkeypatch):
    manager,world,path = _g1_live_control(m7_control,tmp_path,monkeypatch)
    raw = path.read_bytes()
    result = m7_phase(manager,"suppress-writers")
    assert result["old_writer_gone"] and result["human_gate"] == "G2"
    assert not result["journal_quiescence_proven"]
    assert len(world.stop_calls) == 1 and not world.live
    assert path.read_bytes() == raw
    state = manager.read()["pending"]["retirement"]["writer_cohort"]
    assert state["members"][0]["outcome"] == "EXIT_OBSERVED"


@pytest.mark.parametrize("attack", ["none", "task-name", "task-identity", "definition", "security", "instance-pid",
    "creation-time", "owner", "executable", "module", "site", "host", "port", "listener",
    "two-instances", "task-disappears", "reparse-target", "pid-reuse", "site-reparse", "listener-other"])
def test_g1_legacy_prestop_reobservation_has_no_wrong_stop(m7_control, tmp_path, monkeypatch, attack):
    from test_windows_installation import g1_legacy_shape
    manager, world, path = _g1_live_control(m7_control, tmp_path, monkeypatch)
    g1_legacy_shape(world, monkeypatch)
    tasks = m7_control[4]
    original_bytes = path.read_bytes()
    # Use a real reparse-backed action; file identity must survive into intent.
    alias = tmp_path / "task-pythonw.exe"
    alias.symlink_to(world.executable)
    world.task["actions"][0]["path"] = str(alias)
    site = Path(world.argv[4])
    site_alias = tmp_path / "site-alias"
    site_alias.symlink_to(site, target_is_directory=True)
    world.argv[4] = str(site_alias)
    world.task["actions"][0]["arguments"] = world.argv[1:]
    save = manager.save
    injected = []
    def checkpoint(record, **kwargs):
        save(record, **kwargs)
        state = record["pending"]["retirement"].get("writer_cohort")
        if not state or state["members"][0]["outcome"] != "STOP_INTENT" or injected:
            return
        injected.append(attack)
        assert record["guard"]["mode"] == "WRITE_BLOCKED"
        assert all(not task["enabled"] for task in tasks.values() if task)
        if attack == "task-name": tasks["OTHER"] = tasks.pop("EMH-Console-Autostart")
        if attack == "task-identity": world.task["identity"] = "c" * 64
        if attack == "definition": world.task["definition_identity"] = "b" * 64
        if attack == "security": world.task["definition_security_valid"] = False
        if attack == "instance-pid": world.task["instances"][0]["engine_pid"] += 1
        if attack in ("creation-time", "pid-reuse"): world.identity["creation_time"] += 1
        if attack == "owner": world.identity["owner_sid"] = "other-owner"
        if attack in ("executable", "reparse-target"):
            other = tmp_path / "other.exe"; other.write_bytes(b"another executable")
            if attack == "executable": world.task["actions"][0]["path"] = str(other)
            else:
                alias.unlink(); alias.symlink_to(other)
        if attack == "module": world.argv[2] = "console_runtime.other"
        if attack == "site":
            other = tmp_path / "other-site"; other.mkdir(); world.argv[4] = str(other)
        if attack == "host": world.argv[6] = "0.0.0.0"
        if attack == "port": world.argv[8] = "8788"
        if attack in ("module", "site", "host", "port"):
            world.task["actions"][0]["arguments"] = world.argv[1:]
        if attack == "listener": world.listeners = []
        if attack == "listener-other": world.listeners = [world.identity["pid"] + 1]
        if attack == "two-instances": world.task["instances"].append(dict(world.task["instances"][0]))
        if attack == "task-disappears": tasks["EMH-Console-Autostart"] = None
        if attack == "site-reparse":
            other = tmp_path / "other-site"; other.mkdir()
            site_alias.unlink(); site_alias.symlink_to(other, target_is_directory=True)
    monkeypatch.setattr(manager, "save", checkpoint)
    if attack == "none":
        result = m7_phase(manager, "suppress-writers")
        assert result["old_writer_gone"] and manager.read()["pending"]["stage"] == "cold_pending_reboot"
        assert len(world.stop_calls) == 1
    else:
        with pytest.raises((install.InstallationError, install.windows.WindowsInstallationError)):
            m7_phase(manager, "suppress-writers")
        assert world.stop_calls == [] and world.live
    assert injected == [attack]
    assert path.read_bytes() == original_bytes


@pytest.mark.parametrize("cut", range(1,8))
def test_g1_every_persistence_cut_resumes_without_blind_stop(m7_control,tmp_path,monkeypatch,cut):
    manager,world,path = _g1_live_control(m7_control,tmp_path,monkeypatch)
    save=manager.save; calls=[]
    def interrupted(record, **kwargs):
        save(record, **kwargs); calls.append(record["guard"]["revision"])
        if len(calls)==cut: raise SystemExit("owned control crash")
    monkeypatch.setattr(manager,"save",interrupted)
    with pytest.raises(SystemExit): m7_phase(manager,"suppress-writers")
    monkeypatch.setattr(manager,"save",save)
    record=manager.read()
    if record["pending"]["stage"] == "cold_pending_reboot":
        assert cut == 7 and not world.live
        return
    if record["pending"]["retirement"]["writer_cohort"]["members"][0]["outcome"] == "STOP_INTENT" and world.live:
        with pytest.raises(install.InstallationError,match="OUTCOME_PENDING"):
            m7_phase(manager,"suppress-writers")
        assert world.stop_calls == []
        world.live=False;world.task.update(instances=[],state=3)  # Independent exit observed on next invocation.
    assert m7_phase(manager,"suppress-writers")["old_writer_gone"]
    assert len(world.stop_calls) <= 1


@pytest.mark.parametrize("attack", ["unbound", "timeout", "reuse", "respawn", "incomplete", "same-process",
    "forged-finalized", "digest", "controller-drift", "target-drift"])
def test_g1_lifecycle_fail_closed(m7_control,tmp_path,monkeypatch,attack):
    manager,world,path = _g1_live_control(m7_control,tmp_path,monkeypatch)
    raw=path.read_bytes()
    if attack == "unbound": world.task["instances"]=[]
    if attack == "timeout": world.exit_on_stop=False
    if attack == "same-process": world.task["instances"][0]["engine_pid"]=os.getpid()
    if attack == "incomplete":
        monkeypatch.setattr(install.windows,"writer_process_rows",lambda candidate_pids: (_ for _ in ()).throw(RuntimeError("scan failed")))
    if attack in {"reuse","respawn","controller-drift","target-drift","forged-finalized"}:
        save=manager.save
        def capture(record, **kwargs):
            save(record, **kwargs)
            if record["pending"]["stage"] == "writer_suppression_pending": raise SystemExit()
        monkeypatch.setattr(manager,"save",capture)
        with pytest.raises(SystemExit): m7_phase(manager,"suppress-writers")
        monkeypatch.setattr(manager,"save",save)
        record=manager.read()
        if attack == "reuse": world.identity["creation_time"] += 1
        if attack == "respawn": world.task["instances"][0]["guid"]="replacement-instance"
        if attack == "controller-drift": record["guard"]["controller"]["selection_id"]="7"*32
        if attack == "target-drift": record["pending"]["target"]["selection_id"]="7"*32
        if attack == "forged-finalized": record["pending"]["retirement"]["writer_cohort"]["finalized"]=True
        plant(manager, record)
    if attack == "digest":
        record=manager.read()
        with pytest.raises(install.InstallationError,match="DIGEST"):
            manager.continue_v2_rollout(operation_id=record["pending"]["id"],phase="suppress-writers",
                expected_revision=record["guard"]["revision"],expected_control_sha256="0"*64)
    else:
        with pytest.raises((install.InstallationError,install.windows.WindowsInstallationError,ValueError,RuntimeError)):
            m7_phase(manager,"suppress-writers")
    assert path.read_bytes()==raw
    assert len(world.stop_calls) == (1 if attack == "timeout" else 0)


def test_g1_action_effect_before_accounting_resumes_from_fresh_absence(m7_control,tmp_path,monkeypatch):
    manager,world,path = _g1_live_control(m7_control,tmp_path,monkeypatch)
    stop=world.stop
    def interrupted(*args): stop(*args);raise SystemExit()
    manager.scheduler.stop_instance=interrupted
    with pytest.raises(SystemExit):m7_phase(manager,"suppress-writers")
    assert manager.read()["pending"]["retirement"]["writer_cohort"]["members"][0]["outcome"]=="STOP_INTENT"
    assert not world.live
    assert m7_phase(manager,"suppress-writers")["old_writer_gone"]
    assert len(world.stop_calls)==1


def test_g1_multi_member_partial_exit_resumes_exact_remaining_member(m7_control,tmp_path,monkeypatch):
    import subprocess
    manager,world,path=_g1_live_control(m7_control,tmp_path,monkeypatch)
    tasks=m7_control[4];first=world.identity['pid'];second=first+1
    identities={first:dict(world.identity),second:{**world.identity,'pid':second,'creation_time':123457}}
    argv={first:world.argv,second:[str(world.executable),'-m','console_runtime.resident']}
    tasks['EMH-Console-Watchdog']=copy.deepcopy(world.task)
    tasks['EMH-Console-Watchdog']['instances']=[{'guid':'second','engine_pid':second,'state':4}]
    tasks['EMH-Console-Watchdog']['actions'][0]['arguments']=argv[second][1:]
    live={first,second};stops=[]
    original_handle=install.windows.ProcessHandle
    class Handle:
        def __new__(cls,pid):
            if pid==os.getpid():return original_handle(pid)
            return super().__new__(cls)
        def __init__(self,pid):
            self.pid=pid
            if pid not in live:raise install.windows.ProcessNotRunning()
        def identity(self):return identities[self.pid]
        def exited(self,wait_ms=0):return self.pid not in live
        def __enter__(self):return self
        def __exit__(self,*args):pass
    monkeypatch.setattr(install.windows,'ProcessHandle',Handle)
    monkeypatch.setattr(install.windows,'writer_process_rows',lambda candidate_pids:[{'pid':pid,
        'executable':str(world.executable)} for pid in sorted(live & set(candidate_pids))])
    monkeypatch.setattr(install.windows,'process_details',lambda pid,project=None:
        project(argv[pid]) if project else {'argv':argv[pid],'parent_pid':0})
    monkeypatch.setattr(install.windows,'cold_listener_pids',lambda port:[first] if port==19192 and first in live else [])
    def stop(name,identity,instance):
        task=tasks[name];assert task['identity']==identity and task['instances'][0]['guid']==instance
        pid=task['instances'][0]['engine_pid'];live.remove(pid);stops.append(pid)
        task.update(instances=[],state=3)
    manager.scheduler.stop_instance=stop
    save=manager.save
    def cut(record, **kwargs):
        save(record, **kwargs)
        members=record['pending']['retirement']['writer_cohort']['members']
        if [m['outcome'] for m in members]==['EXIT_OBSERVED','PLANNED']:raise SystemExit()
    monkeypatch.setattr(manager,'save',cut)
    with pytest.raises(SystemExit):m7_phase(manager,'suppress-writers')
    assert live=={second} and stops==[first]
    monkeypatch.setattr(manager,'save',save)
    assert m7_phase(manager,'suppress-writers')['old_writer_gone']
    assert stops==[first,second] and not live and path.read_bytes()==b''


def test_g1_consumers_quiesce_bound_tunnel_before_generation_migration(m7_control,tmp_path,monkeypatch):
    manager,world,path=_g1_live_control(m7_control,tmp_path,monkeypatch)
    tasks=m7_control[4]
    tasks['EMH-MCP-Tunnel']=tasks.pop('EMH-Console-Autostart')
    args=['-m','console_runtime.tunnel_resident','--profile','synthetic']
    world.argv=[str(world.executable),*args];world.task['actions'][0]['arguments']=args
    monkeypatch.setattr(install.windows,'cold_listener_pids',lambda port:[])
    seen=[];classify=install.writers.cohort
    def observe(snapshot):
        result=classify(snapshot);seen.append([(m.pid,m.role,m.authoritative) for m in result]);return result
    monkeypatch.setattr(install.writers,'cohort',observe)
    def stop_tunnel(name, identity, instance):
        assert name == "EMH-MCP-Tunnel"
        assert identity == world.task["identity"]
        assert instance == "synthetic-instance"
        world.live = False
        world.task.update(instances=[], state=3)
        world.stop_calls.append((name, identity, instance))
    manager.scheduler.stop_instance = stop_tunnel
    result = m7_phase(manager,'suppress-writers')
    assert result['old_writer_gone'] and result['ingress']['role']=='UNKNOWN_INGRESS'
    assert not result['ingress']['blocks_writer_quiescence']
    assert not world.live and len(world.stop_calls)==1 and not tasks['EMH-MCP-Tunnel']['enabled']
    monkeypatch.setattr(install.windows,'boot_identity',lambda:'boot-after')
    m7_phase(manager,'recover-cold')
    m7_phase(manager,'migrate-controller-task')
    # Activation may proceed past residue classification; stop before launching
    # any application. This is an injected downstream boundary, not a verdict.
    monkeypatch.setattr(manager,'_verify_stores',lambda selected:(_ for _ in ()).throw(RuntimeError('after-residue')))
    with pytest.raises(RuntimeError,match='after-residue'):m7_phase(manager,'activate')
    assert len(seen)>=5 and all(row==seen[0] for row in seen)
    assert seen[0]==[]


@pytest.mark.parametrize("ingress_error", [False, True])
def test_g1_tunnel_unknown_fails_closed_after_writer_stop(m7_control, tmp_path, monkeypatch, ingress_error):
    from test_windows_installation import g1_legacy_shape
    from test_candidate_store_write_fence import create
    from console_runtime.candidate_store import CandidateStore
    manager, world, path = _g1_live_control(m7_control, tmp_path, monkeypatch)
    g1_legacy_shape(world, monkeypatch)
    tasks = m7_control[4]
    tunnel_pid = world.identity["pid"] + 9
    tasks["EMH-MCP-Tunnel"] = {"state":4, "enabled":True, "instances":[
        {"guid":"untrusted-ingress", "engine_pid":tunnel_pid, "state":4}]}
    original = path.read_bytes(); queried=[]; observe=manager.scheduler.observe
    def task_observation(name):
        queried.append(name)
        if name=="EMH-MCP-Tunnel" and ingress_error:
            raise install.windows.WindowsInstallationError("CROSS_USER_WRITABLE_PATH")
        return observe(name)
    manager.scheduler.observe=task_observation
    def rejected(*args,**kwargs): raise install.windows.WindowsInstallationError("CROSS_USER_WRITABLE_PATH")
    monkeypatch.setattr(install.windows,"bound_module_origin",rejected)
    code = ("TUNNEL_OBSERVATION_UNAVAILABLE" if ingress_error
            else "TUNNEL_TASK_IDENTITY_UNKNOWN")
    with pytest.raises(install.InstallationError, match=code):
        m7_phase(manager,"suppress-writers")
    assert queried.count("EMH-MCP-Tunnel")==1
    assert not tasks["EMH-MCP-Tunnel"].get("identity")
    assert path.read_bytes()==original


@pytest.mark.parametrize("phase", ["pre-stop", "wait", "final"])
@pytest.mark.parametrize("port", [8787, 8790])
def test_g1_new_rogue_listener_is_not_lost_during_suppression(m7_control,tmp_path,monkeypatch,phase,port):
    from test_windows_installation import g1_legacy_shape
    manager,world,path=_g1_live_control(m7_control,tmp_path,monkeypatch)
    g1_legacy_shape(world,monkeypatch)
    original=path.read_bytes();rogue_pid=world.identity["pid"]+20; rogue_live=[]
    rows=install.windows.writer_process_rows; listeners=install.windows.cold_listener_pids
    def census(candidate_pids):
        result=rows(candidate_pids)
        if rogue_live and rogue_pid in candidate_pids:result.append({"pid":rogue_pid,"executable":None})
        return result
    monkeypatch.setattr(install.windows,"writer_process_rows",census)
    monkeypatch.setattr(install.windows,"cold_listener_pids",lambda p:
        [rogue_pid] if rogue_live and p==port else listeners(p))
    save=manager.save
    def checkpoint(record, **kwargs):
        save(record, **kwargs)
        state=record['pending']['retirement'].get('writer_cohort')
        if not state:return
        outcome=state['members'][0]['outcome']
        if phase=='pre-stop' and outcome=='STOP_INTENT' or phase=='final' and outcome=='EXIT_OBSERVED':
            rogue_live.append(True)
    monkeypatch.setattr(manager,'save',checkpoint)
    original_handle=install.windows.ProcessHandle
    class Handle:
        def __init__(self,pid):self.inner=original_handle(pid)
        def identity(self):return self.inner.identity()
        def exited(self,wait_ms=0):
            if phase=='wait' and wait_ms:rogue_live.append(True)
            return self.inner.exited(wait_ms)
        def __enter__(self):return self
        def __exit__(self,*args):return self.inner.__exit__(*args)
    monkeypatch.setattr(install.windows,'ProcessHandle',Handle)
    with pytest.raises(install.InstallationError,match='CHANGED_OR_UNKNOWN'):
        m7_phase(manager,'suppress-writers')
    assert rogue_live and len(world.stop_calls)==(0 if phase=='pre-stop' else 1)
    assert path.read_bytes()==original
    assert manager.read()['pending']['stage']=='writer_suppression_pending'


def _g1_protected_control(monkeypatch):
    """Only this owned-process fixture uses the explicit, qualified run root.

    pytest still owns its ordinary tmp_path; no protected object descends from
    it. The parameter is a locator, never an exemption from the real guards.
    """
    import uuid
    root = Path(os.environ["EMH_G1_TEST_ROOT"])
    try:
        with install.windows.path_guard(root): pass
        world = root / "ctl" / ("c" + uuid.uuid4().hex[:8])
        install.windows.protect_new_directory(world)
        for relative in ("control", "control/artifacts", "control/artifacts/" + "a" * 64,
                         "data", "data/console", "data/console/run", "profile", "tmp", "source"):
            install.windows.protect_new_directory(world / relative)
        control = world / "control"; run = world / "data/console/run"
        artifact = control / "artifacts" / ("a" * 64)
        selected = {"selection_id": "b" * 32, "artifact": {"archive_sha256": "a" * 64,
            "manifest_sha256": "c" * 64}, "layout": "legacy",
            "roots": {"install_root": str(artifact), "resource_root": str(artifact),
                "data_root": str(world / "data"), "runtime_root": str(run), "config_root": str(run)},
            "task_name": "ISOLATED-TASK", "task_identity": "d" * 64, "port": 19191,
            "delegation_mode": "MANUAL", "projection_restore": False, "release_order": 1,
            "locator_path": str(world / "locator.json")}
        original = {"version": install.VERSION, "owner_sid": install.windows.current_sid(),
            "current": selected, "pending": None, "release_floor": 1}
        manager = install.Installation(control, scheduler=object())
        with manager.locked():
            manager.save(original,
                         intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        for key, value in {"USERPROFILE": world / "profile", "HOME": world / "profile",
                "LOCALAPPDATA": world / "profile", "TEMP": world / "tmp", "TMP": world / "tmp",
                "EMH_CONTROL_ROOT": control, "EMH_DATA_ROOT": world / "data",
                "EMH_RUN_DIR": run, "EMH_RUNTIME_ROOT": run, "EMH_CONFIG_ROOT": run,
                "EMH_CANONICAL_ROOT": world / "data/canonical-main",
                "EMH_READMODEL_DIR": world / "data/readmodel"}.items():
            monkeypatch.setenv(key, str(value))
        return world, _m7_rollout_control(world, monkeypatch, (manager, run / "candidates.jsonl", original))
    except Exception as exc:
        pytest.exit("G1_FIXTURE_QUALIFICATION_FAILED: " + str(exc), returncode=2)


def _g1_fixture_admission(world, manager, runtime, script):
    import hashlib, win32security
    observations=[]
    try:
        for path in (world, manager.root, runtime, world / "profile", world / "tmp", world / "data/console/run"):
            with install.windows.path_guard(path) as chain:
                rows=[]
                for name, device, inode in chain:
                    sd=win32security.GetNamedSecurityInfo(name,win32security.SE_FILE_OBJECT,
                        win32security.OWNER_SECURITY_INFORMATION|win32security.DACL_SECURITY_INFORMATION)
                    rows.append({"path":name,"device":device,"inode":inode,
                        "sddl":win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd,1,5)})
                observations.append({"path":str(path),"result":"PASS","chain":rows})
        for path in (runtime / "pythonw.exe", script, manager.root / install.RECORD):
            with install.windows.path_guard(path):pass
        assert Path(os.environ["EMH_CONTROL_ROOT"]) == manager.root
        assert runtime == manager.root / "artifacts" / manager.read()["current"]["artifact"]["archive_sha256"]
        body={"paths":observations,"subject":install.windows.current_sid(),
            "token_profile":str(install.windows.current_profile_directory()),
            "environment":{key:os.environ[key] for key in ("USERPROFILE","TEMP","TMP","EMH_CONTROL_ROOT","EMH_DATA_ROOT","EMH_RUN_DIR")},
            "script":str(script),"interpreter":str(runtime / "pythonw.exe"),
            "actual_import":install.__file__,"import_sha256":hashlib.sha256(Path(install.__file__).read_bytes()).hexdigest()}
        (world / "fixture-admission.json").write_text(json.dumps(body,indent=2))
    except Exception as exc:
        (world / "fixture-admission-failed.json").write_text(json.dumps({"error":str(exc),"paths":observations}))
        pytest.exit("G1_FIXTURE_QUALIFICATION_FAILED: " + str(exc), returncode=2)


@pytest.mark.parametrize("cut", ["resolved", "stop-intent", "effect-before-accounting", "exit-accounted"])
def test_g1_real_external_controllers_resume_owned_gateway(monkeypatch,cut):
    """Real handles, file persistence and process death; only Task/WMI row input
    and artifact verification are adapters here. Materialized _carrier is a
    separate artifact gate, not claimed by this synthetic Selection fixture.
    """
    import hashlib,subprocess,time,zipfile
    tmp_path, control = _g1_protected_control(monkeypatch)
    manager,path,original,proposal,tasks,calls=control
    import win32api, win32security
    token=win32security.OpenProcessToken(win32api.GetCurrentProcess(),8)
    try: real_sid=win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token,1)[0])
    finally: token.Close()
    monkeypatch.setattr(install.windows,"current_sid",lambda:real_sid)
    inputs=Path('D:/EMH-Evidence/timeout-replay-runtime-3ba062c/inputs')
    manifest=json.loads((ROOT/'runtime/private_runtime_manifest.json').read_text())
    archive=inputs/manifest['python']['archive_filename']
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==manifest['python']['sha256']
    runtime=Path(original['current']['roots']['install_root'])
    with zipfile.ZipFile(archive) as packed:packed.extractall(runtime)
    program='''import json,pathlib,socket,sys,time,os
root=pathlib.Path(sys.argv[1]);sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen()
ready_temp=root/('ready-'+str(os.getpid())+'-'+str(time.time_ns())+'.tmp')
ready_temp.write_text(json.dumps({'pid':os.getpid(),'port':sock.getsockname()[1]}))
os.replace(ready_temp,root/'ready.json')
while not (root/'gateway-stop.request').exists() and not (root/'owned-exit').exists():time.sleep(.01)
sock.close()
'''
    gateway_script=tmp_path/'synthetic_gateway.py';gateway_script.write_text(program)
    run=Path(original['current']['roots']['runtime_root'])
    argv=[str(runtime/'pythonw.exe'),'-I','-B',str(gateway_script),str(run)]
    _g1_fixture_admission(tmp_path, manager, runtime, gateway_script)
    child=subprocess.Popen(argv,cwd=tmp_path)
    try:
        deadline=time.monotonic()+5
        while not (run/'ready.json').exists() and time.monotonic()<deadline:time.sleep(.01)
        ready=json.loads((run/'ready.json').read_text())
        with install.windows.ProcessHandle(child.pid) as handle:identity=handle.identity()
        original['owner_sid']=real_sid
        selected=original['current']
        selected['roots'].update(install_root=str(runtime),resource_root=str(runtime))
        selected['port']=ready['port']
        plant(manager, original)
        task=tasks['ISOLATED-TASK']
        task.update(principal=real_sid,definition_security_valid=True,actions=[{'type':0,'path':argv[0],'arguments':argv[1:],'cwd':str(tmp_path)}],
            instances=[{'guid':'owned-gateway-instance','engine_pid':child.pid,'state':4}],state=4)
        legacy={'version':install.VERSION,'selection_id':selected['selection_id'],
            'incarnation':'1'*32,'process':identity}
        install.atomic_record(manager.root/install.RUNTIME_RECORD,legacy)
        proposal['expected_v1_sha256']=install.artifacts.digest_file(manager.root/install.RECORD)
        manager.prepare_v2_rollout(**proposal)
        (tmp_path/'tasks.json').write_text(json.dumps(tasks))
        config={'repo':str(ROOT),'control':str(manager.root),'tasks':str(tmp_path/'tasks.json'),
            'run':str(run),'identity':identity,'argv':argv,'port':ready['port'],'events':str(tmp_path/'events.jsonl')}
        (tmp_path/'config.json').write_text(json.dumps(config))
        controller_program=r'''
import json,os,pathlib,sys,time
config=json.loads(pathlib.Path(sys.argv[1]).read_text());cut=sys.argv[2]
repo=pathlib.Path(config['repo']);sys.path[:0]=[str(repo/'console'),str(repo)]
from console_runtime import installation as install
from console_runtime import windows_installation as windows
with windows.ProcessHandle(os.getpid()) as self_handle:controller_identity=self_handle.identity()
def event(kind,**facts):
    with open(config['events'],'a') as output:output.write(json.dumps(dict(kind=kind,controller_pid=os.getpid(),controller_identity=controller_identity,**facts))+'\n')
def alive():
    try:
        with windows.ProcessHandle(config['identity']['pid']) as handle:
            assert handle.identity()==config['identity'];return not handle.exited()
    except windows.ProcessNotRunning:return False
class Tasks:
    def observe(self,name):
        task=json.loads(pathlib.Path(config['tasks']).read_text()).get(name)
        if task and task['instances'] and not alive():task.update(instances=[],state=3)
        return task
    def enable(self,name,identity,enabled):
        tasks=json.loads(pathlib.Path(config['tasks']).read_text())
        assert tasks[name]['identity']==identity
        tasks[name]['enabled']=enabled
        install.atomic_record(config['tasks'],tasks);event('task-disabled',task=name)
    def stop_instance(self,*args):raise AssertionError('Gateway must use graceful request')
def rows(candidate_pids):
    if not alive():return []
    assert config['identity']['pid'] in candidate_pids
    return [{'pid':config['identity']['pid'],'name':'pythonw.exe',
        'executable':config['argv'][0]}]
windows.writer_process_rows=rows  # Explicit owned population; no host scan.
owned_listeners=windows.cold_listener_pids
windows.cold_listener_pids=lambda port:owned_listeners(port) if port==config['port'] else []
manager=install.Installation(config['control'],scheduler=Tasks())
manager._carrier=lambda selection:None  # Synthetic artifact adapter only, NOT protected-carrier evidence.
original_save=manager.save
def save(record,**kwargs):
    # C2B: the sanctioned writer now requires an explicit intent, so this observer
    # forwards it verbatim. It still only observes, and it neither forges nor withholds
    # the keyword, so the product's own authorization remains the thing under test.
    original_save(record,**kwargs)
    state=record['pending']['retirement'].get('writer_cohort')
    outcome=state and state['members'][0]['outcome']
    event('persist',stage=record['pending']['stage'],outcome=outcome,revision=record['guard']['revision'])
    if ((cut=='resolved' and state and outcome=='PLANNED')
        or (cut=='stop-intent' and outcome=='STOP_INTENT')
        or (cut=='exit-accounted' and outcome=='EXIT_OBSERVED')):os._exit(23)
manager.save=save
original_atomic=install.atomic_record
def atomic(path,body,**kwargs):
    # C2A: the sanctioned writer presents a module-private capability to the real
    # `atomic_record`.  This shim only observes; it forwards the keyword to the
    # real guarded function, so it can neither forge nor satisfy the capability.
    original_atomic(path,body,**kwargs)
    if pathlib.Path(path).name=='gateway-stop.request':
        event('graceful-request',identity=body['process'])
        if cut=='effect-before-accounting':
            with windows.ProcessHandle(body['process']['pid']) as handle:
                assert handle.exited(5000)
            os._exit(23)
install.atomic_record=atomic
record=manager.read();event('reload',operation=record['pending']['id'],live=alive())
try:
    result=manager.continue_v2_rollout(operation_id=record['pending']['id'],phase='suppress-writers',
        expected_revision=record['guard']['revision'],expected_control_sha256=install.artifacts.digest_file(manager.root/install.RECORD))
    event('completed',result=result,live=alive());print(json.dumps(result))
except install.InstallationError as exc:
    event('blocked',code=exc.code);print(exc.code);sys.exit(28)
'''
        script=tmp_path/'controller.py';script.write_text(controller_program)
        def invoke(label,where):
            command=[sys.executable,'-I','-B',str(script),str(tmp_path/'config.json'),where]
            _g1_fixture_admission(tmp_path, manager, runtime, script)
            result=subprocess.run(command,cwd=tmp_path,capture_output=True,text=True,timeout=15)
            (tmp_path/(label+'.json')).write_text(json.dumps({'command':command,'exit_code':result.returncode,
                'stdout':result.stdout,'stderr':result.stderr}))
            return result
        first=invoke('controller-1',cut)
        assert first.returncode==23,first.stderr
        second=invoke('controller-2','resume')
        if cut=='stop-intent':
            assert second.returncode==28 and 'OUTCOME_PENDING' in second.stdout,second.stderr
            assert not (run/'gateway-stop.request').exists()
            (run/'owned-exit').write_text('independent owned exit, no stop replay')
            assert child.wait(timeout=5)==0
            second=invoke('controller-3','resume')
        assert second.returncode==0,second.stderr
        assert child.wait(timeout=5)==0
        events=[json.loads(line) for line in (tmp_path/'events.jsonl').read_text().splitlines()]
        assert len({item['controller_pid'] for item in events})>=2
        assert events[-1]['kind']=='completed' and events[-1]['live'] is False
        assert sum(item['kind']=='graceful-request' for item in events)==(0 if cut=='stop-intent' else 1)
        assert path.read_bytes()==b''
        assert manager.read()['pending']['stage']=='cold_pending_reboot'
    finally:
        (run/'owned-exit').touch(exist_ok=True)
        child.wait(timeout=5)


LEGACY_COMMIT = "b9c7e7af4f897c4753c4594625639e8a400c33a7"


def _rollback_containment(control, monkeypatch):
    """Drive the isolated control to the operator state `containment` with a real V2 store.

    `pending["before"]` on this fixture is the exact OLD_B artifact, so under the
    Model D owner ruling every production rollback surface over it must DENY.
    """
    from console_runtime import candidate_store as stores
    from test_candidate_store_write_fence import create, writable
    manager, path, original, proposal, tasks, calls = control
    writable(manager)
    create(stores.CandidateStore(path))
    raw = path.read_bytes()
    plant(manager, original)
    proposal["expected_v1_sha256"] = install.artifacts.digest_file(manager.root / install.RECORD)
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["pending"]["stage"] = "containment"
    plant(manager, record)
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "INSTALLED_STOPPED"})
    # Only the artifact *verification* is synthetic here; the gate itself is not.
    monkeypatch.setattr(install.artifacts, "verify_directory",
        lambda *args, **kwargs: {"source": {"commit": LEGACY_COMMIT}})
    assert record["pending"]["before"]["artifact"] == original["current"]["artifact"], \
        "Model D fixture must bind the OLD_B artifact as the pending rollback source"
    return manager, path, raw, calls


def _control_fingerprint(manager, path):
    """Everything a production rollback mutation would have to change."""
    return (path.read_bytes(), (manager.root / install.RECORD).read_bytes())

def _old_b_policy_denies_rollback(policy):
    """The stated product policy, read from an authoritative status surface."""
    old_b = policy["OLD_B"]
    return (old_b["production_target"] is False
            and old_b["reason"] == install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET
            and old_b["commit"] == install.EXACT_LEGACY_COMMIT
            and old_b["forbidden_role"] == "production rollback generation")



@pytest.mark.parametrize("attack", [None, "digest", "selection", "old", "production", "operation"])
def test_m7_guard_binding_and_busy_old_owner(m7_control, attack):
    manager, path, original, proposal, tasks, calls = m7_control
    if attack == "digest": proposal["expected_v1_sha256"] = "0" * 64
    if attack == "selection": proposal["expected_selection_id"] = "0" * 32
    if attack == "old": proposal["old_artifact"] = {}
    if attack == "production": proposal["production"] = {}
    if attack == "operation": proposal["operation_id"] = "not-an-operation"
    lock = install.WriterLock(str(manager.root / "runtime-owner"))
    lock.acquire()
    try:
        if attack:
            with pytest.raises(install.InstallationError): manager.prepare_v2_rollout(**proposal)
            assert manager.read() == original
        else:
            manager.prepare_v2_rollout(**proposal)
            record = manager.read()
            assert record["version"] == install.VERSION_V2
            assert record["guard"]["controller"]["artifact"] == proposal["controller_artifact"]
            assert record["guard"]["mode"] == "WRITE_BLOCKED"
            assert record["pending"]["stage"] == "guard_prepared"
    finally:
        lock.release()
    assert calls == [] and path.read_bytes() == b""


@pytest.mark.parametrize("when", ["before", "after"])
def test_m7_guard_atomic_crash(m7_control, monkeypatch, when):
    manager, _, original, proposal, _, _ = m7_control
    save = manager.save
    def crash(record, **kwargs):
        if when == "after": save(record, **kwargs)
        raise OSError("atomic publication crash")
    monkeypatch.setattr(manager, "save", crash)
    with pytest.raises(OSError): manager.prepare_v2_rollout(**proposal)
    actual = manager.read()
    if when == "before": assert actual == original
    else:
        assert actual["version"] == install.VERSION_V2
        assert actual["guard"]["mode"] == "WRITE_BLOCKED"
        assert actual["pending"]["id"] == proposal["operation_id"]


def test_m7_suppression_cold_migration_and_phase_skips(m7_control, monkeypatch):
    manager, _, _, proposal, tasks, calls = m7_control
    manager.prepare_v2_rollout(**proposal)
    for phase in ("recover-cold", "migrate-controller-task", "activate", "admit-first-write"):
        with pytest.raises(install.InstallationError, match="TRANSITION"):
            m7_phase(manager, phase)
    result = m7_phase(manager, "suppress-writers")
    assert [call[1] for call in calls] == ["EMH-Console-Watchdog", "EMH-Console-Autostart", "ISOLATED-TASK"]
    assert result["old_writer_gone"] and not result["reboot_executed"]
    assert result["journal_quiescence_proven"] is False
    with pytest.raises(install.InstallationError, match="NEW_BOOT"):
        m7_phase(manager, "recover-cold")
    monkeypatch.setattr(install.windows, "boot_identity", lambda: "boot-after")
    assert m7_phase(manager, "recover-cold")["application_start"] is False
    assert manager.plan()["effect_classification"] == "BEFORE_MATCH"
    assert m7_phase(manager, "migrate-controller-task")["enabled"] is False
    assert calls[-3:] == [
        ("register", "ISOLATED-TASK", False),
        ("register", install.CONSOLE_TASK, False),
        ("register", install.TUNNEL_TASK, False),
    ]
    assert manager.read()["pending"]["id"] == proposal["operation_id"]
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


def test_m7_control_recovery_preserves_root_operation_and_does_not_start(m7_control, monkeypatch):
    manager, _, _, proposal, _, calls = m7_control
    manager.prepare_v2_rollout(**proposal)
    m7_phase(manager, "suppress-writers")
    record = manager.read()
    record["pending"]["stage"] = "containment"
    plant(manager, record)
    before_calls = list(calls)
    result = m7_phase(manager, "recover-control")
    assert result["activation_authorized"] is False
    assert calls == before_calls
    assert manager.read()["pending"]["id"] == proposal["operation_id"]
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


@pytest.mark.parametrize("attack", ["absent", "source", "8790", "8787", "owner", "task", "legacy-live"])
def test_m7_cold_residue_blocks(m7_control, monkeypatch, attack):
    manager, _, original, proposal, tasks, _ = m7_control
    legacy = {"version": install.VERSION, "selection_id": original["current"]["selection_id"],
        "incarnation": "1" * 32, "process": {"pid": 888, "creation_time": 11,
            "executable": str(manager.root / "old.exe"), "owner_sid": "synthetic-owner"}}
    install.atomic_record(manager.root / install.RUNTIME_RECORD, legacy)
    manager.prepare_v2_rollout(**{**proposal, "expected_v1_sha256": install.artifacts.digest_file(manager.root / install.RECORD)})
    m7_phase(manager, "suppress-writers")
    monkeypatch.setattr(install.windows, "boot_identity", lambda: "boot-after")
    real_handle = install.windows.ProcessHandle
    def absent(pid):
        if pid == os.getpid(): return real_handle(pid)
        raise install.windows.ProcessNotRunning()
    monkeypatch.setattr(install.windows, "ProcessHandle", absent)
    if attack == "source":
        monkeypatch.setattr(install.windows, "listener_pids", lambda port: [90000001] if port == 8787 else [])
        monkeypatch.setattr(install.windows, "writer_process_rows", lambda candidate_pids: [
            {"pid": 90000001, "executable": None}])
    if attack in ("8790", "8787"): monkeypatch.setattr(install.windows, "listener_pids", lambda port: [44] if port == int(attack) else [])
    if attack == "task": tasks["EMH-Console-Watchdog"]["enabled"] = True
    if attack == "legacy-live":
        class Live:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def exited(self): return False
        monkeypatch.setattr(install.windows, "ProcessHandle", lambda pid: real_handle(pid) if pid == os.getpid() else Live())
    owner = install.WriterLock(str(manager.root / "runtime-owner"))
    if attack == "owner": owner.acquire()
    try:
        if attack == "absent":
            assert m7_phase(manager, "recover-cold")["application_start"] is False
        else:
            with pytest.raises(install.InstallationError): m7_phase(manager, "recover-cold")
    finally:
        if attack == "owner": owner.release()
    assert install.read_record(manager.root / install.RUNTIME_RECORD) == (None if attack == "absent" else legacy)


def test_m7_suppression_identity_race_does_not_recapture(m7_control):
    manager, _, _, proposal, tasks, calls = m7_control
    manager.prepare_v2_rollout(**proposal)
    def race(name, identity, enabled):
        calls.append(name)
        tasks[name].update(identity="8" * 64, enabled=False)
    manager.scheduler.enable = race
    with pytest.raises(install.InstallationError, match="OWNERSHIP"):
        m7_phase(manager, "suppress-writers")
    with pytest.raises(install.InstallationError, match="OWNERSHIP"):
        m7_phase(manager, "suppress-writers")
    assert calls == ["EMH-Console-Watchdog"]


@pytest.mark.parametrize("attack", ["stage", "kind", "operation", "revision"])
def test_m7_rollout_closed_state_and_operation(m7_control, attack):
    manager, _, _, proposal, _, _ = m7_control
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    if attack in ("stage", "kind"):
        record["pending"][attack] = "invented"
        plant(manager, record)
        with pytest.raises(install.InstallationError): manager.read()
    else:
        with pytest.raises(install.InstallationError):
            manager.continue_v2_rollout(operation_id="0" * 32 if attack == "operation" else proposal["operation_id"],
                phase="suppress-writers", expected_revision=0 if attack == "revision" else 1,
                expected_control_sha256=install.artifacts.digest_file(manager.root / install.RECORD))


def test_m7_g3_admission_is_not_submission(m7_control, monkeypatch):
    from console_runtime.candidate_store import CandidateStore
    manager, path, _, proposal, _, _ = m7_control
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["current"] = copy.deepcopy(record["pending"]["target"])
    record["pending"]["stage"] = "waiting_g3"
    record["guard"]["mode"] = "V2_WRITABLE"
    plant(manager, record)
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "RUNNING"})
    assert manager.status()["status"] == "READY_WAITING_G3"
    assert manager.plan()["effect_classification"] == "WAITING_HUMAN_GATE"
    with pytest.raises(install.InstallationError, match="WRITE_BLOCKED"):
        CandidateStore(path).update("absent", status="READY_FOR_REVIEW")
    result = m7_phase(manager, "admit-first-write", request_fingerprint="a" * 64)
    assert result["receipt_submitted"] is False
    assert path.read_bytes() == b"" and manager.read()["pending"] is not None


@pytest.mark.parametrize("failure", ["runtime", "health"])
def test_m7_g3_report_reobserves_runtime_and_health(m7_control, monkeypatch, failure):
    manager, _, _, proposal, _, _ = m7_control
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["current"] = copy.deepcopy(record["pending"]["target"])
    record["pending"]["stage"] = "waiting_g3"
    record["guard"]["mode"] = "V2_WRITABLE"
    plant(manager, record)
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "RUNNING"})
    ready = manager.status()
    assert ready["runtime"]["status"] == "RUNNING" and ready["health"]["status"] == "OK"
    assert ready["candidate_writes"] == "DENIED"
    if failure == "runtime":
        monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "OWNERSHIP_CONFLICT"})
    else:
        def failed_health(record): raise install.InstallationError("ROLLOUT_HEALTH_NOT_PROVEN")
        monkeypatch.setattr(manager, "_rollout_health", failed_health)
    for result in (manager.status(), manager.plan()):
        assert result["status"] != "READY_WAITING_G3"
        assert result["allowed_next_action"] == "contain" and result["human_gate"] is None
    assert manager.read() == record


def test_m7_status_never_offers_unknown_task_or_corrupt_store_forward_action(m7_control):
    manager, path, _, proposal, tasks, _ = m7_control
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["pending"]["stage"] = "cold_recovered"
    plant(manager, record)
    tasks["ISOLATED-TASK"].update(identity="6" * 64, enabled=False)
    assert manager.plan()["effect_classification"] == "BLOCKED_BY_IDENTITY"
    assert manager.plan()["allowed_next_action"] is None
    record["pending"]["stage"] = "controller_task_migrated"
    plant(manager, record)
    path.write_bytes(b"corrupt\n")
    assert manager.plan()["effect_classification"] == "BLOCKED_BY_PHYSICAL_STORE"
    assert manager.plan()["allowed_next_action"] is None


def test_m7_cli_has_no_arbitrary_method_dispatch():
    import inspect
    source = inspect.getsource(install.main)
    assert "getattr(installation" not in source
    with pytest.raises(SystemExit): install.main(["establish_guard"])


@pytest.mark.parametrize("attack", [None, "archive", "manifest", "existing", "partial", "dirty", "head", "tree", "unregistered", "reparse"])
def test_m7_materialize_only_carrier(tmp_path, monkeypatch, attack):
    import subprocess
    source = tmp_path / "reviewed-source"
    monkeypatch.setattr(install, "__file__", str(source / "console" / "console_runtime" / "installation.py"))
    monkeypatch.setattr(install.sys, "executable", str(source / ".venv" / "Scripts" / "python.exe"))
    root = tmp_path / "control"
    root.mkdir()
    parent = root / "artifacts"
    parent.mkdir()
    archive, digest, manifest = _small_archive(tmp_path)
    card = {"operation_id": "e" * 32, "action": "materialize-reviewed-artifact", "source_root": str(source),
        "commit": "1" * 40, "tree": "2" * 40}
    def run(argv, **kwargs):
        assert argv[:3] == ["git", "-C", str(source)]  # No child/controller process action.
        args = argv[3:]
        assert args[0] != "branch"  # A branch label cannot authorize materialization.
        result = (("wrong" if attack == "head" else card["commit"])
            if args[-1] == "HEAD" and args[0] == "rev-parse"
            else ("wrong" if attack == "tree" else card["tree"])
            if args[-1] == "HEAD^{tree}" else "dirty.py" if attack == "dirty" else "")
        return SimpleNamespace(stdout=result)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    monkeypatch.setattr(install.windows, "assert_acl", lambda *a, **kw: None)
    monkeypatch.setattr(install.windows, "protect_new_directory", lambda path: Path(path).mkdir())
    manager = install.Installation(root, scheduler=object())
    monkeypatch.setattr(manager, "read", lambda: {
        "current": {"roots": {"config_root": str(tmp_path / "config")}}})
    monkeypatch.setattr(install.projects, "load_registry", lambda _root: {
        "project:fixture": {"project_id": "project:fixture"}})
    def project_worktree(_project_id, *, working_dir, run_dir_path):
        if attack == "unregistered":
            raise install.projects.ProjectResolutionError("PROJECT_GIT_ROOT_UNAVAILABLE")
        return {"root": source.resolve()}
    monkeypatch.setattr(install.projects, "validate_project_worktree", project_worktree)
    selection_bytes = b'{"sentinel":"unchanged"}'
    (root / install.RECORD).write_bytes(selection_bytes)
    if attack in ("existing", "partial"):
        (parent / digest).mkdir()
        (parent / digest / "runtime-manifest.json").write_bytes(b"{}")
    if attack == "reparse":
        def refuse(path): raise install.windows.WindowsInstallationError("REPARSE_POINT_REJECTED")
        monkeypatch.setattr(install.windows, "assert_regular", refuse)
    kwargs = dict(archive=str(archive), archive_sha256="0" * 64 if attack == "archive" else digest,
        manifest_sha256="0" * 64 if attack == "manifest" else manifest,
        operation_id="e" * 32, execution_card=card)
    if attack:
        with pytest.raises((install.InstallationError, install.artifacts.ArtifactVerificationError,
                            install.windows.WindowsInstallationError)):
            manager.materialize_reviewed_artifact(**kwargs)
    else:
        assert manager.materialize_reviewed_artifact(**kwargs)["closure"] == "PASS"
        assert manager.materialize_reviewed_artifact(**kwargs)["closure"] == "PASS"
        assert (parent / digest / "python.exe").is_file()
    assert (root / install.RECORD).read_bytes() == selection_bytes


def test_m7_materialize_real_git_registry_source_gate(tmp_path, monkeypatch):
    import subprocess

    source = tmp_path / "reviewed-source"
    implementation = source / "console" / "console_runtime" / "installation.py"
    python = source / ".venv" / "Scripts" / "python.exe"
    implementation.parent.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    implementation.write_text("reviewed source\n", encoding="utf-8")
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
    config = tmp_path / "config"
    config.mkdir()
    registry = config / "project-registry.json"
    registry.write_text(json.dumps({"registry_version": install.projects.PROJECT_REGISTRY_VERSION,
        "projects": {"project:fixture": {"directories": [str(source)]}}}), encoding="utf-8")

    monkeypatch.setattr(install, "__file__", str(implementation))
    monkeypatch.setattr(install.sys, "executable", str(python))
    monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    monkeypatch.setattr(install.windows, "assert_acl", lambda *a, **kw: None)
    root = tmp_path / "control"
    root.mkdir()
    (root / "artifacts").mkdir()
    manager = install.Installation(root, scheduler=object())
    monkeypatch.setattr(manager, "read", lambda: {
        "current": {"roots": {"config_root": str(config)}}})
    monkeypatch.setattr(manager, "locked", lambda **kw: nullcontext())
    monkeypatch.setattr(install, "require_no_migration_claim_on_disk", lambda path: None)
    manifest_source = {"commit": commit, "tree": tree}
    monkeypatch.setattr(install.artifacts, "verify_archive", lambda *a, **kw: {
        "source": manifest_source})
    monkeypatch.setattr(install.artifacts, "materialize", lambda *a, **kw: root / "artifacts" / "fixture")
    card = {"operation_id": "e" * 32, "action": "materialize-reviewed-artifact",
        "source_root": str(source), "commit": commit, "tree": tree}
    kwargs = dict(archive=str(tmp_path / "reviewed.zip"), archive_sha256="1" * 64,
        manifest_sha256="2" * 64, operation_id="e" * 32, execution_card=card)

    assert manager.materialize_reviewed_artifact(**kwargs)["closure"] == "PASS"
    git("branch", "-m", "master")
    assert manager.materialize_reviewed_artifact(**kwargs)["closure"] == "PASS"
    git("branch", "-m", "codex/reviewed-renamed")
    assert manager.materialize_reviewed_artifact(**kwargs)["closure"] == "PASS"

    implementation.write_text("dirty source\n", encoding="utf-8")
    with pytest.raises(install.InstallationError, match="DIRTY_OR_CHANGED"):
        manager.materialize_reviewed_artifact(**kwargs)
    implementation.write_text("reviewed source\n", encoding="utf-8")

    spoofed = dict(card, source_root=str(tmp_path / "other-source"))
    with pytest.raises(install.InstallationError, match="CARRIER_MISMATCH"):
        manager.materialize_reviewed_artifact(**dict(kwargs, execution_card=spoofed))

    manifest_source = {"commit": "f" * 40, "tree": tree}
    with pytest.raises(install.InstallationError, match="ARTIFACT_SOURCE_MISMATCH"):
        manager.materialize_reviewed_artifact(**kwargs)
    manifest_source = {"commit": commit, "tree": tree}

    registry.write_text(json.dumps({"registry_version": install.projects.PROJECT_REGISTRY_VERSION,
        "projects": {}}), encoding="utf-8")
    with pytest.raises(install.InstallationError, match="PROJECT_IDENTITY_UNBOUND"):
        manager.materialize_reviewed_artifact(**kwargs)
    registry.write_text(json.dumps({"registry_version": install.projects.PROJECT_REGISTRY_VERSION,
        "projects": {"project:fixture": {"directories": [str(source)]}}}), encoding="utf-8")

    git("branch", "-m", "master")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "new head")
    with pytest.raises(install.InstallationError, match="DIRTY_OR_CHANGED"):
        manager.materialize_reviewed_artifact(**kwargs)
    assert git("rev-parse", "HEAD^{tree}") == tree


@pytest.mark.parametrize("physical", ["legacy", "v2", "partial", "corrupt", "old-gate-fail", "probe-mutation"])
def test_m7_rollback_surface_gates(m7_control, monkeypatch, physical):
    """Model D: no physical store class, gate result or crash history admits OLD_B.

    The physical class is still forced here so the denial is proved to be
    independent of every input the old surface used to branch on.
    """
    from console_runtime import candidate_store_maintenance as maintenance, candidate_store as stores
    from test_candidate_store_write_fence import create, writable
    manager, path, original, proposal, _, calls = m7_control
    writable(manager)
    create(stores.CandidateStore(path))
    raw = path.read_bytes()
    plant(manager, original)
    proposal["expected_v1_sha256"] = install.artifacts.digest_file(manager.root / install.RECORD)
    manager.prepare_v2_rollout(**proposal)
    record = manager.read()
    record["pending"]["stage"] = "containment"
    plant(manager, record)
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "INSTALLED_STOPPED"})
    monkeypatch.setattr(install.artifacts, "verify_directory", lambda *a, **kw: {"source": {"commit": LEGACY_COMMIT}})
    if physical == "legacy": path.write_bytes(maintenance.flatten_bytes(raw))
    if physical == "partial": path.write_bytes(raw + b'{"_candidate_store_record":')
    if physical == "corrupt": path.write_bytes(b"corrupt\n")
    before = path.read_bytes()
    actions = []
    flatten, replace = maintenance.flatten_bytes, maintenance.replace_flattened
    def counted_flatten(raw):
        actions.append("flatten")
        return flatten(raw)
    def counted_replace(*args, **kwargs):
        actions.append("replace")
        return replace(*args, **kwargs)
    def gate(selection, payload):
        actions.append("real-old-gate")
        assert path.read_bytes() == payload
        assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
        assert install.windows.writer_lock_active(Path(record["guard"]["production"]["lock_root"]) / "writer.lock")
        if physical == "old-gate-fail": raise install.InstallationError("REAL_OLD_GATE_FAILED")
        if physical == "probe-mutation": path.write_bytes(payload + b"\n")
    monkeypatch.setattr(maintenance, "flatten_bytes", counted_flatten)
    monkeypatch.setattr(maintenance, "replace_flattened", counted_replace)
    monkeypatch.setattr(manager, "_real_old_gate", gate)
    control = _control_fingerprint(manager, path)
    assert manager.plan()["allowed_next_action"] is None
    for phase in ("rollback", "rollback-prepare"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
    # No flatten, no replacement, no old-writer probe, no scheduler action, no write.
    assert actions == []
    assert calls == []
    assert _control_fingerprint(manager, path) == control
    current = manager.read()
    assert current["guard"]["mode"] == "WRITE_BLOCKED"
    assert current["guard"]["operation"] is None
    assert current["pending"]["stage"] == "containment"
    assert "rollback_prepared" not in current["pending"]["retirement"]
    assert path.read_bytes() == before


def test_r1_model_d_denies_rollback_before_any_production_mutation(m7_control, monkeypatch):
    """Attacks D and E: prepare AND direct activation deny before production mutation."""
    from console_runtime import candidate_store_maintenance as maintenance
    from console_runtime.candidate_store import CandidateStore
    from test_candidate_store_write_fence import create
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    actions = []
    flatten, replace = maintenance.flatten_bytes, maintenance.replace_flattened
    def counted_flatten(value):
        actions.append("flatten")
        return flatten(value)
    def counted_replace(*args, **kwargs):
        actions.append("replace")
        return replace(*args, **kwargs)
    def gate(selection, payload):
        actions.append("real-old-gate")
        return {"status": "PASS", "input_sha256": install.artifacts.digest_bytes(payload),
                "full_saves": 1}
    monkeypatch.setattr(maintenance, "flatten_bytes", counted_flatten)
    monkeypatch.setattr(maintenance, "replace_flattened", counted_replace)
    monkeypatch.setattr(manager, "_real_old_gate", gate)
    before = _control_fingerprint(manager, path)
    revision = manager.read()["guard"]["revision"]
    plan = manager.plan()
    assert plan["allowed_next_action"] is None
    assert plan["stage"] == "containment"
    assert _old_b_policy_denies_rollback(plan["rollback_policy"])
    for phase in ("rollback-prepare", "rollback"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET) as denied:
            m7_phase(manager, phase)
        assert denied.value.code == install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET
    # No mutation, no activation, no writer probe, no scheduler enable/start.
    assert actions == [] and calls == []
    assert _control_fingerprint(manager, path) == before
    record = manager.read()
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    assert record["guard"]["revision"] == revision
    assert record["guard"]["operation"] is None
    assert record["pending"]["stage"] == "containment"
    assert record["pending"]["before"] == m7_control[2]["current"]
    assert record["pending"]["target"] != record["pending"]["before"]
    assert "rollback_prepared" not in record["pending"]["retirement"]
    # The Candidate Store was never flattened: still the exact v2 chain bytes.
    observed = maintenance.observe_store(path)
    assert observed["physical_class"] == maintenance.VALID_CHAIN
    assert observed["legacy_safe"] is False
    assert path.read_bytes() == raw
    # Reads still work; nothing about the denial fenced the store.
    CandidateStore(path, read_only=True).all()
    with pytest.raises(install.InstallationError):
        create(CandidateStore(path))


@pytest.mark.parametrize("mode,allow", [
    ("recovery-required", {"rollback": "OLD_B", "rollback-prepare": "OLD_B"}),
    ("rollback-post-write-bound", {"contain": "TRANSITION", "rollback": "OLD_B"}),
    ("rollback-prepared-stale-token", {"contain": "TRANSITION", "rollback": "OLD_B",
                                       "rollback-prepare": "OLD_B"}),
    ("controller-task-migrated", {"rollback": "OLD_B", "rollback-prepare": "OLD_B"})])
def test_r1_model_d_denies_stale_or_prepared_rollback_state(m7_control, monkeypatch, mode, allow):
    """Attack F: a stale, bound or fabricated prepared state cannot bypass Model D.

    Two independent facts are proved per state: the phase-transition table still
    rejects phases that were never legal, and every legally reachable production
    phase denies OLD_B before that state's own rollback checks can run.
    """
    from console_runtime import candidate_store_maintenance as maintenance
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    actions = []
    flatten, replace = maintenance.flatten_bytes, maintenance.replace_flattened
    def counted_flatten(value):
        actions.append("flatten")
        return flatten(value)
    def counted_replace(*args, **kwargs):
        actions.append("replace")
        return replace(*args, **kwargs)
    def gate(selection, payload):
        actions.append("real-old-gate")
        return {"status": "PASS", "input_sha256": install.artifacts.digest_bytes(payload),
                "full_saves": 1}
    monkeypatch.setattr(maintenance, "flatten_bytes", counted_flatten)
    monkeypatch.setattr(maintenance, "replace_flattened", counted_replace)
    monkeypatch.setattr(manager, "_real_old_gate", gate)
    record = manager.read()
    if mode == "recovery-required":
        record["guard"]["mode"] = "RECOVERY_REQUIRED"
    elif mode == "rollback-post-write-bound":
        record["pending"]["stage"] = "rollback_post_write"
        record["guard"]["operation"] = {"id": record["pending"]["id"],
            "before": maintenance.observe_store(path),
            "expected_after_sha256": install.artifacts.digest_bytes(
                maintenance.flatten_bytes(raw)),
            "expected_physical_class": maintenance.PURE_LEGACY}
        record["guard"]["mode"] = "RECOVERY_REQUIRED"
    elif mode == "rollback-prepared-stale-token":
        # A durable prepared binding that validates structurally but was never
        # re-observed against this store: activation must still not start from it.
        placeholder = b'{"candidate_id":"stale-token-probe"}\n'
        record["pending"]["stage"] = "rollback_prepared"
        record["pending"]["retirement"]["rollback_prepared"] = {
            "operation_id": record["pending"]["id"],
            "store_token": {"store_file_identity": [1, 2],
                "sha256": install.artifacts.digest_bytes(placeholder),
                "bytes": len(placeholder), "rows": 1,
                "physical_class": "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT",
                "last_sequence": 0, "last_record_digest": None},
            "flatten_source_sha256": install.artifacts.digest_bytes(raw),
            "real_old_gate": "PASS"}
        install.validate_rollback_prepared(
            record["pending"]["retirement"]["rollback_prepared"], record["pending"])
    else:
        record["pending"]["stage"] = "controller_task_migrated"
    plant(manager, record)
    before = _control_fingerprint(manager, path)
    reached = []
    for phase in ("rollback", "rollback-prepare", "contain", "suppress-writers"):
        expected = allow.get(phase, "NONE")
        if expected == "NONE":
            with pytest.raises(install.InstallationError,
                               match="ROLLOUT_TRANSITION_REJECTED"):
                m7_phase(manager, phase)
            continue
        if expected == "TRANSITION":
            # Containment stays a reachable transition but is never rollback
            # authority: it must not reach the old binary or the production store.
            m7_phase(manager, phase)
            assert manager.read()["pending"]["stage"] == "containment"
            continue
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
        reached.append(phase)
    assert reached == sorted(key for key, value in allow.items() if value == "OLD_B")
    # The old-writer probe, the replacement path and any start of the old binary
    # stayed unreachable on every state. Containment legitimately disables the
    # controller task, but nothing may ever be enabled or started.
    assert [action for action in actions if action != "flatten"] == []
    assert not any(call[0] == "start" for call in calls)
    assert all(call[0] == "enable" and call[2] is False for call in calls)
    assert path.read_bytes() == raw
    assert manager.read()["guard"]["mode"] != "LEGACY_ACTIVE"
    assert manager.read()["guard"]["mode"] in ("WRITE_BLOCKED", "RECOVERY_REQUIRED")


def test_r1_model_d_denial_precedes_activation_binding_checks(m7_control, monkeypatch):
    """Attack F (direct): the denial outranks prepared-token and closure validation."""
    from console_runtime import candidate_store_maintenance as maintenance
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    actions = []
    monkeypatch.setattr(manager, "_real_old_gate",
        lambda selection, payload: actions.append("real-old-gate"))
    record = manager.read()
    # Activation is directly reachable from `containment`.
    plant(manager, record)
    monkeypatch.setattr(manager, "_legacy_rollback_target",
        lambda pending, guard: pending["before"])
    monkeypatch.setattr(manager, "_require_rollback_generation_closure",
        lambda old: actions.append("closure-gate"))
    for entry in ("_rollback_rollout", "_prepare_rollback_rollout"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            getattr(manager, entry)(record)
    assert actions == [] and calls == []
    assert path.read_bytes() == raw
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    assert manager.read()["pending"]["stage"] == "containment"


@pytest.mark.parametrize("claim", ["bare-manifest", "fabricated-artifact-contract",
                                   "fabricated-host-contract", "closure-stub-supplied"])
def test_r1_model_d_denies_a_fabricated_generation_contract(m7_control, monkeypatch, claim):
    """Attack B: a syntactically valid supplied contract still cannot make OLD_B a target."""
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    manifest = {"source": {"commit": LEGACY_COMMIT}}
    if claim == "fabricated-artifact-contract":
        manifest["production_generation_contract"] = install.generations.build_artifact_contract(
            source={"repository": "Engineering-Memory", "commit": "1" * 40, "tree": "2" * 40},
            files=[{"path": name, "sha256": str(index + 3) * 64, "size": 1}
                   for index, name in enumerate(("console/console_runtime/installation.py",
                       "console/console_runtime/server.py", "console/console_runtime/resident.py",
                       "console/console_runtime/tunnel_resident.py"))],
            application_identity={"fabricated": True})
        # The supplied contract is genuinely admissible generation metadata:
        # only the exact OLD_B commit identity still denies the rollback.
        install.generations.validate_artifact_contract(
            manifest["production_generation_contract"])
    elif claim == "fabricated-host-contract":
        manifest["production_generation_contract"] = {
            "contract_version": install.generations.HOST_CONTRACT_VERSION}
    monkeypatch.setattr(install.artifacts, "verify_directory", lambda *a, **kw: manifest)
    if claim == "closure-stub-supplied":
        # Even a caller-visible stand-in for the generic closure gate cannot help:
        # Model D fires before that gate is ever consulted.
        monkeypatch.setattr(manager, "_require_rollback_generation_closure", lambda old: None)
    before = _control_fingerprint(manager, path)
    for phase in ("rollback-prepare", "rollback"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
    assert calls == []
    assert _control_fingerprint(manager, path) == before
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"


def test_r1_model_d_successful_real_old_gate_does_not_authorize_rollback(m7_control, monkeypatch):
    """Attack C: a PASSing `_real_old_gate` proves only what the probe proves."""
    from console_runtime import candidate_store_maintenance as maintenance
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    actions = []
    monkeypatch.setattr(manager, "_real_old_gate", lambda selection, payload: {
        "status": "PASS", "input_sha256": install.artifacts.digest_bytes(payload),
        "full_saves": 1})
    monkeypatch.setattr(manager, "_require_rollback_generation_closure",
        lambda old: actions.append("closure-gate"))
    monkeypatch.setattr(maintenance, "flatten_bytes",
        lambda value: actions.append("flatten"))
    monkeypatch.setattr(maintenance, "replace_flattened",
        lambda *a, **kw: actions.append("replace"))
    before = _control_fingerprint(manager, path)
    for phase in ("rollback-prepare", "rollback"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
    # Neither the compatibility gate nor the flatten/replace machinery was reached.
    assert actions == []
    assert calls == []
    assert _control_fingerprint(manager, path) == before
    record = manager.read()
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    assert record["guard"]["mode"] != "LEGACY_ACTIVE"
    assert "rollback_prepared" not in record["pending"]["retirement"]


def test_r1_model_d_rollback_prepare_is_recognized_and_denied_at_the_cli(m7_control, monkeypatch, capsys):
    """The operator phase stays a closed, recognized phase; its OLD_B effect is DENIED."""
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    # The CLI must use this fixture's Scheduler facts, never the host COM service.
    monkeypatch.setattr(install.windows, "Scheduler", lambda: manager.scheduler)
    actions = []
    # Earlier control-plane prerequisites are satisfied so that the observed
    # reason code is the rollback-policy denial and not an unrelated gate.
    monkeypatch.setattr(install.Installation, "_carrier", lambda self, selection: None)
    monkeypatch.setattr(install.Installation, "_verify", lambda self, selection: None)
    monkeypatch.setattr(manager, "_real_old_gate",
        lambda selection, payload: actions.append("real-old-gate"))
    record = manager.read()
    control = _control_fingerprint(manager, path)
    code = install.main(["continue-v2-rollout", "--control-root", str(manager.root),
        "--operation-id", record["pending"]["id"], "--phase", "rollback-prepare",
        "--expected-revision", str(record["guard"]["revision"]),
        "--expected-control-sha256",
        install.artifacts.digest_file(manager.root / install.RECORD)])
    denied = json.loads(capsys.readouterr().out)
    assert code == 2
    assert denied["status"] == "BLOCKED"
    assert denied["reason_code"] == install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET
    assert actions == [] and calls == []
    assert _control_fingerprint(manager, path) == control
    current = manager.read()
    assert current["pending"]["stage"] == "containment"
    assert current["guard"]["mode"] == "WRITE_BLOCKED"
    # The phase set stays closed: no invented activation/abort spelling is accepted.
    for phase in ("rollback-activate", "prepare"):
        with pytest.raises(SystemExit):
            install.main(["continue-v2-rollout", "--phase", phase])
    # `status` is the authoritative read surface and states the truthful policy.
    assert install.main(["status", "--control-root", str(manager.root)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert _old_b_policy_denies_rollback(status["rollback_policy"])


def test_r1_model_d_denial_is_bound_to_identity_not_to_the_old_b_codename(m7_control, monkeypatch):
    """Attack J: the OLD_B-specific denial must not forbid a hypothetical other carrier.

    A separately reviewed future rollback generation presents its own source
    commit and its own carrier root, so it reaches the generic closure gate
    instead of the named denial.  Identity, not the OLD_B label, decides.
    """
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    record = manager.read()
    future = copy.deepcopy(record["pending"]["before"])
    future["roots"] = dict(future["roots"])
    future["roots"]["install_root"] = str(manager.root / "artifacts" / ("9" * 64))
    future["roots"]["resource_root"] = future["roots"]["install_root"]
    future["artifact"] = {"archive_sha256": "9" * 64, "manifest_sha256": "8" * 64}
    assert future["artifact"] != record["pending"]["before"]["artifact"]
    assert install._roots(future).install_root != \
        install._roots(record["pending"]["before"]).install_root
    # The named denial is keyed on the artifact's own source commit: a future
    # reviewed carrier is not refused merely for being a rollback generation.
    # The fixture's manifest stub answers OLD_B for every root, so each carrier is
    # inspected against a manifest stub that names that carrier's own commit.
    monkeypatch.setattr(install.artifacts, "verify_directory",
        lambda *a, **kw: {"source": {"commit": "7" * 40}})
    manager._deny_old_b_production_rollback(future)
    monkeypatch.setattr(install.artifacts, "verify_directory",
        lambda *a, **kw: {"source": {"commit": LEGACY_COMMIT}})
    with pytest.raises(install.InstallationError,
                       match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
        manager._deny_old_b_production_rollback(record["pending"]["before"])
    # The generic closure gate keeps its own, OLD_B-independent semantics: it
    # still denies every carrier that cannot prove a complete host contract.
    with pytest.raises(install.InstallationError,
                       match="ROLLBACK_CROSS_CARRIER_CLOSURE_NOT_PROVEN") as denied:
        manager._require_rollback_generation_closure(record["pending"]["before"])
    assert denied.value.code == "ROLLBACK_CROSS_CARRIER_CLOSURE_NOT_PROVEN"
    # And the exact OLD_B carrier on the resolver surface is denied by name.
    with pytest.raises(install.InstallationError,
                       match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET) as named:
        manager._legacy_rollback_target(record["pending"], record["guard"])
    assert named.value.code == install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET
    assert calls == []


def test_r1_model_d_status_and_plan_disclose_the_withdrawn_promise(m7_control, monkeypatch):
    """Attack I: every authoritative read surface states the withdrawn rollback promise."""
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    for report in (manager.plan(), manager.status()):
        assert report["rollback_policy"]["OLD_B"] == {
            "commit": install.EXACT_LEGACY_COMMIT,
            "production_target": False,
            "reason": install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET,
            "retained_roles": ["forensic reference", "historical compatibility evidence",
                               "isolated diagnostic target where explicitly safe"],
            "forbidden_role": "production rollback generation"}
        assert _old_b_policy_denies_rollback(report["rollback_policy"])
        # The product no longer offers OLD_B as a future-but-unproven target.
        assert report["allowed_next_action"] != "rollback"
        assert report["candidate_writes"] == "DENIED"
    # An absent control states the same policy instead of staying silent.
    detached = install.Installation(manager.root.parent / "absent-control",
                                    scheduler=manager.scheduler)
    assert detached.status()["rollback_policy"]["OLD_B"]["production_target"] is False
    assert calls == []


def test_r1_model_d_old_b_reappearance_is_never_reported_as_rollback_success(m7_control, monkeypatch):
    """Attack G: OLD_B appearing as process/task stays HOLD, never "rollback succeeded"."""
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    record = manager.read()
    # OLD_B is not a production carrier: under the current generation it has no
    # selected task name of its own and cannot be bound as a restart target.
    assert record["pending"]["before"]["task_name"] == record["pending"]["target"]["task_name"]
    assert record["pending"]["before"] != record["pending"]["target"]
    before = _control_fingerprint(manager, path)
    # An old owner that reappears is observed, never adopted: control recovery may
    # fail closed on residue, but it can never report OLD_B as rollback success.
    try:
        outcome = manager.recover_control(expected_operation_id=record["pending"]["id"])
    except install.InstallationError as exc:
        assert exc.code in ("UNKNOWN_RESIDUE", "LEGACY_RUNTIME_RETIREMENT_REQUIRED",
                            "COLD_TASK_RESIDUE", "REPLACE_EFFECT_UNKNOWN")
    else:
        assert outcome["activation_authorized"] is False
        assert outcome["status"] == "WRITE_BLOCKED"
    current = manager.read()
    assert current["guard"]["mode"] != "LEGACY_ACTIVE"
    assert current["guard"]["mode"] == "WRITE_BLOCKED"
    assert current["current"] == current["pending"]["before"]
    assert calls == []
    assert _old_b_policy_denies_rollback(manager.plan()["rollback_policy"])


def test_r1_model_d_resume_and_control_recovery_cannot_activate_old_b(m7_control, monkeypatch):
    """Attack H: the recovery surfaces never restore OLD_B as the production writer."""
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    record = manager.read()
    assert manager.read()["current"] == manager.read()["pending"]["before"]
    # A rollout is only ever continued through the exact-bound rollout surface;
    # the generic resume refuses to touch it at all.
    with pytest.raises(install.InstallationError) as outcome:
        manager.resume(expected_operation_id=record["pending"]["id"], timeout=0.2)
    assert outcome.value.code == "USE_CONTINUE_V2_ROLLOUT"
    current = manager.read()
    assert current["guard"]["mode"] == "WRITE_BLOCKED"
    assert current["guard"]["mode"] != "LEGACY_ACTIVE"
    assert current["guard"]["operation"] is None
    assert current["pending"]["stage"] == "containment"
    assert current["current"] == current["pending"]["before"]
    # The only rollout phases that could restore the old writer deny by identity.
    for phase in ("rollback", "rollback-prepare"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
    assert calls == []
    assert manager.read() == current


def test_r1_model_d_gateway_stopped_does_not_start_old_b(m7_control, monkeypatch):
    """Attack H (cont.): a stopped Gateway with Selection unswitched never starts OLD_B."""
    from console_runtime import candidate_store_maintenance as maintenance
    manager, path, raw, calls = _rollback_containment(m7_control, monkeypatch)
    actions = []
    def counted_flatten(value):
        actions.append("flatten")
        return maintenance.flatten_bytes(value)
    def counted_replace(*args, **kwargs):
        actions.append("replace")
        return maintenance.replace_flattened(*args, **kwargs)
    def gate(selection, payload):
        actions.append("real-old-gate")
        return {"status": "PASS", "input_sha256": install.artifacts.digest_bytes(payload),
                "full_saves": 1}
    monkeypatch.setattr(maintenance, "flatten_bytes", counted_flatten)
    monkeypatch.setattr(maintenance, "replace_flattened", counted_replace)
    monkeypatch.setattr(manager, "_real_old_gate", gate)
    assert manager.read()["current"] == manager.read()["pending"]["before"]
    for phase in ("rollback-prepare", "rollback"):
        with pytest.raises(install.InstallationError,
                           match=install.OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET):
            m7_phase(manager, phase)
    # No scheduler enable/start/register could restore service by launching OLD_B.
    assert calls == [] and actions == []
    observed = maintenance.observe_store(path)
    assert observed["physical_class"] == maintenance.VALID_CHAIN
    assert path.read_bytes() == raw
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    assert manager.plan()["allowed_next_action"] is None
    assert _old_b_policy_denies_rollback(manager.plan()["rollback_policy"])


@pytest.fixture
def guard_control(tmp_path, monkeypatch):
    from test_candidate_store_write_fence import make_control
    from test_launcher_observation_compatibility import publish_tree
    manager, path, original = make_control(tmp_path, monkeypatch)
    def fixture_acl(path, **kwargs):
        value = Path(path).resolve()
        own = tmp_path.resolve()
        if not (value.is_relative_to(own) or own.is_relative_to(value)):
            raise RuntimeError('LC20_GUARD_FIXTURE_FOREIGN_PATH')
    # make_control already models the synthetic owner's OS path provider;
    # keep that layer explicit while retaining real member hashes/read pins.
    monkeypatch.setattr(install.windows, 'assert_acl', fixture_acl)
    producer = Path(original['current']['roots']['install_root'])
    # Retain this fixture's archive/root identity; the manifest binds real
    # current source bytes instead of an empty synthetic artifact directory.
    payload = {'python.exe': b'synthetic interpreter, never executed',
        'pythonw.exe': b'synthetic interpreter, never executed',
        'console/emh.py': b'# synthetic CLI, never executed\n',
        'console/console_runtime/gateway_lifecycle.py': b'# synthetic lifecycle, never executed\n',
        'console/console_runtime/installation.py': Path(install.__file__).read_bytes()}
    for name, raw in payload.items():
        member = producer / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(raw)
    original['current']['artifact']['manifest_sha256'] = publish_tree(
        producer, 'LC20-guard-producer')['manifest_sha256']
    plant(manager, original)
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
    plant(manager, record)  # The reader must observe this new current preimage.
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


@pytest.mark.parametrize("attack", ["none", "stop-lock-contention", "rollout", "stop-consumed-still-alive", "abort-cleanup-unknown", "real-timeout", "job-failure",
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
    plant(manager, record)
    selected = record["current"]
    if attack == "rollout":
        record["pending"]["kind"] = "rollout"
        record["pending"]["stage"] = "activation_pending"
        plant(manager, record)
        monkeypatch.setattr(manager, "_rollout_health", lambda record: {"status": "OK"})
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
                if attack == "rollout":
                    assert pending["pending"]["stage"] == "waiting_g3"
                    assert pending["guard"]["mode"] == "V2_WRITABLE"
                    with pytest.raises(install.InstallationError, match="WRITE_BLOCKED"):
                        install.candidate_mutation_context(path)
                    pending["pending"]["stage"] = "containment"
                    plant(manager, pending)
                    return False
                pending["pending"] = {"id": "f" * 32, "kind": "transfer" if attack == "real-timeout" else "stop", "before": selected,
                    "target": {**selected, "selection_id": "e" * 32} if attack == "real-timeout" else selected,
                    "stage": "intent", "retirement": {}}
                plant(manager, pending)
                if attack == "stop-lock-contention":
                    # The request/resume process briefly owns this real lock after
                    # publishing stop. The controller must wait, never force it.
                    import threading
                    held = install.WriterLock(str(manager.root))
                    held.acquire()
                    threading.Timer(0.25, held.release).start()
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
    monkeypatch.setattr(install, "_wait_before", lambda predicate, deadline: predicate())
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
        if attack in ("none", "stop-lock-contention", "rollout"):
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
        assert ("resume" in events) == (attack in ("none", "stop-lock-contention", "rollout", "stop-consumed-still-alive", "abort-cleanup-unknown", "real-timeout"))
    finally:
        manager._runtime_owner.release()


def test_control_only_recovery_denies_live_runtime_owner(guard_control):
    manager, _, _, record = guard_control
    record["pending"] = {"id": "f" * 32, "kind": "stop", "before": record["current"],
        "target": record["current"], "stage": "intent", "retirement": {}}
    plant(manager, record)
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


def test_stop_request_matches_operation_and_process_incarnation(tmp_path, monkeypatch):
    monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    operation = "a" * 32
    runtime = {"selection_id": "b" * 32, "incarnation": "c" * 32,
               "process": {"pid": 41, "creation_time": "creation-A"},
               "control_root": str(tmp_path)}
    request = {"version": install.VERSION, "operation_id": operation,
               "request": "GRACEFUL_STOP", **{k: runtime[k] for k in
                                              ("selection_id", "incarnation", "process")}}
    control = install.Installation(tmp_path, scheduler=object())
    plant(control, {"pending": {"id": operation, "kind": "stop"}})
    path = tmp_path / "stop"
    install.atomic_record(path, request)
    assert install.matching_stop_request(path, runtime)
    for changed in ({"incarnation": "d" * 32}, {"process": {"pid": 41, "creation_time": "creation-B"}},
                    {"selection_id": "e" * 32}):
        assert not install.matching_stop_request(path, {**runtime, **changed})
    plant(control, {"pending": {"id": "f" * 32, "kind": "stop"}})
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
    # This coordinator explicitly models OS/cache qualification, not native COM.
    monkeypatch.setattr(install.windows, "ensure_cache_context", lambda **_: None)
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
    def interrupted(record, **kwargs):
        if record["current"]:
            raise OSError("synthetic power loss after task registration")
        save(record, **kwargs)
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
    plant(manager, record)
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
    plant(manager, record)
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
    def fault(record, **kwargs):
        if record['pending'] is None: raise OSError('synthetic completion write fault')
        save(record, **kwargs)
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
        plant(manager, record)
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
    plant(manager, record)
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
        plant(manager, record)
    elif attack == 'corrupt': (manager.root / install.RECORD).write_bytes(b'{')
    elif attack == 'selection':
        record['pending']['target']['selection_id'] = 'f' * 32
        record['current'] = copy.deepcopy(record['pending']['target'])
        plant(manager, record)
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
        plant(manager, record)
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
    plant(manager, record)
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
        plant(manager, record)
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
    record_path = manager.root / install.RECORD

    def changed(*args, **kwargs):
        assert install.windows.writer_lock_active(manager.root / 'writer.lock')
        # C2B finding: the original sabotage mutated `current.selection_id` and persisted
        # it through an UNLABELLED save.  That write is now refused by the central policy,
        # so the bytes are changed at the IMAGE level instead -- the same reader-boundary
        # fixture technique the plant() helper uses.  The property under test is unchanged:
        # select must notice that the authoritative record moved during materialization.
        body = json.loads(record_path.read_text(encoding="utf-8"))
        body['current']['selection_id'] = 'e' * 32
        record_path.write_bytes(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode("utf-8") + b"\n")
        return original(*args, **kwargs)

    monkeypatch.setattr(install.artifacts, 'materialize', changed)
    with pytest.raises(install.InstallationError, match='CHANGED_AFTER_MATERIALIZATION'):
        manager.select(**proposal)
    assert manager.read()['pending'] is None


_MINIMAL_SELECTION_FOR_POLICY = {
    "selection_id": "b" * 32,
    "artifact": {"archive_sha256": "a" * 64, "manifest_sha256": "c" * 64},
    "layout": "legacy",
    "roots": {"install_root": "/i", "resource_root": "/i", "data_root": "/d",
              "runtime_root": "/d/console/run", "config_root": "/d/console/run"},
    "task_name": "ISOLATED-POLICY", "task_identity": "d" * 64, "port": 19191,
    "delegation_mode": "MANUAL", "projection_restore": False,
    "release_order": 1, "locator_path": "/locator.json",
}


def test_a_production_save_may_not_mutate_an_unauthorized_field():
    """C2B field-freeze regression, extracted from the sabotage above.

    `/current/selection_id` belongs to no intent's authorized projection, so the central
    policy must refuse it and NAME the offending field.  Driven directly against the pure
    policy so the property does not depend on a world fixture.
    """
    selection = copy.deepcopy(_MINIMAL_SELECTION_FOR_POLICY)
    before = {"version": install.VERSION, "owner_sid": "synthetic-sid", "current": selection,
              "pending": {"id": "e" * 32, "kind": "transfer", "stage": "intent",
                          "before": copy.deepcopy(selection),
                          "target": copy.deepcopy(selection), "retirement": {}},
              "release_floor": 1}
    after = copy.deepcopy(before)
    after["current"]["selection_id"] = "f" * 32
    # V2_TRANSFER_SELECT authorizes `/pending` only, so `current` is outside its projection
    # by construction -- a deep copy is required or both records share the same dict and the
    # mutation becomes invisible to the diff.
    with pytest.raises(install.InstallationError,
                       match="WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY_FIELD:current/selection_id"):
        install.authorize_control_write(
            install.WriteIntent.V2_TRANSFER_SELECT, before, after)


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
        'source': {'commit': '1' * 40, 'tree': '2' * 40},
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
