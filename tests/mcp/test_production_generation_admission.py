"""Real MCP production-write generation admission regressions.

Every store and runtime manifest in this module is isolated under pytest's
temporary root.  The tests exercise build_mcp_server, real tool registration,
the production-write wrapper, and the real Receipt Gateway.
"""
from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from console_runtime import generation_convergence as generations
from console_runtime import installation
from console_runtime.mcp_server import build_mcp_server
from tools.sqlite_restore_lab import freeze_seed, receipt_for


PROJECT = "project:sandbox-alpha"
CREDENTIAL = "generation-admission-test-credential-0001"
REAL_RUNTIME_CONTRACT = generations.runtime_contract
REAL_INSTALLATION = installation.Installation
REAL_ATTESTATION_FROM_HEADERS = generations.attestation_from_headers
ROLE_PATHS = (
    "console/console_runtime/installation.py",
    "console/console_runtime/server.py",
    "console/console_runtime/resident.py",
    "console/console_runtime/tunnel_resident.py",
)


def _application_identity():
    return {
        "identity_version": "EMH_APPLICATION_SUBTREE_IDENTITY_V1",
        "file_count": 4,
        "subtree_sha256": "c" * 64,
    }


@pytest.mark.parametrize("attack", ["local", "forwarded-tunnel", "wrong-command", "unproven-socket", "raw-change"])
def test_local_profile_real_http_wrapper_with_disclosed_os_peer_facts(tmp_path, monkeypatch, attack, record_property):
    """Real controller/evaluator/HTTP/auth/pipeline; OS and artifact fixture only.

    In particular, this does NOT use install_converged_generation_admission's
    synthetic CONVERGED. Native TCP ownership has a separate kernel test.
    """
    import sys
    from types import SimpleNamespace
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console"))
    import test_committed_v2_upgrade as upgrade_tests
    from tests.console.test_local_upgrade_path import prepare_local_runtime
    from test_setup_first_write import forward_runtime, _full_readback
    from console_runtime import committed_upgrade as upgrade
    monkeypatch.setattr(installation, "Installation", REAL_INSTALLATION)
    monkeypatch.setattr(generations, "runtime_contract", REAL_RUNTIME_CONTRACT)
    monkeypatch.setattr(generations, "attestation_from_headers", REAL_ATTESTATION_FROM_HEADERS)
    monkeypatch.setattr(upgrade_tests, "prepare_normal_runtime", prepare_local_runtime)
    fixture = forward_runtime.__wrapped__(tmp_path, monkeypatch, SimpleNamespace(param="normal-upgrade"))
    f = next(fixture)
    try:
        manager, roots, gateway = f["world"]
        card, first = f["normal_card"]
        assert upgrade.resume(manager, card)["status"] == "ADMISSION_OPEN"
        _full_readback(roots, gateway, gateway.receipts.submit(first, transport="CLI"))
        assert upgrade.finalize(manager, card)["status"] == "UPGRADE_FINALIZED"
        mcp, gateway = build_mcp_server(root_routes=roots, projection_restore_enabled=True)
        gateway.actors.register("GENERATION_TEST", credential=CREDENTIAL)
        gateway.bind_actor_project("GENERATION_TEST", PROJECT)
        active = REAL_RUNTIME_CONTRACT(roots.install_root)
        assert active is not None
        monkeypatch.setattr(generations, "runtime_contract",
            lambda runtime_root=None: REAL_RUNTIME_CONTRACT(runtime_root) if runtime_root is not None else active)
        original_handle = installation.windows.ProcessHandle
        original_details = installation.windows.process_details
        pid = 987603
        selected_executable = str(roots.install_root / "pythonw.exe")
        class ConnectorProcess:
            def __new__(cls, value):
                return object.__new__(cls) if value == pid else original_handle(value)
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def exited(self): return False
            def identity(self):
                return {"pid": pid, "creation_time": 1004, "owner_sid": "synthetic-owner",
                    "executable": str(tmp_path / "tunnel-client.exe") if attack == "forwarded-tunnel" else selected_executable}
        calls = []
        def socket_owner(client, server):
            calls.append((client, server))
            if attack == "unproven-socket":
                raise installation.windows.WindowsInstallationError("LOCAL_CONNECTOR_SOCKET_UNPROVEN")
            return pid
        def process_details(value, **kwargs):
            if value != pid: return original_details(value, **kwargs)
            if attack == "raw-change":
                p = manager.root / installation.RECORD
                p.write_bytes(p.read_bytes() + b" ")  # Explicit hostile test injection.
            module = "untrusted.forwarder" if attack == "wrong-command" else "console_runtime.stdio_connector"
            return {"parent_pid": 1, "argv": [selected_executable, "-I", "-B", "-m", module, "--profile-id", "fixture"]}
        monkeypatch.setattr(installation.windows, "ProcessHandle", ConnectorProcess)
        monkeypatch.setattr(installation.windows, "process_details", process_details)
        monkeypatch.setattr(installation.windows, "loopback_connection_owner", socket_owner)
        before_store = roots.candidate_store_path.read_bytes()
        before_control = (manager.root / installation.RECORD).read_bytes()
        headers = generations.attestation_headers(generations.runtime_manifest_attestation(roots.install_root))
        if attack == "forwarded-tunnel":
            headers.update({"x-emh-deployment-profile": "LOCAL_CORE",
                            "x-forwarded-for": "127.0.0.1"})
        result = _call_tool(mcp, "emh_submit_engineering_receipt",
            {"receipt": _receipt("local-mcp-" + attack)}, extra_headers=headers)
        body = result.structuredContent
        assert calls  # The actual authenticated_call branch reached the new OS proof.
        if attack == "local":
            assert body["ingestion_status"] == "ACCEPTED", body
            _full_readback(roots, gateway, body)
        else:
            assert body["status"] == "PRODUCTION_INGRESS_GENERATION_REJECTED", body
            expected_reason = ("LOCAL_CONNECTOR_CONTROL_CHANGED" if attack == "raw-change" else
                "LOCAL_CONNECTOR_PROVENANCE_UNAVAILABLE" if attack == "unproven-socket" else
                "LOCAL_CONNECTOR_PROCESS_MISMATCH")
            assert body["result"]["reason_code"] == expected_reason
            assert roots.candidate_store_path.read_bytes() == before_store
        assert (manager.root / installation.RECORD).read_bytes() == before_control + (b" " if attack == "raw-change" else b"")
        record_property("actual_mcp_entry", {"attack": attack, "result": body,
            "os_peer_calls": calls, "control_sha256_before": installation.artifacts.digest_bytes(before_control),
            "control_sha256_after": installation.artifacts.digest_file(manager.root / installation.RECORD),
            "candidate_changed": roots.candidate_store_path.read_bytes() != before_store,
            "substitutions": ["Scheduler", "Windows_processes", "ACL", "artifact_qualification", "peer_OS_facts"],
            "actual": ["authenticated_call", "Actor_authentication", "membership", "production_generation_status", "local_connector_request", "ReceiptGateway"]})
    finally:
        try: next(fixture)
        except StopIteration: pass


def _artifact_contract():
    files = [
        {"path": path, "sha256": "%064x" % (index + 1), "size": 10}
        for index, path in enumerate(ROLE_PATHS)
    ]
    return generations.build_artifact_contract(
        source={
            "repository": "Engineering-Memory",
            "commit": "a" * 40,
            "tree": "b" * 40,
        },
        files=files,
        application_identity=_application_identity(),
    )


def _write_runtime_manifest(root: Path, contract, *, source=None):
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source": source if source is not None else contract["source"],
        "application_identity": _application_identity(),
        "production_generation_contract": contract,
    }
    (root / "runtime-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True), encoding="utf-8")


def _receipt(task):
    value = receipt_for(task)
    value["extensions"] = {
        "observation": {
            "observed_at": "2026-09-21T00:00:00Z",
            "target": "generation-admission-fixture",
            "target_revision": None,
        }
    }
    value["facts"] = [{"fact": "generation admission regression " + task}]
    return value


def _server(root: Path, **server_options):
    freeze_seed(root)
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
        projection_restore_enabled=True,
        **server_options,
    )
    gateway.actors.register("GENERATION_TEST", credential=CREDENTIAL)
    gateway.bind_actor_project("GENERATION_TEST", PROJECT)
    return mcp, gateway


def _canonical_snapshot(root: Path):
    canonical = root / "canonical"
    return {
        name: (canonical / name).read_bytes()
        for name in ("events.jsonl", "journal_head.json", "checkpoint_head.json")
    }


def _call_tool(mcp, name, arguments, *, extra_headers=None, following=()):
    app = mcp.streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            headers = {"Authorization": "Bearer " + CREDENTIAL}
            headers.update(extra_headers or {})
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1:8790",
                    headers=headers) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        first = await session.call_tool(name, arguments)
                        if following:
                            return [first] + [await session.call_tool(n, a) for n, a in following]
                        return first

    return anyio.run(run)


def _use_runtime_root(monkeypatch, root):
    monkeypatch.setattr(
        generations, "runtime_contract", lambda: REAL_RUNTIME_CONTRACT(root))
    monkeypatch.setattr(
        generations, "attestation_from_headers", REAL_ATTESTATION_FROM_HEADERS)


def _install_converged_selection(monkeypatch, active):
    original_installation = installation.Installation
    artifact_contract = active["artifact_contract"]
    selected_manifest = active["runtime_manifest_sha256"]

    class ConvergedInstallation:
        def __new__(cls, *args, **kwargs):
            if kwargs.get("scheduler") is not None:
                return original_installation(*args, **kwargs)
            return object.__new__(cls)

        def read(self):
            return {
                "version": installation.VERSION_V2,
                "current": {
                    "artifact": {
                        "archive_sha256": "e" * 64,
                        "manifest_sha256": selected_manifest,
                    }
                },
                "guard": {
                    "mode": "V2_WRITABLE",
                    "generation": {"artifact_contract": artifact_contract},
                },
            }

        def production_generation_status(self, record=None):
            return {"status": "CONVERGED", "reason_code": None}

    monkeypatch.setattr(installation, "Installation", ConvergedInstallation)


@pytest.mark.parametrize("inherited", [None, "", "foreign", "correct", "flipped-after-bind"])
def test_qi18_managed_control_root_is_bound_through_actual_mcp_write_wrapper(
        setup_wire, tmp_path, monkeypatch, inherited, record_property):
    """Actual control/HTTP/auth/guard/pipeline; OS and runtime are substituted."""
    _old_mcp, _old_gateway, manager, roots, headers = setup_wire
    control = manager.root
    seen = []
    def exact_factory(root=None, **kwargs):
        seen.append(None if root is None else str(root))
        if root is None or Path(root) != control:
            raise installation.InstallationError("QI18_FOREIGN_OR_DEFAULT_ROOT_CONSULTED")
        return REAL_INSTALLATION(root, **kwargs)
    monkeypatch.setattr(installation, "Installation", exact_factory)
    if inherited is None:
        monkeypatch.delenv("EMH_CONTROL_ROOT", raising=False)
    else:
        monkeypatch.setenv("EMH_CONTROL_ROOT", str(control) if inherited == "correct"
            else "" if inherited == "" else str(tmp_path / "foreign"))
    mcp, gateway = build_mcp_server(root_routes=roots, projection_restore_enabled=True,
                                   installation_control_root=control)
    if inherited == "flipped-after-bind":
        monkeypatch.setenv("EMH_CONTROL_ROOT", str(tmp_path / "later-foreign"))
    call = _call_tool(mcp, "emh_submit_engineering_receipt",
        {"receipt": _receipt("QI18-BOUND-" + str(inherited))}, extra_headers=headers)
    result = call.structuredContent
    assert result and result["ingestion_status"] == "ACCEPTED", result
    assert seen and set(seen) == {str(control)}
    assert len(gateway.write_loop.store.all()) == 1
    record_property("qi18_actual_mcp_bound_root", {"inherited": inherited,
        "actual": ["build_mcp_server", "HTTP/Actor authentication", "production-write wrapper", "ReceiptGateway", "Canonical pipeline"],
        "substitutions": ["OS/Task/SID/ACL boundary", "private runtime role files"],
        "root_consulted": seen, "Native_acceptance": False})


@pytest.mark.parametrize("attack", ["write-blocked", "selected-manifest", "wrong-version", "empty-root", "relative-root", "alias-root"])
def test_qi18_bound_root_never_weakens_generation_or_root_rejection(
        tmp_path, monkeypatch, attack):
    runtime = tmp_path / "runtime"
    _write_runtime_manifest(runtime, _artifact_contract())
    active = REAL_RUNTIME_CONTRACT(runtime)
    _use_runtime_root(monkeypatch, runtime)
    _install_converged_selection(monkeypatch, active)
    control = tmp_path / "control"
    control.mkdir()
    cls = installation.Installation
    original_read = cls.read
    def changed_read(self):
        value = original_read(self)
        if attack == "write-blocked": value["guard"]["mode"] = "WRITE_BLOCKED"
        elif attack == "selected-manifest": value["current"]["artifact"]["manifest_sha256"] = "0" * 64
        elif attack == "wrong-version": value["version"] = installation.VERSION
        return value
    monkeypatch.setattr(cls, "read", changed_read)
    bound = "" if attack == "empty-root" else "relative-root" if attack == "relative-root" else (
        control / ".." / "control" if attack == "alias-root" else control)
    mcp, gateway = _server(tmp_path / "world", installation_control_root=bound)
    before = _canonical_snapshot(tmp_path / "world")
    headers = generations.attestation_headers(generations.runtime_manifest_attestation(runtime))
    body = _call_tool(mcp, "emh_submit_engineering_receipt",
        {"receipt": _receipt("QI18-NEGATIVE-" + attack)}, extra_headers=headers).structuredContent
    assert body["status"] == ("CONTROL_ROOT_INVALID" if attack.endswith("root") else "PRODUCTION_GENERATION_NOT_CONVERGED")
    assert _canonical_snapshot(tmp_path / "world") == before
    assert gateway.write_loop.store.all() == []


@pytest.mark.parametrize(
    "runtime_failure",
    ["contract_absent", "corrupt_manifest", "identity_drift", "manifest_absent"],
)
def test_production_write_fails_closed_without_valid_runtime_contract(
        tmp_path, monkeypatch, runtime_failure):
    runtime_root = tmp_path / "runtime"
    contract = _artifact_contract()
    if runtime_failure == "contract_absent":
        runtime_root.mkdir()
        (runtime_root / "runtime-manifest.json").write_text(
            json.dumps({
                "source": contract["source"],
                "application_identity": _application_identity(),
            }),
            encoding="utf-8",
        )
    elif runtime_failure == "corrupt_manifest":
        runtime_root.mkdir()
        (runtime_root / "runtime-manifest.json").write_bytes(b"{not-json")
    elif runtime_failure == "identity_drift":
        _write_runtime_manifest(
            runtime_root,
            contract,
            source={**contract["source"], "commit": "d" * 40},
        )
    else:
        runtime_root.mkdir()

    assert REAL_RUNTIME_CONTRACT(runtime_root) is None
    _use_runtime_root(monkeypatch, runtime_root)
    world_root = tmp_path / "world"
    mcp, gateway = _server(world_root)
    before = _canonical_snapshot(world_root)

    call = _call_tool(
        mcp,
        "emh_submit_engineering_receipt",
        {"receipt": _receipt("DENY-" + runtime_failure.upper())},
    )
    body = call.structuredContent

    assert body["status"] == "PRODUCTION_GENERATION_NOT_CONVERGED"
    assert body["result"]["generation_status"] == "NOT_READY"
    assert body["result"]["generation_reason"] == \
        "RUNTIME_GENERATION_CONTRACT_UNAVAILABLE"
    assert _canonical_snapshot(world_root) == before
    assert gateway.write_loop.store.all() == []


@pytest.mark.parametrize(
    ("attestation", "expected_status"),
    [
        ("missing", "PRODUCTION_INGRESS_GENERATION_REJECTED"),
        ("mismatch", "PRODUCTION_INGRESS_GENERATION_REJECTED"),
        ("exact", "ACCEPTED"),
    ],
)
def test_valid_runtime_contract_enforces_exact_ingress_attestation(
        tmp_path, monkeypatch, attestation, expected_status):
    runtime_root = tmp_path / "runtime"
    _write_runtime_manifest(runtime_root, _artifact_contract())
    active = REAL_RUNTIME_CONTRACT(runtime_root)
    assert active is not None
    exact_headers = generations.attestation_headers(
        generations.runtime_manifest_attestation(runtime_root))
    _use_runtime_root(monkeypatch, runtime_root)
    _install_converged_selection(monkeypatch, active)

    world_root = tmp_path / "world"
    mcp, gateway = _server(world_root)
    before = _canonical_snapshot(world_root)
    headers = {}
    if attestation == "mismatch":
        headers = {**exact_headers, generations.HEADER_GENERATION: "f" * 64}
    elif attestation == "exact":
        headers = exact_headers

    call = _call_tool(
        mcp,
        "emh_submit_engineering_receipt",
        {"receipt": _receipt("ATTESTATION-" + attestation.upper())},
        extra_headers=headers,
    )
    body = call.structuredContent

    if expected_status == "ACCEPTED":
        assert body["ingestion_status"] == "ACCEPTED"
        assert body["canonical_effect"] == "CANONICAL_COMMITTED"
        assert _canonical_snapshot(world_root) != before
        assert len(gateway.write_loop.store.all()) == 1
    else:
        assert body["status"] == expected_status
        assert body["result"]["reason_code"] in {
            "CARRIER_ATTESTATION_MISSING", "CARRIER_GENERATION_MISMATCH"}
        assert _canonical_snapshot(world_root) == before
        assert gateway.write_loop.store.all() == []


def test_read_only_mcp_call_does_not_require_runtime_generation_contract(
        tmp_path, monkeypatch):
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    assert REAL_RUNTIME_CONTRACT(runtime_root) is None
    _use_runtime_root(monkeypatch, runtime_root)
    mcp, _gateway = _server(tmp_path / "world")

    call = _call_tool(
        mcp, "emh_health", {"project_id": PROJECT})

    assert call.structuredContent["status"] == "OK"


def test_resident_preflight_uses_controller_explicit_root(tmp_path, monkeypatch):
    mcp, gateway = _server(tmp_path / "world")
    explicit = tmp_path / "controller-root"
    explicit.mkdir()
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(explicit))
    observed = []

    class ReadOnlyRootProbe:
        def __init__(self, root=None):
            observed.append(root)
        def read(self):
            return None

    monkeypatch.setattr(installation, "Installation", ReadOnlyRootProbe)
    monkeypatch.setattr(generations, "runtime_contract", lambda: None)
    call = _call_tool(mcp, "emh_submit_engineering_receipt",
                      {"receipt": _receipt("EXPLICIT-ROOT-PROBE")})
    assert observed == [str(explicit)]
    assert call.structuredContent["status"] == "PRODUCTION_GENERATION_NOT_CONVERGED"
    assert gateway.write_loop.store.all() == []


@pytest.mark.parametrize("bad_root", ["", "relative-root", "missing-absolute"])
def test_invalid_explicit_root_cannot_fall_back(tmp_path, monkeypatch, bad_root):
    mcp, gateway = _server(tmp_path / "world")
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(tmp_path / "absent")
                       if bad_root == "missing-absolute" else bad_root)
    before = _canonical_snapshot(tmp_path / "world")
    call = _call_tool(mcp, "emh_submit_engineering_receipt",
                      {"receipt": _receipt("INVALID-ROOT-PROBE")})
    assert call.structuredContent["status"] == "CONTROL_ROOT_INVALID"
    assert gateway.write_loop.store.all() == []
    assert _canonical_snapshot(tmp_path / "world") == before


@pytest.fixture
def setup_wire(tmp_path, monkeypatch):
    """Real ASGI/MCP protocol, auth, control, locks and stores.

    Only the selected executable/module and protected OS boundary is synthetic.
    Runtime/attestation parsing and all data-plane admission remain real.
    """
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console"))
    from test_setup_first_write import new_world, _enable
    monkeypatch.setattr(installation, "Installation", REAL_INSTALLATION)
    root = tmp_path / "control" / "artifacts" / ("a" * 64)
    _write_runtime_manifest(root, _artifact_contract())
    active = REAL_RUNTIME_CONTRACT(root)
    world = new_world(tmp_path, monkeypatch,
                      selected_manifest=active["runtime_manifest_sha256"])
    _enable(world, monkeypatch)
    manager, roots, _ = world
    # Keep the true Installation reader and local authority validator. COM
    # Scheduler construction is an OS substitute, not a convergence result.
    monkeypatch.setattr(installation.windows, "Scheduler", lambda: object())
    _use_runtime_root(monkeypatch, root)
    mcp, gateway = build_mcp_server(root_routes=roots, projection_restore_enabled=True)
    gateway.actors.register("GENERATION_TEST", credential=CREDENTIAL)
    gateway.bind_actor_project("GENERATION_TEST", PROJECT)
    headers = generations.attestation_headers(generations.runtime_manifest_attestation(root))
    return mcp, gateway, manager, roots, headers


def test_setup_wire_two_distinct_receipts_full_readback(setup_wire):
    from test_setup_first_write import _full_readback
    mcp, gateway, manager, roots, headers = setup_wire
    candidates = []
    calls = _call_tool(mcp, "emh_submit_engineering_receipt",
        {"receipt": _receipt("SETUP-WIRE-0")}, extra_headers=headers,
        following=[("emh_submit_engineering_receipt", {"receipt": _receipt("SETUP-WIRE-1")})])
    for call in calls:
        candidates.append(_full_readback(roots, gateway, call.structuredContent)["candidate_id"])
    assert len(set(candidates)) == 2
    assert installation.classify_control_record(manager.read()) == "V2_SETUP_WRITABLE"


@pytest.mark.parametrize("attack", [
    "missing-attestation", "wrong-attestation", "legacy-protocol",
    "runtime-drift", "root-replaced", "disabled", "unbound", "unauthenticated",
    "candidate", "relation", "before-store-lock", "gateway-root",
])
def test_setup_wire_refuses_without_effect(setup_wire, monkeypatch, attack):
    import copy
    mcp, gateway, manager, roots, headers = setup_wire
    before = {n: (roots.canonical_root / n).read_bytes()
              for n in ("events.jsonl", "journal_head.json", "checkpoint_head.json")}
    name, args = "emh_submit_engineering_receipt", {"receipt": _receipt("SETUP-DENY-" + attack)}
    if attack == "missing-attestation":
        headers = {}
    elif attack == "wrong-attestation":
        headers = {**headers, generations.HEADER_GENERATION: "f" * 64}
    elif attack == "legacy-protocol":
        headers = {**headers, generations.HEADER_PROTOCOL: "legacy"}
    elif attack == "runtime-drift":
        root = Path(manager.read()["current"]["roots"]["install_root"])
        (root / "runtime-manifest.json").write_text("{}", encoding="utf-8")
    elif attack == "root-replaced":
        # Change actual filesystem identity, not the signed control authority.
        roots.run_root.rename(roots.run_root.with_name("old-run"))
        roots.run_root.mkdir()
    elif attack == "gateway-root":
        gateway.candidate_store_path = roots.run_root / "alternate-candidates.jsonl"
    elif attack == "disabled":
        gateway.actors.set_enabled("GENERATION_TEST", False)
    elif attack == "unbound":
        gateway.unbind_actor_project("GENERATION_TEST", PROJECT)
    elif attack == "unauthenticated":
        headers = {**headers, "Authorization": "Bearer invalid-synthetic"}
    elif attack == "candidate":
        name, args = "emh_memory_work", {"action":"create", "request":{"project_id":PROJECT}}
    elif attack == "relation":
        name, args = "emh_relation_work", {"action":"prepare", "request":{"project_id":PROJECT}}
    elif attack == "before-store-lock":
        from console_runtime import candidate_store
        original = candidate_store.CandidateStore._acquire_process_lock
        def drift(store):
            lock = original(store)
            record = manager.read()
            # Adversarial external replacement, never used in positive proof.
            record["guard"]["revision"] += 1
            (manager.root / installation.RECORD).write_text(json.dumps(record))
            return lock
        monkeypatch.setattr(candidate_store.CandidateStore, "_acquire_process_lock", drift)
    result = _call_tool(mcp, name, args, extra_headers=headers).structuredContent
    expected = {
        "missing-attestation": "PRODUCTION_INGRESS_GENERATION_REJECTED",
        "wrong-attestation": "PRODUCTION_INGRESS_GENERATION_REJECTED",
        "legacy-protocol": "PRODUCTION_INGRESS_GENERATION_REJECTED",
        "runtime-drift": "PRODUCTION_GENERATION_NOT_CONVERGED",
        "root-replaced": "SETUP_WRITE_ROOT_IDENTITY_CHANGED",
        "gateway-root": "SETUP_WRITE_GATEWAY_ROOT_MISMATCH",
        "disabled": "ACTOR_DISABLED", "unauthenticated": "ACTOR_CREDENTIAL_INVALID",
        "candidate": "PRODUCTION_GENERATION_NOT_CONVERGED",
        "relation": "PRODUCTION_GENERATION_NOT_CONVERGED",
    }
    if attack in expected:
        assert result.get("status") == expected[attack], result
    assert result.get("ingestion_status") != "ACCEPTED", result
    assert result.get("canonical_effect") != "CANONICAL_COMMITTED", result
    assert {n: (roots.canonical_root / n).read_bytes() for n in before} == before
    assert not roots.candidate_store_path.exists()
