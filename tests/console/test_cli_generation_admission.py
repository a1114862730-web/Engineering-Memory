"""Local CLI production-write generation binding and bypass attacks."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))

from console.emh import main  # noqa: E402
from console_runtime import generation_convergence as generations  # noqa: E402
from console_runtime import installation  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402
from console_runtime.receipt_producer import ReceiptProducer  # noqa: E402
from tools.sqlite_restore_lab import freeze_seed, receipt_for  # noqa: E402


ROLE_PATHS = (
    "console/console_runtime/installation.py",
    "console/console_runtime/server.py",
    "console/console_runtime/resident.py",
    "console/console_runtime/tunnel_resident.py",
)


@pytest.mark.parametrize("explicit", [True, False])
def test_cli_control_root_reaches_original_route_selection(tmp_path, monkeypatch, explicit):
    import console.emh as cli
    root = tmp_path / "explicit-control"
    root.mkdir()
    if explicit: monkeypatch.setenv("EMH_CONTROL_ROOT", str(root))
    else: monkeypatch.delenv("EMH_CONTROL_ROOT", raising=False)
    observed, dispatched = [], []
    original = installation.selected_cli_routes
    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        observed.append((kwargs.get("control_root"), result))
        return result
    monkeypatch.setattr(installation, "selected_cli_routes", observe)
    # Keep actual CLI parsing and actual route selection. The health renderer
    # alone is replaced to avoid opening the unrelated daily Host data root.
    monkeypatch.setattr(cli, "cmd_status", lambda args: dispatched.append(True) or 0)
    assert cli.main(["status"]) == 0
    assert observed == [(str(root) if explicit else None, None)]
    assert dispatched == [True]


@pytest.mark.parametrize("value,expected", [("", "CONTROL_ROOT_INVALID"),
    ("relative-control", "ABSOLUTE_CONTROL_ROOT_REQUIRED"),
    ("missing", "CONTROL_ROOT_NOT_FOUND")])
def test_cli_control_root_invalid_input_refuses_before_dispatch(tmp_path, monkeypatch, capsys, value, expected):
    import console.emh as cli
    if value == "missing": value = str(tmp_path / "missing-control")
    monkeypatch.setenv("EMH_CONTROL_ROOT", value)
    dispatched = []
    monkeypatch.setattr(cli, "cmd_status", lambda args: dispatched.append(True) or 0)
    assert cli.main(["status"]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == expected
    assert not dispatched


@pytest.mark.parametrize("fault", [None, "owner", "selected-artifact", "pending"])
def test_cli_selected_routes_keep_original_installation_guards(tmp_path, monkeypatch, fault):
    import os
    for key in ("EMH_INSTALL_ROOT", "EMH_RESOURCE_ROOT", "EMH_DATA_ROOT", "EMH_RUNTIME_ROOT",
                "EMH_CONFIG_ROOT", "EMH_CANONICAL_ROOT", "EMH_RUN_DIR", "EMH_READMODEL_DIR",
                "EMH_DISCOVERY_LOCATOR"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    from tests.console.test_setup_first_write import forward_world
    world, _ = forward_world(tmp_path, monkeypatch, business=False)
    monkeypatch.setattr(installation.windows, "ensure_cache_context", lambda **kwargs: None)
    manager, roots, _gateway = world
    record = manager.read()
    if fault == "owner": record["owner_sid"] = "different-owner"
    elif fault == "selected-artifact":
        record["current"]["artifact"]["manifest_sha256"] = "9" * 64
    elif fault == "pending":
        # A genuine lifecycle intent is used; it must not be mistaken for
        # ordinary CLI write permission by route selection.
        monkeypatch.setattr(manager, "observe", lambda selected: {"status": "INSTALLED_STOPPED"})
        monkeypatch.setattr(manager, "resume", lambda **kw: {"test_pause": True})
        manager.request("stop")
        record = manager.read()
    if fault in ("owner", "selected-artifact"):
        (manager.root / installation.RECORD).write_text(json.dumps(record), encoding="utf-8")
    before = (manager.root / installation.RECORD).read_bytes()
    if fault:
        with pytest.raises(installation.InstallationError):
            installation.selected_cli_routes(roots.install_root, control_root=manager.root)
    else:
        result = installation.selected_cli_routes(roots.install_root, control_root=manager.root)
        assert result.data_root == roots.data_root and result.install_root == roots.install_root
    assert (manager.root / installation.RECORD).read_bytes() == before


def _artifact_contract(source="a"):
    return generations.build_artifact_contract(
        source={"repository": "Engineering-Memory", "commit": source * 40,
                "tree": chr(ord(source) + 1) * 40},
        files=[{"path": path, "sha256": "%064x" % (index + 1), "size": 10}
               for index, path in enumerate(ROLE_PATHS)],
        application_identity={"identity_version": "TEST_APPLICATION_IDENTITY",
                              "file_count": 4, "subtree_sha256": "c" * 64})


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


def _host_contract(tmp_path, artifact=None):
    """Only tunnel-client is executed; Cloudflared is bundled inside it."""
    dependency_root = tmp_path / "external-dependencies"
    client = dependency_root / "tunnel-client" / "tunnel-client.exe"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_bytes(b"isolated tunnel client")
    selected_artifact = artifact or _artifact_contract()
    tasks = {
        "gateway": {"name": "EMH-MCP-Gateway", "identity": "1" * 64},
        "console": {"name": installation.CONSOLE_TASK, "identity": "2" * 64},
        "tunnel": {"name": installation.TUNNEL_TASK, "identity": "3" * 64},
    }
    dependencies = [
        {"name": "tunnel-client", "locator": str(client),
         "sha256": hashlib.sha256(client.read_bytes()).hexdigest(),
         "version": "test", "provenance":
             "OPENAI_TUNNEL_CLIENT_RELEASE:test"},
    ]
    restart = {
        "interpreter": "pythonw.exe",
        "wrapper_module": "console_runtime.tunnel_resident",
        "selected_runtime_root": str(tmp_path / "selected"),
        "generation_id": selected_artifact["generation_id"],
        "external_dependency_contract_sha256":
            generations.external_dependency_contract_sha256(dependencies),
        "external_dependency_root": str(dependency_root),
        "runtime_attestation_locator": str(tmp_path / "run" /
                                           installation.TUNNEL_RUNTIME_ATTESTATION),
        "task_identity": tasks["tunnel"]["identity"],
        "task_name": tasks["tunnel"]["name"],
        "tunnel_dependencies": dependencies,
        "bundled_cloudflared": dict(_BUNDLED),
    }
    return generations.build_host_contract(
        artifact_contract=selected_artifact,
        selected_manifest_sha256="d" * 64,
        controller_artifact={"archive_sha256": "e" * 64,
                             "manifest_sha256": "f" * 64},
        tasks=tasks, tunnel_dependencies=dependencies,
        tunnel_dependency_root=str(dependency_root),
        bundled_cloudflared=dict(_BUNDLED),
        tunnel_restart=restart,
        legacy_tasks={"EMH-Console-Watchdog": None,
                      "EMH-Console-Autostart": None,
                      "EMH-MCP-Tunnel": None})


def _module_origins(root):
    return {path: str(Path(root) / path)
            for path in generations.LOCAL_CLI_MODULES}


def _admission_values(tmp_path):
    selected = tmp_path / "selected"
    contract = _host_contract(tmp_path, _artifact_contract("a"))
    return contract, {
        "host_contract": contract,
        "selected_manifest_sha256": contract["selected_manifest_sha256"],
        "convergence_status": {"status": "CONVERGED", "reason_code": None},
        "selected_install_root": selected,
        "runtime_contract_value": {
            "artifact_contract": contract["artifact_contract"],
            "runtime_manifest_sha256": contract["selected_manifest_sha256"],
        },
        "carrier_root": selected,
        "executable": selected / "python.exe",
        "launcher": selected / "console" / "emh.py",
        "module_origins": _module_origins(selected),
    }


def test_exact_selected_local_cli_runtime_is_admitted(tmp_path):
    _contract, values = _admission_values(tmp_path)

    result = generations.classify_local_cli_ingress(**values)

    assert result["production_write_ingress_allowed"] is True
    assert result["generation_status"] == "CONVERGED"
    assert result["write_policy"] == generations.LOCAL_CLI_WRITE_POLICY


def test_windowed_interpreter_requires_separately_proven_resident(tmp_path):
    _, values = _admission_values(tmp_path)
    values.update(executable=values["selected_install_root"] / "pythonw.exe",
                  require_cli_launcher=False)
    assert not generations.classify_local_cli_ingress(**values)["production_write_ingress_allowed"]
    assert generations.classify_local_cli_ingress(**values, resident_process_proven=True)["production_write_ingress_allowed"]
    values["carrier_root"] = tmp_path / "wrong-runtime"
    assert not generations.classify_local_cli_ingress(**values, resident_process_proven=True)["production_write_ingress_allowed"]


@pytest.mark.parametrize("fault", [None, "pid", "creation_time", "owner_sid", "executable", "stale_incarnation", "exited", "control_changed"])
def test_resident_proof_binds_current_process_not_transport(tmp_path, monkeypatch, fault):
    from types import SimpleNamespace
    executable = tmp_path / "pythonw.exe"
    identity = {"pid": 123, "creation_time": 456, "owner_sid": "SID-FIXTURE",
                "executable": str(executable)}
    expected = dict(identity)
    if fault in expected:
        expected[fault] = "DIFFERENT"
    observed = {"status": "OWNERSHIP_CONFLICT" if fault == "stale_incarnation" else "RUNNING",
                "process": expected}
    record = {"revision": 1}
    manager = SimpleNamespace(observe_v2=lambda _: observed,
                              read=lambda: {"revision": 2} if fault == "control_changed" else record)
    class ProcessFixture:
        def __init__(self, pid): pass
        def identity(self): return identity
        def exited(self): return fault == "exited"
        def __enter__(self): return self
        def __exit__(self, *args): pass
    monkeypatch.setattr(installation.windows, "ProcessHandle", ProcessFixture)
    if fault is None:
        installation._require_resident_process_binding(manager, record, executable)
    else:
        with pytest.raises(installation.InstallationError, match="RESIDENT_PROCESS_BINDING_MISMATCH"):
            installation._require_resident_process_binding(manager, record, executable)


def test_pre_correction_guard_only_counterexample_becomes_post_denial(tmp_path):
    contract, values = _admission_values(tmp_path)
    newer_runtime = _artifact_contract("4")
    pre_correction = {
        "selected_generation": contract["generation_id"],
        "cli_runtime_generation": newer_runtime["generation_id"],
        "guard_mode": "V2_WRITABLE",
    }
    pre_correction["production_write_allowed"] = \
        pre_correction["guard_mode"] == "V2_WRITABLE"
    values["runtime_contract_value"] = {
        "artifact_contract": newer_runtime,
        "runtime_manifest_sha256": contract["selected_manifest_sha256"],
    }

    post_correction = generations.classify_local_cli_ingress(**values)

    assert pre_correction["selected_generation"] != \
        pre_correction["cli_runtime_generation"]
    assert pre_correction["production_write_allowed"] is True
    assert post_correction == {
        "production_write_ingress_allowed": False,
        "reason_code": "CLI_RUNTIME_GENERATION_MISMATCH",
        "generation_status": "NOT_READY",
    }


@pytest.mark.parametrize("attack,expected", [
    ("selected-old-cli-new", "CLI_RUNTIME_GENERATION_MISMATCH"),
    ("selected-new-cli-stale", "CLI_RUNTIME_GENERATION_MISMATCH"),
    ("same-source-runtime-unavailable", "CLI_RUNTIME_GENERATION_MISMATCH"),
    ("convergence-not-ready", "CROSS_CARRIER_GENERATION_NOT_CONVERGED"),
    ("generation-contract-missing", "GENERATION_HOST_CONTRACT_INVALID"),
    ("generation-contract-corrupt", "GENERATION_HOST_CONTRACT_INVALID"),
    ("runtime-root-stale", "CLI_RUNTIME_ROOT_MISMATCH"),
    ("executable-bytes-or-origin-drift", "CLI_EXECUTABLE_IDENTITY_MISMATCH"),
    ("restart-launcher-stale", "CLI_LAUNCHER_IDENTITY_MISMATCH"),
    ("loaded-module-drift", "CLI_MODULE_ORIGIN_MISMATCH"),
])
def test_local_cli_generation_attacks_fail_closed(tmp_path, attack, expected):
    contract, values = _admission_values(tmp_path)
    if attack == "selected-old-cli-new":
        values["runtime_contract_value"] = {
            "artifact_contract": _artifact_contract("4"),
            "runtime_manifest_sha256": contract["selected_manifest_sha256"],
        }
    elif attack == "selected-new-cli-stale":
        newer = _host_contract(tmp_path / "newer", _artifact_contract("4"))
        values["host_contract"] = newer
        values["selected_manifest_sha256"] = newer["selected_manifest_sha256"]
    elif attack == "same-source-runtime-unavailable":
        values["runtime_contract_value"] = None
    elif attack == "convergence-not-ready":
        values["convergence_status"] = {
            "status": "NOT_READY",
            "reason_code": "CROSS_CARRIER_GENERATION_NOT_CONVERGED",
        }
    elif attack == "generation-contract-missing":
        values["host_contract"] = None
    elif attack == "generation-contract-corrupt":
        corrupt = dict(contract)
        corrupt.pop("local_cli")
        values["host_contract"] = corrupt
    elif attack == "runtime-root-stale":
        values["carrier_root"] = tmp_path / "mutable-checkout-108995c0"
    elif attack == "executable-bytes-or-origin-drift":
        values["executable"] = tmp_path / "mutable-python.exe"
    elif attack == "restart-launcher-stale":
        values["launcher"] = tmp_path / "stale" / "console" / "emh.py"
    else:
        origins = dict(values["module_origins"])
        origins["console/console_runtime/receipt_gateway.py"] = \
            tmp_path / "mutable" / "receipt_gateway.py"
        values["module_origins"] = origins

    result = generations.classify_local_cli_ingress(**values)

    assert result["production_write_ingress_allowed"] is False
    assert result["reason_code"] == expected
    assert result["generation_status"] == "NOT_READY"


def test_guard_not_writable_denies_before_generation_classification(
        tmp_path, monkeypatch):
    def blocked(_path):
        raise installation.InstallationError("PRODUCTION_WRITE_BLOCKED")

    monkeypatch.setattr(installation, "candidate_mutation_context", blocked)

    with pytest.raises(installation.InstallationError,
                       match="PRODUCTION_WRITE_BLOCKED"):
        installation.require_local_cli_write_generation(
            tmp_path / "candidates.jsonl", carrier_root=tmp_path,
            executable=tmp_path / "python.exe",
            launcher=tmp_path / "console" / "emh.py",
            module_origins=_module_origins(tmp_path))


def _gateway(root):
    freeze_seed(root)
    return OrchestratorGateway(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")


def _canonical_snapshot(root):
    return {name: (root / "canonical" / name).read_bytes()
            for name in ("events.jsonl", "journal_head.json", "checkpoint_head.json")}


def _force_selected_old_source_new(monkeypatch, tmp_path):
    old_contract = _host_contract(tmp_path / "old", _artifact_contract("a"))
    new_contract = _artifact_contract("4")
    selected = tmp_path / "selected-old"
    state = tmp_path / "state"
    record = {
        "version": installation.VERSION_V2,
        "current": {
            "selection_id": "1" * 32,
            "artifact": {"archive_sha256": "2" * 64,
                         "manifest_sha256": old_contract["selected_manifest_sha256"]},
            "layout": "split_setup",
            "roots": {"install_root": str(selected),
                      "resource_root": str(selected),
                      "data_root": str(state / "data"),
                      "runtime_root": str(state / "run"),
                      "config_root": str(state / "config")},
        },
        "guard": {"mode": "V2_WRITABLE", "generation": old_contract},
    }

    class SyntheticInstallation:
        def __init__(self, control_root, *, scheduler=None):
            self.root = Path(control_root)

        def read(self):
            return record

        def production_generation_status(self, _record=None):
            return {"status": "CONVERGED", "reason_code": None}

    monkeypatch.setattr(installation, "candidate_mutation_context", lambda _path: {
        "control_root": str(tmp_path / "control"),
        "selection_id": record["current"]["selection_id"],
        "revision": 7,
    })
    monkeypatch.setattr(installation, "Installation", SyntheticInstallation)
    monkeypatch.setattr(installation.windows, "path_guard", lambda _path: nullcontext())
    monkeypatch.setattr(generations, "runtime_contract", lambda _root=None: {
        "artifact_contract": new_contract,
        "runtime_manifest_sha256": old_contract["selected_manifest_sha256"],
    })


@pytest.mark.parametrize("route", [
    "gateway-submit", "gateway-default-transport", "receipt-gateway-direct",
    "receipt-gateway-private-core", "producer-helper", "produce-submit",
])
def test_every_cli_receipt_route_crosses_generation_gate_without_canonical_effect(
        tmp_path, monkeypatch, capsys, route):
    world = tmp_path / ("world-" + route)
    gateway = _gateway(world)
    before = _canonical_snapshot(world)
    _force_selected_old_source_new(monkeypatch, tmp_path / ("binding-" + route))
    receipt = receipt_for("CLI-GENERATION-" + route.upper())

    if route == "gateway-submit":
        body = gateway.submit_engineering_receipt(receipt, transport="CLI")
    elif route == "gateway-default-transport":
        body = gateway.submit_engineering_receipt(receipt)
    elif route == "receipt-gateway-direct":
        body = gateway.receipts.submit(receipt, transport="CLI")
    elif route == "receipt-gateway-private-core":
        body = gateway.receipts._submit(receipt, transport="CLI")
    elif route == "producer-helper":
        body = ReceiptProducer(ROOT, gateway=gateway).submit_gateway(
            receipt, transport="CLI")
    else:
        monkeypatch.setenv("EMH_CANONICAL_ROOT", str(world / "canonical"))
        monkeypatch.setenv("EMH_RUN_DIR", str(world / "run"))
        monkeypatch.setenv("EMH_READMODEL_DIR", str(world / "readmodel"))
        task = {
            "project_id": "project:sandbox-alpha",
            "goal_id": "GOAL-CLI-GENERATION",
            "task_id": "PRODUCE-SUBMIT",
            "actor": "WEB_CHATGPT",
            # This denial probe has no source-edit facts to ingest. Avoid
            # capturing the unrelated checkout/test-output dirty inventory.
            "actor_role": "READ_ONLY_REVIEWER",
            "receipt_type": "CONSTRUCTION",
            "outcome": {"result": "PASS", "resulting_state": {"status": "TEST"}},
        }
        task_path = tmp_path / "task-result.json"
        output_path = tmp_path / "receipt-output.json"
        task_path.write_text(json.dumps(task), encoding="utf-8")
        assert main(["produce-receipt", "--task-result", str(task_path),
                     "--output", str(output_path), "--repo-root", str(ROOT),
                     "--submit"]) == 2
        produced = json.loads(capsys.readouterr().out)
        assert "gateway" in produced, produced
        body = produced["gateway"]

    assert body["ingestion_status"] == "REJECTED"
    assert body["reason_code"] == "CLI_RUNTIME_GENERATION_MISMATCH"
    assert body["candidate_created"] is False
    assert body["canonical_effect"] == "NONE"
    assert _canonical_snapshot(world) == before
    assert gateway.write_loop.store.all() == []


def test_read_only_cli_command_does_not_require_generation_admission(
        tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("read-only validation must not consult write generation")

    monkeypatch.setattr(installation, "require_local_cli_write_generation", forbidden)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt_for("READ-ONLY-VALIDATE")),
                            encoding="utf-8")

    assert main(["validate-receipt", "--file", str(receipt_path)]) == 0


def test_canonical_capable_candidate_cli_route_cannot_bypass_generation_gate(
        tmp_path, monkeypatch, capsys):
    world = tmp_path / "candidate-cli-world"
    gateway = _gateway(world)
    before = _canonical_snapshot(world)
    monkeypatch.setenv("EMH_CANONICAL_ROOT", str(world / "canonical"))
    monkeypatch.setenv("EMH_RUN_DIR", str(world / "run"))
    monkeypatch.setenv("EMH_READMODEL_DIR", str(world / "readmodel"))
    _force_selected_old_source_new(monkeypatch, tmp_path / "candidate-cli-binding")

    assert main(["candidate", "approve", "CAND-NOT-REACHED"]) == 2
    body = json.loads(capsys.readouterr().out)

    assert body == {
        "status": "BLOCKED",
        "reason_code": "CLI_RUNTIME_GENERATION_MISMATCH",
        "generation_status": "NOT_READY",
        "candidate_created": False,
        "canonical_effect": "NONE",
    }
    assert _canonical_snapshot(world) == before
    assert gateway.write_loop.store.all() == []
