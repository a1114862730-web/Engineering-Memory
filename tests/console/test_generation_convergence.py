"""Adversarial coverage for the production carrier generation boundary."""
import copy
from contextlib import nullcontext
import hashlib
import json
import os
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


def test_generation_v2_contract_binds_recovery_and_state_capabilities():
    contract = _artifact_contract()
    assert contract["contract_version"] == convergence.ARTIFACT_CONTRACT_VERSION
    assert contract["recovery_protocol"] == convergence.recovery_protocol_contract()
    assert contract["state_compatibility"] == convergence.DEFAULT_STATE_COMPATIBILITY
    assert convergence.validate_artifact_contract(contract) is contract


@pytest.mark.parametrize("attack", [
    "recovery-missing", "recovery-unknown", "state-missing", "state-unknown",
    "generation-not-recomputed",
])
def test_generation_v2_capability_attacks_fail_closed(attack):
    contract = _artifact_contract()
    if attack == "recovery-missing":
        del contract["recovery_protocol"]
    elif attack == "recovery-unknown":
        contract["recovery_protocol"]["controller_recovery_capability"] = "UNKNOWN"
    elif attack == "state-missing":
        del contract["state_compatibility"]["candidate_store_format"]
    elif attack == "state-unknown":
        contract["state_compatibility"]["canonical_journal_format"] = "UNKNOWN"
    else:
        contract["source"]["tree"] = "f" * 40
    with pytest.raises(convergence.GenerationConvergenceError):
        convergence.validate_artifact_contract(contract)


def test_legacy_generation_contract_is_readable_but_not_v2_capable():
    contract = _artifact_contract()
    material = {key: contract[key] for key in (
        "source", "application_identity_sha256", "carriers", "external_ingress")}
    legacy = {
        "contract_version": convergence.ARTIFACT_CONTRACT_VERSION_V1,
        "generation_id": convergence.digest_bytes(convergence._json_bytes(material)),
        **material,
        "rollback_policy": "FULL_CROSS_CARRIER_CLOSURE_REQUIRED",
    }
    assert convergence.validate_artifact_contract(legacy) is legacy
    assert "recovery_protocol" not in legacy and "state_compatibility" not in legacy


BUNDLED_RELEASE_COMMIT = "8679787525edc8575b2948a7c4a50b6292c6d426"
_BUNDLED = {
    "name": "cloudflared",
    "bundling": "BUNDLED_IN_TUNNEL_CLIENT",
    "version": "2026.7.2",
    "module": "github.com/cloudflare/cloudflared@"
              "v0.0.0-20260715110107-8679787525ed",
    "release_commit": BUNDLED_RELEASE_COMMIT,
    "inspection_source": "tunnel-client cloudflared version",
    "provenance": "CLOUDFLARE_BUNDLED_RELEASE:2026.7.2",
}

BUNDLED_OUTPUT = (
    "bundled cloudflared 2026.7.2\n"
    "module: github.com/cloudflare/cloudflared@"
    "v0.0.0-20260715110107-8679787525ed\n"
    "release commit: " + BUNDLED_RELEASE_COMMIT + "\n"
    "security patch owner: tunnel-client maintainers\n")


def _host_contract(tmp_path):
    """tunnel-client is the only executed external dependency.

    Cloudflared is carried as the identity bundled inside it.  A standalone
    cloudflared.exe may exist on disk; nothing in the contract consumes it.
    """
    dependency_root = tmp_path / "external-dependencies"
    client = dependency_root / "tunnel-client" / "tunnel-client.exe"
    client.parent.mkdir(parents=True)
    client.write_bytes(b"accepted tunnel client generation")
    unused = dependency_root / "cloudflared" / "cloudflared.exe"
    unused.parent.mkdir(parents=True)
    unused.write_bytes(b"unused standalone cloudflared")
    dependencies = [
        {"name": "tunnel-client", "locator": str(client),
         "sha256": hashlib.sha256(client.read_bytes()).hexdigest(),
         "version": "1.0", "provenance":
             "OPENAI_TUNNEL_CLIENT_RELEASE:1.0"},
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
        "tunnel_dependencies": dependencies,
        "bundled_cloudflared": dict(_BUNDLED),
    }
    return convergence.build_host_contract(
        artifact_contract=artifact,
        selected_manifest_sha256="d" * 64,
        controller_artifact={"archive_sha256": "e" * 64,
                             "manifest_sha256": "f" * 64}, tasks=tasks,
        tunnel_dependencies=dependencies,
        tunnel_dependency_root=str(dependency_root),
        bundled_cloudflared=dict(_BUNDLED),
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


def test_standalone_cloudflared_row_is_not_an_admissible_dependency(tmp_path):
    """A standalone cloudflared.exe row can never be part of the contract."""
    contract = _host_contract(tmp_path)
    unused = _unused_standalone_cloudflared(tmp_path)

    with pytest.raises(convergence.GenerationConvergenceError,
                       match="TUNNEL_DEPENDENCY_CONTRACT_INVALID"):
        convergence.validate_external_dependencies(
            [*contract["tunnel_dependencies"], unused])


@pytest.mark.parametrize("attack", ["unknown", "wrong-publisher", "version-drift"])
def test_dependency_provenance_and_version_cannot_be_promoted_to_match(
        tmp_path, attack):
    contract = _host_contract(tmp_path)
    dependencies = copy.deepcopy(contract["tunnel_dependencies"])
    target = next(item for item in dependencies
                  if item["name"] == "tunnel-client")
    if attack == "unknown":
        target["provenance"] = "UNKNOWN"
    elif attack == "wrong-publisher":
        target["provenance"] = "CLOUDFLARE_RELEASE:" + target["version"]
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
        lambda item: "unexpected")

    observed = convergence.observe_external_dependencies(
        contract["tunnel_dependencies"],
        dependency_root=contract["tunnel_dependency_root"])

    assert next(item for item in observed
                if item["name"] == "tunnel-client")["status"] == "MISMATCH"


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
                        lambda restart, instances, **_kwargs: True)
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


# ---------------------------------------------------------------------------
# P3 Correction #1 — Finding 1: the selected carrier's actual bytes.
# ---------------------------------------------------------------------------
ROLE_FILES = {
    "gateway": ("console/console_runtime/installation.py",),
    "console": ("console/console_runtime/server.py",
                "console/console_runtime/resident.py"),
    "tunnel": ("console/console_runtime/tunnel_resident.py",),
}
CLOSURE_FILES = tuple(
    ["python.exe", "pythonw.exe", "console/emh.py",
     "console/console_runtime/gateway_lifecycle.py"]
    + [path for paths in ROLE_FILES.values() for path in paths])


def _materialized_runtime(root, *, source_commit="a" * 40,
                          application=False):
    """A byte-exact materialized runtime (manifest plus members on disk)."""
    import hashlib as _hashlib
    members = {}
    for relative in CLOSURE_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = ("member:" + relative).encode("utf-8")
        path.write_bytes(payload)
        members[relative] = payload
    files = [{"path": relative, "size": len(raw),
              "sha256": _hashlib.sha256(raw).hexdigest()}
             for relative, raw in sorted(members.items())]
    by_path = {row["path"]: row for row in files}
    artifact = convergence.build_artifact_contract(
        source={"repository": "Engineering-Memory", "commit": source_commit,
                "tree": "b" * 40},
        files=[{"path": path, "sha256": by_path[path]["sha256"],
                "size": by_path[path]["size"]}
               for role, paths in ROLE_FILES.items() for path in paths],
        application_identity={"sha256": "c" * 64, "count": len(files)})
    manifest = {"runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
                "source": artifact["source"], "files": files,
                "production_generation_contract": artifact}
    raw = json.dumps(manifest, ensure_ascii=True, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    (root / convergence.RUNTIME_MANIFEST_FILE).write_bytes(raw)
    return artifact, _hashlib.sha256(raw).hexdigest()


@pytest.fixture
def _synthetic_carrier_path_security(monkeypatch):
    """Synthetic trees are not ACL-protected; path security has its own tests."""
    monkeypatch.setattr(installation.windows, "assert_acl",
                        lambda path, ancestor=False: None)


def test_materialized_carrier_bytes_are_admitted(tmp_path,
                                                 _synthetic_carrier_path_security):
    root = tmp_path / "runtime"
    artifact, manifest_sha = _materialized_runtime(root)

    contract = convergence.require_runtime_carrier_members(
        root, manifest_sha256=manifest_sha)

    assert contract["generation_id"] == artifact["generation_id"]
    assert contract["carriers"]["tunnel"]["members"][0]["path"] == \
        "console/console_runtime/tunnel_resident.py"


@pytest.mark.parametrize("attack", [
    "member-missing", "size-mismatch", "digest-mismatch",
    "manifest-missing", "manifest-digest-mismatch", "manifest-corrupt",
    "closure-extra-file",
])
def test_carrier_byte_divergence_denies_before_any_launch(
        tmp_path, _synthetic_carrier_path_security, attack):
    """Reviewer counterexample: correct metadata over wrong runtime bytes."""
    root = tmp_path / "runtime"
    _artifact, manifest_sha = _materialized_runtime(root)
    member = root / "console" / "console_runtime" / "tunnel_resident.py"
    if attack == "member-missing":
        member.unlink()
    elif attack == "size-mismatch":
        member.write_bytes(member.read_bytes() + b"extra")
    elif attack == "digest-mismatch":
        member.write_bytes(b"same length pad" + member.read_bytes()[16:])
    elif attack == "manifest-missing":
        (root / convergence.RUNTIME_MANIFEST_FILE).unlink()
    elif attack == "manifest-digest-mismatch":
        manifest_sha = "0" * 64
    elif attack == "manifest-corrupt":
        (root / convergence.RUNTIME_MANIFEST_FILE).write_bytes(b"{not-json")
    else:
        (root / "console" / "unexpected.py").write_bytes(b"unexpected")

    with pytest.raises(convergence.GenerationConvergenceError) as excinfo:
        convergence.require_runtime_carrier_members(
            root, manifest_sha256=manifest_sha)

    assert excinfo.value.code in {
        "TUNNEL_CARRIER_MEMBER_MISSING", "TUNNEL_CARRIER_MEMBER_SIZE_MISMATCH",
        "TUNNEL_CARRIER_MEMBER_DIGEST_MISMATCH",
        "TUNNEL_CARRIER_MANIFEST_MISSING", "TUNNEL_CARRIER_MANIFEST_INVALID",
        "TUNNEL_CARRIER_CLOSURE_MISMATCH", "TUNNEL_CARRIER_PATH_UNSAFE"}


@pytest.mark.parametrize("escape", ["../outside/tunnel_resident.py",
                                    "..\\outside\\tunnel_resident.py",
                                    "C:/outside/tunnel_resident.py",
                                    "/outside/tunnel_resident.py"])
def test_member_path_escape_is_never_admissible(tmp_path, escape):
    """A member outside the selected runtime cannot exist in a valid closure."""
    root = tmp_path / "runtime"
    artifact, _manifest_sha = _materialized_runtime(root)
    tampered = copy.deepcopy(artifact)
    tampered["carriers"]["tunnel"]["members"][0]["path"] = escape

    with pytest.raises(convergence.GenerationConvergenceError) as excinfo:
        convergence.validate_artifact_contract(tampered)

    assert excinfo.value.code in {"GENERATION_ARTIFACT_CONTRACT_INVALID",
                                  "GENERATION_IDENTITY_MISMATCH"}


def test_manifest_member_path_escape_is_rejected_at_parse(tmp_path):
    from console_runtime import artifact_verification as artifacts
    raw = json.dumps({
        "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
        "files": [{"path": "../outside/x.py", "size": 1, "sha256": "a" * 64}],
    }, ensure_ascii=True, sort_keys=True,
        separators=(",", ":")).encode("utf-8")

    with pytest.raises(artifacts.ArtifactVerificationError):
        artifacts.parse_manifest(raw, hashlib.sha256(raw).hexdigest())


def test_carrier_reparse_point_is_denied(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    _artifact, manifest_sha = _materialized_runtime(root)

    def reparse(path):
        raise installation.windows.WindowsInstallationError("REPARSE_POINT_REJECTED")

    monkeypatch.setattr(installation.windows, "assert_regular", reparse)
    monkeypatch.setattr(installation.windows, "assert_acl",
                        lambda path, ancestor=False: None)

    with pytest.raises(convergence.GenerationConvergenceError) as excinfo:
        convergence.require_runtime_carrier_members(
            root, manifest_sha256=manifest_sha)

    assert excinfo.value.code in {"TUNNEL_CARRIER_MEMBER_UNSAFE",
                                  "TUNNEL_CARRIER_PATH_UNSAFE"}


# ---------------------------------------------------------------------------
# P3 Correction #1 — Finding 2: child process incarnation identity.
# ---------------------------------------------------------------------------
def _current_identity():
    return dict(installation.windows.ProcessHandle(os.getpid()).identity())


def test_live_child_identity_accepts_only_the_exact_incarnation():
    # The accepted executable is the observed process image, not the venv
    # launcher that sys.executable may point at.
    image = Path(_current_identity()["executable"])
    parent = os.getppid()

    identity = installation._live_child_identity(
        os.getpid(), expected_executable=image, expected_parent_pid=parent)

    assert identity is not None
    assert identity["pid"] == os.getpid()
    assert identity["creation_time"] > 0
    assert identity["parent_pid"] == parent


def test_live_child_identity_rejects_every_incarnation_attack():
    image = Path(_current_identity()["executable"])
    parent = os.getppid()
    dead_pid = 0x7FFFFFF0

    checks = {
        "wrong_executable": (os.getpid(), Path("C:/other/python.exe"), parent),
        "wrong_parent": (os.getpid(), image, os.getpid()),
        "dead_or_unknown": (dead_pid, image, parent),
        "invalid_pid": (0, image, parent),
    }
    for label, (pid, executable, expected_parent) in checks.items():
        assert installation._live_child_identity(
            pid, expected_executable=executable,
            expected_parent_pid=expected_parent) is None, label


def test_attested_child_identity_shape_is_closed():
    good = _current_identity()
    good["parent_pid"] = os.getppid()
    good["creation_time"] = int(good["creation_time"])
    assert installation._attested_child_identity(dict(good)) == good
    for mutate in (
            lambda value: value.pop("owner_sid"),
            lambda value: value.update(pid=0),
            lambda value: value.update(creation_time="now"),
            lambda value: value.update(executable=""),
            lambda value: value.update(parent_pid=0),
            lambda value: value.update(ancestor_pids=["x"]),
            lambda value: value.update(extra=True)):
        broken = dict(good)
        mutate(broken)
        assert installation._attested_child_identity(broken) is None


# ---------------------------------------------------------------------------
# P3 Correction #2 — Finding 2: the contract must describe the implementation
# that is actually executed (Cloudflared bundled INSIDE tunnel-client), and a
# standalone cloudflared.exe must carry no production execution authority.
# ---------------------------------------------------------------------------
def _unused_standalone_cloudflared(tmp_path):
    """A perfectly matching standalone file that nothing ever executes."""
    path = tmp_path / "external-dependencies" / "cloudflared" / "cloudflared.exe"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"unused standalone cloudflared")
    return {"name": "cloudflared", "locator": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "version": "2026.7.2", "provenance": "CLOUDFLARE_RELEASE:2026.7.2"}


def test_bundled_cloudflared_identity_parses_only_from_mechanical_output():
    parsed = convergence.parse_bundled_cloudflared(BUNDLED_OUTPUT)

    assert parsed == _BUNDLED
    # Without the machine-reported release commit there is no identity at all.
    assert convergence.parse_bundled_cloudflared(
        "bundled cloudflared 2026.7.2\n"
        "module: github.com/cloudflare/cloudflared@v0.0.0-x\n") is None
    assert convergence.parse_bundled_cloudflared("") is None
    assert convergence.parse_bundled_cloudflared(None) is None


def test_bundled_identity_is_observed_from_the_executed_binary(tmp_path,
                                                               monkeypatch):
    """The inspection source is the executed tunnel-client, never a side file."""
    observed = {}

    class Result:
        returncode = 0
        stdout = BUNDLED_OUTPUT.encode("utf-8")

    def fake_run(command, **kwargs):
        observed["command"] = list(command)
        return Result()

    monkeypatch.setattr(convergence.subprocess, "run", fake_run)
    executable = tmp_path / "tunnel-client.exe"

    assert convergence.observe_bundled_cloudflared(executable) == _BUNDLED
    assert observed["command"] == [str(executable), "cloudflared", "version"]


@pytest.mark.parametrize("attack", [
    "version-drift", "commit-drift", "module-drift", "wrong-owner",
    "unobserved", "malformed-output",
])
def test_bundled_identity_drift_fails_closed(tmp_path, monkeypatch, attack):
    """A drifted bundled identity can never be promoted to an accepted one."""
    class Result:
        returncode = 0

    if attack == "unobserved":
        def fake_run(command, **kwargs):
            raise OSError("inspection unavailable")
    else:
        if attack == "version-drift":
            output = BUNDLED_OUTPUT.replace("2026.7.2", "2026.9.9")
        elif attack == "commit-drift":
            output = BUNDLED_OUTPUT.replace(BUNDLED_RELEASE_COMMIT, "0" * 40)
        elif attack == "module-drift":
            output = BUNDLED_OUTPUT.replace(
                "github.com/cloudflare/cloudflared@",
                "github.com/attacker/cloudflared@")
        elif attack == "wrong-owner":
            output = BUNDLED_OUTPUT.replace("tunnel-client maintainers",
                                            "someone else")
        else:
            output = "not a version report"
        Result.stdout = output.encode("utf-8")

        def fake_run(command, **kwargs):
            return Result()

    monkeypatch.setattr(convergence.subprocess, "run", fake_run)

    with pytest.raises(convergence.GenerationConvergenceError) as excinfo:
        convergence.require_bundled_cloudflared(
            tmp_path / "tunnel-client.exe", dict(_BUNDLED))

    assert excinfo.value.code in {
        "TUNNEL_BUNDLED_CLOUDFLARED_UNOBSERVED",
        "TUNNEL_BUNDLED_CLOUDFLARED_IDENTITY_MISMATCH",
        "TUNNEL_BUNDLED_CLOUDFLARED_INVALID"}


def test_unused_standalone_cloudflared_cannot_rescue_admission(tmp_path):
    """A matching standalone file provides zero production execution authority."""
    contract = _host_contract(tmp_path)
    unused = _unused_standalone_cloudflared(tmp_path)

    # The file matches its own declared hash and version.
    assert unused["sha256"] == hashlib.sha256(
        Path(unused["locator"]).read_bytes()).hexdigest()
    # It is still not an admissible dependency row.
    with pytest.raises(convergence.GenerationConvergenceError):
        convergence.validate_external_dependencies(
            [*contract["tunnel_dependencies"], unused])
    # And it cannot change the accepted bundled identity.
    assert contract["bundled_cloudflared"] == _BUNDLED

    observed = _observations(contract)
    assert convergence.evaluate_convergence(contract, observed)["status"] == \
        "CONVERGED"

    # Drifting the executed implementation's bundled identity flips the tunnel
    # carrier to NOT_READY even though the standalone file is untouched.  The
    # drift is injected through observations, so the stored contract stays valid.
    observed["tunnel"]["restart_contract"] = dict(
        contract["tunnel_restart"],
        bundled_cloudflared=dict(
            _BUNDLED, version="2026.9.9",
            provenance="CLOUDFLARE_BUNDLED_RELEASE:2026.9.9"))
    status = convergence.evaluate_convergence(contract, observed)
    assert status["carriers"]["tunnel"]["checks"]["restart_contract"] is False
    assert status["status"] == "NOT_READY"


def test_restart_contract_binds_the_dependency_rows(tmp_path):
    contract = _host_contract(tmp_path)
    normalized = convergence.validate_external_dependencies(
        contract["tunnel_dependencies"])

    assert convergence.validate_external_dependencies(
        contract["tunnel_restart"]["tunnel_dependencies"]) == normalized
    assert [item["name"] for item in normalized] == ["tunnel-client"]
    assert contract["tunnel_restart"]["bundled_cloudflared"] == _BUNDLED
    assert contract["tunnel_restart"]["external_dependency_contract_sha256"] == \
        convergence.external_dependency_contract_sha256(normalized)
    assert contract["tunnel_restart"]["external_dependency_contract_sha256"] == \
        convergence.external_dependency_contract_sha256(normalized)
    assert contract["tunnel_restart"]["external_dependency_contract_sha256"] == \
        convergence.external_dependency_contract_sha256(
            contract["tunnel_dependencies"])
