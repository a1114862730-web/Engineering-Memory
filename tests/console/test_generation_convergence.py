"""Adversarial coverage for the production carrier generation boundary."""
import copy
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))

from console_runtime import generation_convergence as convergence  # noqa: E402
from console_runtime import installation  # noqa: E402


@pytest.fixture(autouse=True)
def _synthetic_dependency_observation(monkeypatch):
    monkeypatch.setattr(
        convergence, "_assert_protected_dependency_path",
        lambda path, root: None)
    monkeypatch.setattr(
        convergence, "_observe_dependency_version",
        lambda item: item["version"])
    monkeypatch.setattr(
        installation.windows, "dependency_file_guard",
        lambda path: nullcontext())


def _artifact_contract():
    paths = (
        "console/console_runtime/installation.py",
        "console/console_runtime/server.py",
        "console/console_runtime/resident.py",
        "console/console_runtime/tunnel_resident.py",
    )
    files = [{"path": path, "sha256": str(index + 1) * 64, "size": 10}
             for index, path in enumerate(paths)]
    return convergence.build_artifact_contract(
        source={"repository": "Engineering-Memory", "commit": "a" * 40,
                "tree": "b" * 40}, files=files,
        application_identity={"sha256": "c" * 64, "count": len(files)})


def _host_contract(tmp_path):
    dependency_root = tmp_path / "external-dependencies"
    client = dependency_root / "tunnel-client" / "tunnel-client.exe"
    cloudflared = dependency_root / "cloudflared" / "cloudflared.exe"
    client.parent.mkdir(parents=True)
    cloudflared.parent.mkdir(parents=True)
    client.write_bytes(b"accepted tunnel client generation")
    cloudflared.write_bytes(b"accepted cloudflared generation")
    dependencies = [
        {"name": "tunnel-client", "locator": str(client),
         "sha256": hashlib.sha256(client.read_bytes()).hexdigest(),
         "version": "1.0", "provenance":
             "OPENAI_TUNNEL_CLIENT_RELEASE:1.0"},
        {"name": "cloudflared", "locator": str(cloudflared),
         "sha256": hashlib.sha256(cloudflared.read_bytes()).hexdigest(),
         "version": "2.0", "provenance": "CLOUDFLARE_RELEASE:2.0"},
    ]
    tasks = {
        "gateway": {"name": "EMH-MCP-Gateway", "identity": "1" * 64},
        "console": {"name": installation.CONSOLE_TASK, "identity": "2" * 64},
        "tunnel": {"name": installation.TUNNEL_TASK, "identity": "3" * 64},
    }
    legacy = {"EMH-Console-Watchdog": "4" * 64,
              "EMH-Console-Autostart": "5" * 64,
              "EMH-MCP-Tunnel": "6" * 64}
    artifact = _artifact_contract()
    selected_root = tmp_path / "selected"
    restart = {
        "interpreter": "pythonw.exe",
        "wrapper_module": "console_runtime.tunnel_resident",
        "selected_runtime_root": str(selected_root),
        "generation_id": artifact["generation_id"],
        "external_dependency_contract_sha256":
            convergence.external_dependency_contract_sha256(dependencies),
        "external_dependency_root": str(dependency_root),
        "runtime_attestation_locator": str(
            tmp_path / "run" / installation.TUNNEL_RUNTIME_ATTESTATION),
        "task_identity": tasks["tunnel"]["identity"],
        "task_name": tasks["tunnel"]["name"],
    }
    return convergence.build_host_contract(
        artifact_contract=artifact,
        selected_manifest_sha256="d" * 64,
        controller_artifact={"archive_sha256": "e" * 64,
                             "manifest_sha256": "f" * 64}, tasks=tasks,
        tunnel_dependencies=dependencies,
        tunnel_dependency_root=str(dependency_root),
        tunnel_restart=restart, legacy_tasks=legacy)


def _observations(contract):
    generation = contract["generation_id"]
    result = {}
    for role, task in contract["tasks"].items():
        result[role] = {"successor_present": True, "task_name": task["name"],
            "task_identity": task["identity"],
            "restart_generation": generation,
            "resident_generation": generation, "enabled": True,
            "running": True}
    result["tunnel"]["external_dependencies"] = [
        {**item, "status": "MATCH"}
        for item in contract["tunnel_dependencies"]]
    result["tunnel"]["restart_contract"] = contract["tunnel_restart"]
    result["local_cli"] = {
        "selected_generation": generation,
        "entrypoint": contract["local_cli"]["entrypoint"],
        "interpreter": contract["local_cli"]["interpreter"],
        "write_policy": contract["local_cli"]["write_policy"],
    }
    result["legacy_lifecycle_disabled"] = True
    return result


def _attestation(contract, manifest_sha256="d" * 64):
    artifact = contract["artifact_contract"]
    return {"status": "ATTESTED", "protocol": convergence.INGRESS_PROTOCOL,
        "carrier_generation": artifact["generation_id"],
        "runtime_manifest_sha256": manifest_sha256,
        "source_commit": artifact["source"]["commit"],
        "source_tree": artifact["source"]["tree"],
        "application_identity_sha256": artifact["application_identity_sha256"]}


def test_gateway_only_counterexample_and_absent_successor_are_not_ready(tmp_path):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    for role in ("console", "tunnel"):
        observed[role] = {"successor_present": False}
    observed["legacy_lifecycle_disabled"] = True

    status = convergence.evaluate_convergence(contract, observed)

    assert status["status"] == "NOT_READY"
    assert "CONSOLE_GENERATION_NOT_READY" in status["blockers"]
    assert "TUNNEL_GENERATION_NOT_READY" in status["blockers"]
    assert status["carriers"]["gateway"]["status"] == "MATCH"


def test_converged_cannot_omit_request_bound_local_cli_surface(tmp_path):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    observed.pop("local_cli")

    status = convergence.evaluate_convergence(contract, observed)

    assert status["status"] == "NOT_READY"
    assert status["carriers"]["local_cli"]["status"] == "NOT_READY"
    assert "LOCAL_CLI_GENERATION_NOT_READY" in status["blockers"]


@pytest.mark.parametrize("attack", ["old-resident", "old-restart"])
def test_console_initial_and_restart_generation_ignore_new_source_head(tmp_path, attack):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    observed["source_tree_head"] = "f" * 40  # Irrelevant disk/source evidence.
    field = "resident_generation" if attack == "old-resident" else "restart_generation"
    observed["console"][field] = "0" * 64

    status = convergence.evaluate_convergence(contract, observed)

    assert status["status"] == "NOT_READY"
    assert status["carriers"]["console"]["checks"][field] is False


@pytest.mark.parametrize("attack", [
    "wrapper-old-binary-new", "wrapper-new-binary-old",
    "unexpected-binary-hash", "source-wrapper-mutated",
    "restart-nonselected",
])
def test_tunnel_wrapper_dependency_and_restart_attacks_fail_closed(tmp_path, attack):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    if attack == "wrapper-old-binary-new":
        observed["tunnel"]["resident_generation"] = "0" * 64
    elif attack in ("wrapper-new-binary-old", "unexpected-binary-hash"):
        observed["tunnel"]["external_dependencies"][0]["status"] = "MISMATCH"
    elif attack == "source-wrapper-mutated":
        observed["tunnel"]["task_identity"] = "9" * 64
    else:
        observed["tunnel"]["restart_generation"] = "8" * 64

    assert convergence.evaluate_convergence(
        contract, observed)["status"] == "NOT_READY"


def test_tunnel_dependency_is_rehashed_on_every_restart(tmp_path):
    contract = _host_contract(tmp_path)
    assert convergence.require_external_dependencies(
        contract["tunnel_dependencies"],
        dependency_root=contract["tunnel_dependency_root"])[0]["status"] == "MATCH"
    client = next(item for item in contract["tunnel_dependencies"]
                  if item["name"] == "tunnel-client")
    Path(client["locator"]).write_bytes(b"stale")
    with pytest.raises(convergence.GenerationConvergenceError,
                       match="TUNNEL_DEPENDENCY_IDENTITY_MISMATCH"):
        convergence.require_external_dependencies(
            contract["tunnel_dependencies"],
            dependency_root=contract["tunnel_dependency_root"])


def test_tunnel_dependency_contract_requires_exact_cloudflared_closure(tmp_path):
    contract = _host_contract(tmp_path)
    only_client = [item for item in contract["tunnel_dependencies"]
                   if item["name"] == "tunnel-client"]

    with pytest.raises(convergence.GenerationConvergenceError,
                       match="INCOMPLETE_DEPENDENCY_CLOSURE"):
        convergence.validate_external_dependencies(only_client)


@pytest.mark.parametrize("attack", ["unknown", "wrong-publisher", "version-drift"])
def test_dependency_provenance_and_version_cannot_be_promoted_to_match(
        tmp_path, attack):
    contract = _host_contract(tmp_path)
    dependencies = copy.deepcopy(contract["tunnel_dependencies"])
    target = next(item for item in dependencies
                  if item["name"] == "cloudflared")
    if attack == "unknown":
        target["provenance"] = "UNKNOWN"
    elif attack == "wrong-publisher":
        target["provenance"] = "OPENAI_TUNNEL_CLIENT_RELEASE:" + target["version"]
    else:
        target["version"] = "different"

    with pytest.raises(convergence.GenerationConvergenceError,
                       match="TUNNEL_DEPENDENCY_CONTRACT_INVALID"):
        convergence.validate_external_dependencies(dependencies)


def test_acl_or_reparse_unknown_is_not_production_match(tmp_path, monkeypatch):
    contract = _host_contract(tmp_path)
    monkeypatch.setattr(
        convergence, "_assert_protected_dependency_path",
        lambda path, root: (_ for _ in ()).throw(
            convergence.GenerationConvergenceError(
                "TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED")))

    observed = convergence.observe_external_dependencies(
        contract["tunnel_dependencies"],
        dependency_root=contract["tunnel_dependency_root"])

    assert {item["status"] for item in observed} == {"UNKNOWN"}
    status = _observations(contract)
    status["tunnel"]["external_dependencies"] = observed
    assert convergence.evaluate_convergence(
        contract, status)["status"] == "NOT_READY"


def test_mechanically_observed_version_mismatch_is_denied(tmp_path, monkeypatch):
    contract = _host_contract(tmp_path)
    monkeypatch.setattr(
        convergence, "_observe_dependency_version",
        lambda item: ("unexpected" if item["name"] == "cloudflared"
                      else item["version"]))

    observed = convergence.observe_external_dependencies(
        contract["tunnel_dependencies"],
        dependency_root=contract["tunnel_dependency_root"])

    assert next(item for item in observed if item["name"] == "cloudflared")[
        "status"] == "MISMATCH"


def test_task_identity_cannot_survive_dependency_contract_change(tmp_path):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    changed = copy.deepcopy(contract["tunnel_restart"])
    changed["external_dependency_contract_sha256"] = "0" * 64
    observed["tunnel"]["restart_contract"] = changed

    result = convergence.evaluate_convergence(contract, observed)

    assert result["status"] == "NOT_READY"
    assert result["carriers"]["tunnel"]["checks"]["restart_contract"] is False


@pytest.mark.parametrize("attack,expected", [
    ("known-compatible", True),
    ("known-incompatible", False),
    ("unknown", False),
    ("missing", False),
    ("stale", False),
    ("same-module-different-manifest", False),
])
def test_external_c4_write_admission_matrix(tmp_path, attack, expected):
    contract = _host_contract(tmp_path)
    attestation = _attestation(contract)
    if attack == "known-incompatible":
        attestation["source_tree"] = "0" * 40
    elif attack == "unknown":
        attestation = {"status": "UNKNOWN", "reason_code": "RUNTIME_MANIFEST_INVALID"}
    elif attack == "missing":
        attestation = {"status": "UNATTESTED", "reason_code": "CARRIER_ATTESTATION_MISSING"}
    elif attack == "stale":
        attestation["carrier_generation"] = "0" * 64
    elif attack == "same-module-different-manifest":
        # A matching stdio_connector.py hash is deliberately not an admission
        # field; the complete runtime manifest identity must still match.
        attestation["stdio_connector_sha256"] = "7" * 64
        attestation["runtime_manifest_sha256"] = "e" * 64

    result = convergence.classify_external_ingress(
        artifact_contract=contract["artifact_contract"],
        selected_manifest_sha256=contract["selected_manifest_sha256"],
        attestation=attestation)

    assert result["production_write_ingress_allowed"] is expected
    if expected:
        assert result["compatible"] is True
    else:
        assert result["compatible"] in (False, "unknown")


def test_connector_attests_complete_runtime_manifest_and_all_headers(tmp_path):
    contract = _artifact_contract()
    manifest = {"source": contract["source"],
                "application_identity": {"sha256": "c" * 64, "count": 4},
                "production_generation_contract": contract,
                "same_connector_sha256": "7" * 64}
    raw = (json.dumps(manifest, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")) + "\n").encode()
    (tmp_path / "runtime-manifest.json").write_bytes(raw)

    attestation = convergence.runtime_manifest_attestation(tmp_path)
    headers = convergence.attestation_headers(attestation)

    assert attestation["runtime_manifest_sha256"] == hashlib.sha256(raw).hexdigest()
    assert set(headers) == set(convergence.ATTESTATION_HEADERS)


def test_rollback_gateway_match_with_other_carriers_mismatched_is_not_closure(tmp_path):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    observed["console"]["resident_generation"] = "0" * 64
    observed["tunnel"]["restart_generation"] = "0" * 64
    observed["legacy_lifecycle_disabled"] = False

    status = convergence.evaluate_convergence(contract, observed)

    assert status["carriers"]["gateway"]["status"] == "MATCH"
    assert status["status"] == "NOT_READY"
    assert "LEGACY_LIFECYCLE_RESIDUE" in status["blockers"]


def test_old_b_without_cross_carrier_contract_is_explicitly_blocked(tmp_path, monkeypatch):
    manager = installation.Installation(tmp_path / "control", scheduler=object())
    selection = {"selection_id": "a" * 32,
        "artifact": {"archive_sha256": "b" * 64, "manifest_sha256": "c" * 64},
        "layout": "legacy", "roots": {"install_root": str(tmp_path / "old"),
            "resource_root": str(tmp_path / "old"), "data_root": str(tmp_path),
            "runtime_root": str(tmp_path / "console" / "run"),
            "config_root": str(tmp_path / "console" / "run")},
        "task_name": "EMH-MCP-Gateway", "task_identity": "d" * 64,
        "port": 8790, "delegation_mode": "CONFIRM_ON_HIGH_IMPACT",
        "projection_restore": False, "release_order": 1,
        "locator_path": str(tmp_path / "locator.json")}
    monkeypatch.setattr(installation.artifacts, "verify_directory",
                        lambda *args, **kwargs: {"source": {
                            "commit": installation.EXACT_LEGACY_COMMIT}})

    with pytest.raises(installation.InstallationError,
                       match="ROLLBACK_CROSS_CARRIER_CLOSURE_NOT_PROVEN"):
        manager._require_rollback_generation_closure(selection)


def test_legacy_disabled_is_independent_from_successor_presence(tmp_path):
    contract = _host_contract(tmp_path)
    observed = _observations(contract)
    observed["legacy_lifecycle_disabled"] = True
    observed["console"] = {"successor_present": False}

    status = convergence.evaluate_convergence(contract, observed)

    assert status["legacy_lifecycle_disabled"] is True
    assert status["status"] == "NOT_READY"
    assert status["carriers"]["console"]["checks"]["successor_present"] is False


def test_live_installation_status_requires_exact_tasks_residents_and_dependencies(
        tmp_path, monkeypatch):
    contract = _host_contract(tmp_path)
    selected = tmp_path / "selected"
    (selected / "console").mkdir(parents=True)
    (selected / "console" / "emh.py").write_bytes(b"selected cli")
    (selected / "python.exe").write_bytes(b"selected interpreter")
    tasks = {}
    for role, task in contract["tasks"].items():
        tasks[task["name"]] = {"identity": task["identity"], "enabled": True,
            "state": 4, "instances": [{"guid": role, "engine_pid": 100, "state": 4}]}
    for name, identity in contract["legacy_tasks"].items():
        tasks[name] = {"identity": identity, "enabled": False,
                       "state": 3, "instances": []}
    manager = installation.Installation(
        tmp_path / "control", scheduler=SimpleNamespace(
            observe=lambda name: copy.deepcopy(tasks.get(name))))
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "RUNNING"})
    monkeypatch.setattr(manager, "_verify", lambda selection: None)
    monkeypatch.setattr(installation, "tunnel_runtime_attestation_matches",
                        lambda restart, instances: True)
    record = {"current": {"layout": "split_setup", "artifact": {
                  "manifest_sha256": contract["selected_manifest_sha256"]},
                  "roots": {"install_root": str(selected),
                            "resource_root": str(selected),
                            "data_root": str(tmp_path / "data"),
                            "runtime_root": str(tmp_path / "run"),
                            "config_root": str(tmp_path / "config")}},
              "guard": {"controller": {
                  "artifact": contract["controller_artifact"]},
                  "generation": contract}}

    assert manager.production_generation_status(record)["status"] == "CONVERGED"
    tasks[installation.CONSOLE_TASK]["identity"] = "0" * 64
    assert manager.production_generation_status(record)["status"] == "NOT_READY"


def test_live_status_rejects_selected_artifact_disk_drift(tmp_path, monkeypatch):
    contract = _host_contract(tmp_path)
    tasks = {task["name"]: {"identity": task["identity"], "enabled": True,
             "state": 4, "instances": [{"guid": role}]}
             for role, task in contract["tasks"].items()}
    for name, identity in contract["legacy_tasks"].items():
        tasks[name] = {"identity": identity, "enabled": False,
                       "state": 3, "instances": []}
    manager = installation.Installation(
        tmp_path / "control", scheduler=SimpleNamespace(
            observe=lambda name: copy.deepcopy(tasks.get(name))))
    monkeypatch.setattr(manager, "observe_v2", lambda record: {"status": "RUNNING"})
    monkeypatch.setattr(manager, "_verify", lambda selection: (_ for _ in ()).throw(
        installation.InstallationError("ARTIFACT_MEMBER_CHANGED")))
    record = {"current": {"artifact": {
                  "manifest_sha256": contract["selected_manifest_sha256"]}},
              "guard": {"controller": {
                  "artifact": contract["controller_artifact"]},
                  "generation": contract}}

    status = manager.production_generation_status(record)

    assert status["status"] == "NOT_READY"
    assert all(status["carriers"][role]["checks"]["restart_generation"] is False
               for role in ("gateway", "console", "tunnel"))
    assert status["carriers"]["local_cli"]["status"] == "NOT_READY"
