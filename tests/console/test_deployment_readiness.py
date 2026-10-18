"""Explicit deployment profiles; these are predicate tests, not Native proof."""
import copy
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import generation_convergence as g
from tests.console.test_generation_convergence import _artifact_contract, _host_contract, _observations


def local_contract():
    return g.build_host_contract(artifact_contract=_artifact_contract(),
        selected_manifest_sha256="d" * 64,
        controller_artifact={"archive_sha256": "e" * 64, "manifest_sha256": "f" * 64},
        tasks={"gateway": {"name": "gateway", "identity": "1" * 64}},
        inactive_tasks={r: {"name": r, "identity": None} for r in ("console", "tunnel")},
        legacy_tasks={n: None for n in ("EMH-Console-Watchdog", "EMH-Console-Autostart", "EMH-MCP-Tunnel")},
        tunnel_dependencies=None, tunnel_dependency_root=None, tunnel_restart=None,
        deployment_profile="LOCAL_CORE")


def local_observations(c):
    generation = c["generation_id"]
    return {"gateway": {"successor_present": True, "task_name": "gateway",
        "task_identity": "1" * 64, "restart_generation": generation,
        "resident_generation": generation, "enabled": True, "running": True},
        "local_cli": {"selected_generation": generation, **c["local_cli"]},
        "inactive_tasks": {r: {"retired": True} for r in ("console", "tunnel")},
        "legacy_lifecycle_disabled": True, "snapshot_consistent": True}


def test_local_core_does_not_require_remote_material_or_optional_tasks():
    c = local_contract()
    assert g.validate_host_contract(c) is c
    result = g.evaluate_convergence(c, local_observations(c))
    assert result["status"] == "CONVERGED"
    assert result["required_roles"] == ["gateway", "local_cli"]
    assert result["readiness"] == {"local": "READY", "remote": "NOT_ENABLED", "full": "NOT_ENABLED"}
    assert result["carriers"]["console"]["status"] == "NOT_ENABLED"
    assert c["tunnel_restart"] is None and set(c["tasks"]) == {"gateway"}


@pytest.mark.parametrize("field", ["contract_version", "deployment_profile", "tasks", "inactive_tasks", "external_ingress"])
def test_missing_or_malformed_profile_never_defaults_local(field):
    c = local_contract()
    del c[field]
    with pytest.raises(g.GenerationConvergenceError):
        g.validate_host_contract(c)
    assert g.evaluate_convergence(c, {})["status"] == "NOT_READY"


@pytest.mark.parametrize("attack", ["unknown", "full-tag", "empty-roles", "extra-role", "remote-config", "same-task"])
def test_profile_is_a_closed_persistent_contract(attack):
    c = local_contract()
    if attack == "unknown": c["deployment_profile"] = "PERSONAL"
    elif attack == "full-tag": c["contract_version"] = g.HOST_CONTRACT_VERSION
    elif attack == "empty-roles": c["tasks"] = {}
    elif attack == "extra-role": c["tasks"]["console"] = {"name": "console", "identity": "2" * 64}
    elif attack == "remote-config": c["tunnel_dependencies"] = []
    else: c["inactive_tasks"]["tunnel"]["name"] = "gateway"
    with pytest.raises(g.GenerationConvergenceError): g.validate_host_contract(c)


@pytest.mark.parametrize("attack", ["gateway", "cli", "legacy", "console", "tunnel", "snapshot"])
def test_unknown_or_conflicting_observation_never_admits_local(attack):
    c = local_contract(); obs = local_observations(c)
    if attack == "gateway": obs["gateway"]["running"] = False
    elif attack == "cli": obs["local_cli"]["selected_generation"] = "0" * 64
    elif attack == "legacy": obs["legacy_lifecycle_disabled"] = False
    elif attack == "snapshot": obs["snapshot_consistent"] = False
    else: del obs["inactive_tasks"][attack]
    assert g.evaluate_convergence(c, obs)["status"] == "NOT_READY"


def test_original_full_contract_and_all_roles_remain_required(tmp_path):
    c = _host_contract(tmp_path)
    assert c["contract_version"] == g.HOST_CONTRACT_VERSION
    assert g.deployment_profile(c) == "FULL"
    for role in ("gateway", "console", "tunnel"):
        obs = _observations(c)
        obs[role]["running"] = False
        assert g.evaluate_convergence(c, obs)["status"] == "NOT_READY"


def test_local_cli_still_binds_selected_interpreter_modules_and_artifact(tmp_path):
    c = local_contract(); root = tmp_path / "selected"
    args = dict(host_contract=c, selected_manifest_sha256="d" * 64,
        convergence_status=g.evaluate_convergence(c, local_observations(c)),
        selected_install_root=root, carrier_root=root, executable=root / "python.exe",
        launcher=root / "console/emh.py", module_origins={p: root / p for p in g.LOCAL_CLI_MODULES},
        runtime_contract_value={"artifact_contract": c["artifact_contract"], "runtime_manifest_sha256": "d" * 64})
    assert g.classify_local_cli_ingress(**args)["production_write_ingress_allowed"]
    for field, value in (("executable", root / "other.exe"), ("carrier_root", tmp_path / "other"),
                         ("selected_manifest_sha256", "0" * 64)):
        bad = copy.deepcopy(args); bad[field] = value
        assert not g.classify_local_cli_ingress(**bad)["production_write_ingress_allowed"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kernel TCP owner")
def test_native_loopback_tuple_binds_actual_kernel_process(record_property):
    import os
    import socket
    from console_runtime import windows_installation as windows
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client.connect(listener.getsockname())
        accepted, _ = listener.accept()
        with accepted:
            actual = windows.loopback_connection_owner(client.getsockname(), client.getpeername())
            assert actual == os.getpid()
            with pytest.raises(windows.WindowsInstallationError):
                windows.loopback_connection_owner(("127.0.0.1", 1), client.getpeername())
            record_property("native_tcp_owner", {"client": client.getsockname(),
                "server": client.getpeername(), "actual_pid": actual,
                "current_pid": os.getpid(), "socket_owner_substitution": False,
                "wrong_tuple_refused": True, "production_authority": False})
