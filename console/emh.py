"""EMH CLI（GOAL-EMH-9 §24）：read, Receipt, Candidate and Relation commands.

- 薄 CLI：直接调用 console_runtime（与 API 同层，同一数据事实源）；
- candidate approve 必须显式确认 candidate_digest + review_packet_digest
  （交互式；禁止 auto-approve）；
- routine Receipt machine promotion 由共享 Gateway/Policy 决定；
- relation confirm-local 是 high-impact Relation 的本地信任边界；
- 读命令（status/projects/rooms/search/context/candidate show）零副作用。
"""
import argparse
import os
import getpass
import json
import re
import sys
from contextvars import ContextVar
from pathlib import Path

# 引导：将包含 runtime/ingestion 包的工作区根加入 sys.path
_WORKSPACE = str(Path(__file__).resolve().parents[1])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from console_runtime.candidate_store import CandidateStore
from console_runtime.bootstrap import (ENGINEERING_CONTEXT_READY,
                                       excluded_bucket_count,
                                       restore_engineering_context)
from console_runtime.canonical import CanonicalSession
from console_runtime.contracts import DEFAULT_RECALL_BUDGET
from console_runtime.health import build_health
from console_runtime.intake_authorization import (
    INTAKE_NOT_AUTHORIZED, check_manifest_intake_authorization,
)
from console_runtime.material_mainline import MaterialMainline
from console_runtime.paths import ResolvedEmhRoots, canonical_root, run_dir
from console_runtime.setup import (
    SetupProductError, StateGenesisError, classify_setup_state,
    initialize_setup_state, orchestrate_setup_product, require_private_posix_workspace,
)
from console_runtime.distribution import (
    DistributionMode, DistributionRoots, resolve_carrier,
)
from console_runtime.preflight import evaluate_preflight
from console_runtime.projects import (ProjectResolutionError, known_projects,
                                      resolve_project,
                                      SUBMISSION_SCOPE_GLOBAL_GOVERNANCE,
                                      SUBMISSION_SCOPE_PROJECT)
from console_runtime.recall import RecallEngine
from console_runtime.relation_work import RelationWork, RelationWorkError
from console_runtime.receipt_producer import (ReceiptProducer,
                                              ReceiptProducerError,
                                              write_receipt)
from console_runtime.receipt_schema import (ReceiptValidationError,
                                            normalize_receipt)
from console_runtime.write_loop import WriteLoop, WriteLoopError
from ingestion.batch import (MaterialBatchError, bounded_directory,
                             load_manifest)
from ingestion.sensitivity import (SECRET_BLOCKED, SEMANTIC_INVALID_INPUT,
                                   classify_structured_source)


_SELECTED_ROOT_ROUTES = None
_CLI_BUSINESS_GATEWAY = ContextVar("emh_cli_business_gateway", default=None)
_CLI_CONTROL_STORES = ContextVar("emh_cli_control_stores", default=None)


def _loop():
    return _gateway().write_loop


def _store():
    bound = _CLI_BUSINESS_GATEWAY.get()
    if bound is not None:
        return CandidateStore(bound.candidate_store_path, lock_root=bound.candidate_lock_root)
    if _SELECTED_ROOT_ROUTES is not None:
        return CandidateStore(_SELECTED_ROOT_ROUTES.candidate_store_path,
                              lock_root=_SELECTED_ROOT_ROUTES.lock_path("candidates"))
    return CandidateStore(run_dir() / "candidates.jsonl")


def _relations():
    return _gateway().relations


def _gateway(**kwargs):
    bound = _CLI_BUSINESS_GATEWAY.get()
    if bound is not None and not kwargs:
        return bound
    from console_runtime.orchestrator import OrchestratorGateway
    if _SELECTED_ROOT_ROUTES is not None:
        kwargs.setdefault("root_routes", _SELECTED_ROOT_ROUTES)
    return OrchestratorGateway(**kwargs)


def _cli_business_targets(args):
    if args.command == "produce-receipt" and not args.submit:
        # Receipt generation reads engineering context but writes only this file.
        return ()
    stores = _CLI_CONTROL_STORES.get() or {}
    if args.command == "local-connector":
        return (stores[args.command].directory,)
    if args.command == "transport-principal":
        store = stores[args.command]
        return (store.path, store.actors.path, Path(store._lock.path))
    gateway = _gateway()
    if args.command == "actor":
        return (gateway.actors.path,)
    if args.command == "project":
        return (gateway.actor_project_bindings.path,)
    if args.command in ("produce-receipt", "submit-receipt"):
        return (gateway.candidate_store_path, gateway.audit.path, gateway.goal_ledger.path,
                Path(gateway.data_dir), Path(gateway.readmodel_dir))
    # Other write commands can involve both durable data and runtime/config.
    # Include each actual route, including legacy routes with no route object.
    return (gateway.candidate_store_path, gateway.run_dir, gateway.config_root,
            Path(gateway.data_dir), Path(gateway.readmodel_dir))


def _requires_cli_generation_admission(args):
    if args.command in ("remember", "material-batch"):
        return True
    if args.command == "candidate":
        return args.candidate_action in ("prepare", "approve", "reject")
    if args.command == "relation":
        return args.relation_action == "confirm-local"
    return False


def _migration_read_only_cli(args):
    """Closed installed-CLI read surface while a V3 migration intent is active."""
    if args.command in ("status", "doctor", "epistemic", "protocol-conformance", "projects", "rooms", "bootstrap",
                        "search", "context", "validate-receipt"):
        return True
    if args.command == "candidate":
        return args.candidate_action in ("list", "show")
    if args.command == "actor":
        return args.actor_action in ("list", "show")
    if args.command == "project":
        return args.project_action == "list-actors"
    if args.command == "transport-principal":
        return args.transport_principal_action in ("list", "inspect")
    if args.command == "local-connector":
        return (args.local_connector_action == "status"
                or args.local_connector_area == "client-config")
    return False


def _require_cli_generation_admission():
    from console_runtime import generation_convergence as generations
    from console_runtime import installation
    from console_runtime import orchestrator
    from console_runtime import receipt_gateway
    from console_runtime import receipt_producer
    gateway = _gateway()
    return installation.require_local_cli_write_generation(
        gateway.candidate_store_path,
        carrier_root=Path(__file__).resolve().parents[1],
        executable=sys.executable,
        launcher=sys.argv[0],
        module_origins={
            "console/console_runtime/generation_convergence.py":
                generations.__file__,
            "console/console_runtime/installation.py": installation.__file__,
            "console/console_runtime/orchestrator.py": orchestrator.__file__,
            "console/console_runtime/receipt_gateway.py": receipt_gateway.__file__,
            "console/console_runtime/receipt_producer.py": receipt_producer.__file__,
        }, request_preflight=True)


def _transport_bindings():
    from console_runtime.transport_principal_bindings import \
        TransportPrincipalBindings
    stores = _CLI_CONTROL_STORES.get() or {}
    if "transport-principal" in stores:
        return stores["transport-principal"]
    bound = _CLI_BUSINESS_GATEWAY.get()
    if bound is not None:
        return TransportPrincipalBindings(bound.run_dir, config_root=bound.config_root,
            actor_registry=bound.actors, lock_root=(None if bound.root_routes is None else
                bound.root_routes.lock_path("transport-principal-bindings")))
    if _SELECTED_ROOT_ROUTES is not None:
        return TransportPrincipalBindings(
            _SELECTED_ROOT_ROUTES.run_root, config_root=_SELECTED_ROOT_ROUTES.config_root,
            actor_registry=_gateway().actors,
            lock_root=_SELECTED_ROOT_ROUTES.lock_path("transport-principal-bindings"))
    return TransportPrincipalBindings()


def cmd_setup_status(args):
    """Classify one explicit future-Setup layout without mutating it."""
    try:
        roots = ResolvedEmhRoots.resolve(
            state_root=args.state_root,
            install_root=args.install_root,
            resource_root=args.resource_root,
            data_root=args.data_root,
            config_root=args.config_root,
            run_root=args.run_root,
        )
        result = classify_setup_state(roots)
    except (OSError, TypeError, ValueError) as exc:
        result = {
            "schema_version": "EMH_SETUP_STATE_CLASSIFICATION_V1",
            "status": "BLOCKED",
            "state_class": "MIXED_RUNTIME_AND_STATE",
            "setup_allowed": False,
            "resume_allowed": False,
            "reason_codes": ["ROOT_ARGUMENT_INVALID"],
            "evidence": [{"error_type": type(exc).__name__}],
        }
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("status") == "OK" else 2


def _setup_credential(args):
    if args.credential_stdin:
        value = sys.stdin.readline()
        if value == "":
            raise StateGenesisError(
                "CREDENTIAL_STDIN_EMPTY",
                "explicit credential stdin did not contain a value")
        return value.rstrip("\r\n")
    if not sys.stdin.isatty():
        raise StateGenesisError(
            "INTERACTIVE_TTY_REQUIRED",
            "hidden interactive credential input requires a TTY")
    return getpass.getpass("Credential: ")


def cmd_setup_init(args):
    """Owner-supplied-secret State Genesis; stdout is always redacted JSON."""
    credential = None
    try:
        roots = ResolvedEmhRoots.resolve(
            state_root=args.state_root,
            install_root=args.install_root,
            resource_root=args.resource_root,
            data_root=args.data_root,
            config_root=args.config_root,
            run_root=args.run_root,
        )
        credential = _setup_credential(args)
        result = initialize_setup_state(
            roots, project_id=args.project_id,
            actor_id=args.actor_id, actor_role=args.actor_role,
            credential=credential,
            enable_standalone_local_writes=bool(
                getattr(args, "enable_standalone_local_writes", False)))
    except StateGenesisError as exc:
        result = {
            "schema_version": "EMH_STATE_GENESIS_V1",
            "status": "BLOCKED",
            "operation": "STATE_GENESIS",
            "reason_code": exc.code,
            "credential_delivery": "NOT_COMPLETED_REDACTED",
            "evidence": exc.evidence,
        }
    except (OSError, TypeError, ValueError) as exc:
        result = {
            "schema_version": "EMH_STATE_GENESIS_V1",
            "status": "BLOCKED",
            "operation": "STATE_GENESIS",
            "reason_code": getattr(exc, "code", "STATE_GENESIS_FAILED"),
            "credential_delivery": "NOT_COMPLETED_REDACTED",
            "error_type": type(exc).__name__,
        }
    finally:
        credential = None
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("status") == "OK" else 2


def cmd_setup_run(args):
    """Single product path from explicit user inputs to verified EMH Ready."""
    credential = None
    exit_code = 2
    try:
        carrier_root = Path(__file__).resolve().parents[1]
        install_root = args.install_root or carrier_root
        resource_root = args.resource_root or install_root
        roots = ResolvedEmhRoots.resolve(
            state_root=args.state_root,
            install_root=install_root,
            resource_root=resource_root,
            data_root=args.data_root,
            config_root=args.config_root,
            run_root=args.run_root,
        )
        credential = _setup_credential(args)
        result = orchestrate_setup_product(
            roots, project_id=args.project_id, working_dir=args.working_dir,
            actor_id=args.actor_id, actor_role=args.actor_role,
            credential=credential,
            installation_control_root=args.installation_control_root,
            write_admission=({"operation_id": args.write_operation_id,
                              "expected_control_sha256": args.expected_control_sha256}
                             if args.write_operation_id or args.expected_control_sha256 else None))
        exit_code = 0
    except SetupProductError as exc:
        exit_code = exc.exit_code
        result = {
            "schema_version": "EMH_SETUP_PRODUCT_RESULT_V1",
            "setup_status": "BLOCKED",
            "result": "EMH_NOT_READY",
            "failure_class": exc.failure_class,
            "reason_code": exc.code,
            "credential_delivery": "NOT_COMPLETED_REDACTED",
            "evidence": exc.evidence,
        }
    except StateGenesisError as exc:
        result = {
            "schema_version": "EMH_SETUP_PRODUCT_RESULT_V1",
            "setup_status": "BLOCKED",
            "result": "EMH_NOT_READY",
            "failure_class": "CREDENTIAL_SETUP_FAILED",
            "reason_code": exc.code,
            "credential_delivery": "NOT_COMPLETED_REDACTED",
            "evidence": exc.evidence,
        }
    except (OSError, TypeError, ValueError) as exc:
        result = {
            "schema_version": "EMH_SETUP_PRODUCT_RESULT_V1",
            "setup_status": "BLOCKED",
            "result": "EMH_NOT_READY",
            "failure_class": "INVALID_INPUT",
            "reason_code": "SETUP_PRODUCT_INPUT_INVALID",
            "credential_delivery": "NOT_COMPLETED_REDACTED",
            "evidence": {"error_type": type(exc).__name__},
        }
    finally:
        credential = None
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


def cmd_preflight(args):
    """Evaluate the explicit Zero-to-Ready target without mutating any root."""
    roots = DistributionRoots.resolve(
        install_root=args.install_root,
        resource_root=args.resource_root,
        data_root=args.data_root,
        runtime_root=args.runtime_root,
        config_root=args.config_root)
    try:
        result = evaluate_preflight(
            roots=roots, mode=args.mode,
            deployment_profile=args.deployment_profile,
            requested_integrations=args.integration,
            interpreter=args.interpreter,
            emh_version=args.emh_version)
    except ValueError as exc:
        print(json.dumps({"status": "ERROR", "message": str(exc)},
                         ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["preflight"]["status"] != "ERROR" else 2


# ---------------------------------------------------------------------------
# 读命令
# ---------------------------------------------------------------------------
def cmd_actor(args):
    gateway = _gateway()
    try:
        if args.actor_action == "register":
            result = gateway.actors.register(args.actor_id)
        elif args.actor_action == "rotate-credential":
            result = gateway.actors.rotate_credential(args.actor_id)
        elif args.actor_action == "list":
            result = {"actors": gateway.actors.list()}
        elif args.actor_action == "show":
            result = gateway.actors.show(args.actor_id)
        elif args.actor_action == "enable":
            result = gateway.actors.set_enabled(args.actor_id, True)
        elif args.actor_action == "disable":
            result = gateway.actors.set_enabled(args.actor_id, False)
        else:  # pragma: no cover - argparse enforces the closed set
            raise ValueError("unknown actor action")
    except ValueError as exc:
        print(json.dumps({"status": getattr(exc, "code", "INVALID_REQUEST"),
                          "message": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_project_create(args):
    """Owner-only CLI. Never forward a request or a credential to MCP."""
    from console_runtime import project_creation
    from console_runtime.setup import project_creation_scope
    try:
        scope = project_creation_scope(
            args.state_root, actor_id=args.actor_id, apply=args.apply,
            install_root=args.install_root, resource_root=args.resource_root)
        with scope as roots:
            result = project_creation.create_project(
                roots, project_id=args.project_id, title=args.title,
                directory=args.directory, actor_id=args.actor_id, apply=args.apply)
    except Exception as exc:
        # Preserve only machine codes. Never echo path, input or traceback.
        code = getattr(exc, "code", None)
        if type(exc) is ValueError and len(exc.args) == 1:
            code = exc.args[0]
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,95}", code):
            code = ("PROJECT_CREATION_RECONCILE_REQUIRED" if args.apply
                    else "PROJECT_CREATION_PREFLIGHT_FAILED")
        result = {"status": "BLOCKED", "reason_code": code}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result.get("status") in (
        "READY", "RESUME_REGISTRATION", "EXISTS", "CREATED") else 2


def cmd_project_actor(args):
    gateway = _gateway()
    try:
        if args.project_action == "bind-actor":
            result = gateway.bind_actor_project(args.actor_id, args.project_id)
        elif args.project_action == "unbind-actor":
            result = gateway.unbind_actor_project(args.actor_id, args.project_id)
        elif args.project_action == "list-actors":
            result = {"project_id": args.project_id,
                      "bindings": gateway.list_project_actors(args.project_id)}
        else:  # pragma: no cover - argparse enforces the closed set
            raise ValueError("unknown project actor action")
    except ValueError as exc:
        print(json.dumps({"status": getattr(exc, "code", "INVALID_REQUEST"),
                          "message": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_transport_principal(args):
    """Owner-only local transport-principal binding control surface."""
    from console_runtime.transport_principal_bindings import \
        TransportPrincipalBindingError
    store = _transport_bindings()
    try:
        if args.transport_principal_action == "list":
            result = {"bindings": store.list()}
        elif args.transport_principal_action == "inspect":
            result = {"binding": store.inspect(args.binding_id)}
        elif args.transport_principal_action == "bind":
            result = store.bind(
                transport_profile_id=args.profile_id,
                issuer=args.issuer,
                subject=args.subject,
                client_id_or_azp=args.client_id,
                actor_id=args.actor_id)
        elif args.transport_principal_action == "disable":
            result = {"binding": store.set_enabled(args.binding_id, False)}
        elif args.transport_principal_action == "enable":
            result = {"binding": store.set_enabled(args.binding_id, True)}
        elif args.transport_principal_action == "unbind":
            result = store.unbind(args.binding_id)
        else:  # pragma: no cover - argparse enforces the closed set
            raise ValueError("unknown transport-principal action")
    except (TransportPrincipalBindingError, ValueError) as exc:
        print(json.dumps({"status": getattr(exc, "code", "INVALID_REQUEST"),
                          "message": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_mcp_serve(args):
    """Run the loopback MCP Gateway directly against an explicit local workspace."""
    from console_runtime import mcp_server

    if getattr(args, "workspace", None) is not None:
        if any((args.install_root, args.resource_root, args.data_root, args.config_root,
                args.run_root, args.locator_path, args.stop_file)):
            print(json.dumps({"status": "BLOCKED", "reason_code": "WORKSPACE_ROOT_CONFLICT"}))
            return 2
        workspace = Path(args.workspace).absolute()
        if (not all((workspace / name).is_dir() for name in
                    ("install", "resource", "state/config", "state/data/canonical-main"))
                or not (workspace / "state/config/project-registry.json").is_file()):
            print(json.dumps({"status": "BLOCKED", "reason_code": "WORKSPACE_NOT_INITIALIZED",
                              "next_step": "Check the workspace path and run emh setup status."}))
            return 2
        args.state_root = workspace / "state"
        args.install_root = workspace / "install"
        args.resource_root = workspace / "resource"
    state_root = Path(args.state_root).resolve(strict=False)
    install_root = Path(args.install_root).resolve(strict=False) if args.install_root else (state_root / "install")
    resource_root = Path(args.resource_root).resolve(strict=False) if args.resource_root else (state_root / "resource")
    routes = ResolvedEmhRoots.resolve(
        state_root=state_root,
        install_root=install_root,
        resource_root=resource_root,
        data_root=args.data_root,
        config_root=args.config_root,
        run_root=args.run_root,
    )
    if os.name == "posix" and args.standalone_local_writes:
        try:
            require_private_posix_workspace(routes)
        except StateGenesisError as exc:
            print(json.dumps({"status": "BLOCKED", "reason_code": exc.code,
                              "evidence": exc.evidence}))
            return 2
    routes.run_root.mkdir(parents=True, exist_ok=True)
    stop_file = (Path(args.stop_file).resolve(strict=False)
                 if args.stop_file else (routes.run_root / "gateway-stop.request"))
    locator_path = (Path(args.locator_path).resolve(strict=False)
                    if args.locator_path else (routes.run_root / "discovery.json"))
    argv = [
        "--host", args.host,
        "--port", str(args.port),
        "--delegation-mode", args.delegation_mode,
        "--stop-file", str(stop_file),
    ]
    if args.standalone_local_writes:
        argv.append("--standalone-local-writes")
    if getattr(args, "projection_restore", False):
        argv.append("--projection-restore")
    mcp_server.main(
        argv,
        root_routes=routes,
        locator_path=str(locator_path),
        cli_entry=Path(__file__).resolve(),
        standalone_local_writes=bool(args.standalone_local_writes),
        check_updates=not args.no_update_check,
    )
    return 0


def cmd_status(_args):
    health = build_health()
    print("EMH Console V1 — System Health")
    print("  canonical_root : %s" % health["canonical_root"])
    print("  revision       : %s" % health["canonical"]["revision"])
    print("  sequence       : %d" % health["canonical"]["sequence"])
    print("  state_digest   : %s" % health["canonical"]["state_digest"])
    print("  sqlite         : %s" % health["sqlite"].get("health")
          if isinstance(health["sqlite"], dict) else health["sqlite"])
    print("  fts            : %s" % health["fts"].get("health")
          if isinstance(health["fts"], dict) else health["fts"])
    print("  read_model     : %s" % health["read_model"].get("status"))
    print("  candidates     : total=%d needs_review=%d pending=%d"
          % (health["candidates"]["total"], health["candidates"]["needs_review"],
             health["candidates"]["pending"]))
    candidate_health = health["candidate_health"]
    print("  candidate_health: total_pending=%d stale_candidates=%d"
          % (candidate_health["total_pending"],
             candidate_health["stale_candidates"]))
    print("  oldest_pending : %s age_seconds=%s"
          % (candidate_health["oldest_pending"] or "none",
             candidate_health["oldest_pending_age"]
             if candidate_health["oldest_pending_age"] is not None else "none"))
    print("  rejected_attempts: %s" % (health["rejected_attempts"] or "{}"))
    if health.get("latest_failure"):
        lf = health["latest_failure"]
        print("  latest_failure : %s [%s] %s" % (lf["ingestion_id"], lf["status"],
                                                 lf.get("error") or ""))
    return 0


def cmd_projects(_args):
    with CanonicalSession(canonical_root()) as canon:
        for p in known_projects(canonical=canon, run_dir_path=(
                None if _SELECTED_ROOT_ROUTES is None else _SELECTED_ROOT_ROUTES.config_root)):
            print("%-40s %s" % (p["project_id"], p.get("title", "")))
            for d in p.get("directories", []):
                print("    dir: %s" % d)
    return 0


def cmd_rooms(_args):
    with CanonicalSession(canonical_root()) as canon:
        for room in canon.rooms():
            print("%-40s %-8s %-8s %s" % (room["room_id"], room["room_type"],
                                          room.get("status"),
                                          room.get("title", "")))
    return 0


def cmd_search(args):
    from ingestion.projection_restore import restore_enabled, restore_mode
    with restore_mode(getattr(args, "projection_restore", False) or restore_enabled()), \
            CanonicalSession(canonical_root()) as canon:
        result = canon.fts.search(args.query, limit=args.limit)
        for c in result.get("candidates", []):
            print("%s %s  %s" % (c["entity_type"], c["entity_id"],
                                 c.get("excerpt", "").replace("\n", " ")[:100]))
        print("-- %d candidates (scope=%s)" % (
            len(result.get("candidates", [])), result.get("scope_applied")))
    return 0


def cmd_context(args):
    from ingestion.projection_restore import restore_enabled, restore_mode
    req = {"query": args.query, "intent": args.intent, "budget": args.budget,
           "include_history": args.history, "include_provenance": args.provenance}
    if args.project:
        req["project_id"] = args.project
    with restore_mode(getattr(args, "projection_restore", False) or restore_enabled()):
        pack = RecallEngine(canonical_root()).recall(req)
    print("EMH_CONTEXT_PACK_V1")
    print("  project      : %s (%s)" % (pack["project"]["project_id"],
                                        pack["project"]["method"]))
    print("  intent       : %s" % pack["intent"])
    print("  revision     : %s" % pack["canonical_revision"])
    print("  context_chars: %d" % pack["context_chars"])
    print("  scope rooms  : %s" % ", ".join(
        r["room_id"] for r in pack["scope"]["rooms"]))
    for bucket in ("memories", "decisions", "incidents", "constraints"):
        items = pack["included"][bucket]
        print("  included.%s : %d" % (bucket, len(items)))
        for item in items[:args.detail]:
            claim = item.get("claim") or item.get("title") or item.get("decision")
            print("      %s  %s" % (item["entity_id"], (claim or "")[:110]))
    for bucket in ("stale", "superseded", "closed_room", "wrong_project", "budget"):
        items = pack["excluded"][bucket]
        count = excluded_bucket_count(items)
        if count:
            print("  excluded.%s: %d" % (bucket, count))
    return 0


def cmd_discover(args):
    """Read the selected locator without contacting or starting the gateway."""
    if args.format == "vscode":
        from console_runtime.standalone_connection import vscode_config
        result = vscode_config(args.state_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if "servers" in result else 2
    from console_runtime.mcp_server import read_discovery_locator
    locator = args.locator_path
    if args.state_root is not None:
        locator = args.state_root / "run" / "discovery.json"
    result = read_discovery_locator(locator_path=locator)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("installed") is True else 2


def cmd_gateway_lifecycle(args):
    """Operate the artifact-shipped current-user Gateway lifecycle."""
    from console_runtime.gateway_lifecycle import (
        GatewayLifecycleError, execute,
    )
    try:
        carrier_root = Path(__file__).resolve().parents[1]
        result = execute(
            args.gateway_lifecycle_action,
            state_root=args.state_root,
            install_root=args.install_root or carrier_root,
            resource_root=args.resource_root,
            data_root=args.data_root,
            config_root=args.config_root,
            run_root=args.run_root,
            interpreter=args.interpreter,
            port=args.port,
            delegation_mode=args.delegation_mode,
            wait_seconds=args.wait_seconds,
        )
        exit_code = (0 if args.gateway_lifecycle_action == "uninstall"
                     or result.get("status") in ("RUNNING", "INSTALLED_STOPPED")
                     else 2)
    except GatewayLifecycleError as exc:
        result = {
            "schema_version": "EMH_GATEWAY_LIFECYCLE_V1",
            "status": "BLOCKED",
            "reason_code": exc.code,
            "message": str(exc),
            "forced_termination_attempted": False,
        }
        exit_code = 2
    except (OSError, TypeError, ValueError) as exc:
        result = {
            "schema_version": "EMH_GATEWAY_LIFECYCLE_V1",
            "status": "BLOCKED",
            "reason_code": "LIFECYCLE_INPUT_INVALID",
            "error_type": type(exc).__name__,
            "forced_termination_attempted": False,
        }
        exit_code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


def _connector_credential_stdin(args):
    if not args.credential_stdin:
        raise ValueError("CREDENTIAL_STDIN_REQUIRED")
    value = sys.stdin.readline()
    if value == "":
        raise ValueError("CREDENTIAL_STDIN_EMPTY")
    return value.rstrip("\r\n")


def _local_connector_store():
    from console_runtime.local_connector_profiles import \
        LocalConnectorProfileStore
    stores = _CLI_CONTROL_STORES.get() or {}
    return stores.get("local-connector") or LocalConnectorProfileStore()


def _connector_client_config(profile_id, interpreter):
    store = _local_connector_store()
    store.load(profile_id)
    roots = DistributionRoots.resolve()
    spec = resolve_carrier(
        "STDIO_CONNECTOR", roots=roots, interpreter=interpreter,
        mode=DistributionMode.RELEASE)
    return {
        "mcpServers": {
            "engineering-memory": {
                "type": "stdio",
                "command": str(spec.executable),
                "args": [*spec.argv, "--profile-id", profile_id],
            }
        }
    }


def cmd_local_connector(args):
    """Owner-only profile/credential setup; never returns secret material."""
    import anyio
    from functools import partial
    from console_runtime.local_connector_profiles import (
        LocalConnectorProfileError, LocalConnectorProfileStore,
        credential_target,
    )
    from console_runtime.stdio_connector import (
        LocalConnectorError, validate_and_store_credential,
    )
    from console_runtime.windows_credentials import (
        WindowsCredentialError, WindowsCredentialManager,
    )

    credential = None
    try:
        store = _local_connector_store()
        if args.local_connector_area == "profile":
            if args.local_connector_action == "provision":
                result = store.provision(
                    profile_id=args.profile_id,
                    expected_instance_id=args.expected_instance_id,
                    expected_actor_id=args.expected_actor_id,
                    expected_project_id=args.expected_project_id)
                body = {"status": "OK", **result}
            else:
                profile = store.load(args.profile_id)
                manager = WindowsCredentialManager()
                present = manager.exists(credential_target(profile))
                body = {
                    "status": "OK",
                    "profile": profile.as_dict(),
                    "connector_status": (
                        "READY" if present else "INCOMPLETE_NOT_READY"),
                    "credential_present": present,
                }
        elif args.local_connector_area == "credential":
            profile = store.load(args.profile_id)
            manager = WindowsCredentialManager()
            if args.local_connector_action in ("set", "replace"):
                credential = _connector_credential_stdin(args)
                operation = partial(
                    validate_and_store_credential,
                    args.profile_id, credential,
                    replace=args.local_connector_action == "replace",
                    profile_store=store, credential_manager=manager)
                result = anyio.run(operation)
                body = {"status": "OK", **result}
            else:
                result = manager.delete(credential_target(profile))
                body = {"status": "OK", **result}
        else:
            body = {"status": "OK", "config": _connector_client_config(
                args.profile_id, args.interpreter)}
    except (LocalConnectorProfileError, LocalConnectorError,
            WindowsCredentialError, OSError, ValueError) as exc:
        body = {
            "status": "BLOCKED",
            "reason_code": getattr(exc, "code", str(exc)),
        }
    finally:
        credential = None
    print(json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if body["status"] == "OK" else 2


def cmd_bootstrap(args):
    """Shared operational Bootstrap entry; always read-only."""
    from ingestion.projection_restore import restore_mode, measure_restore
    from console_runtime.bootstrap import measure_request, stage, timing_summary
    # Only this entry opts in; other CLI/Canonical consumers retain their policy.
    with measure_request() as timing, measure_restore() as restores:
        with stage("request_total_ms"):
            with restore_mode(True), stage("service_ms"):
                result = restore_engineering_context(
                    _gateway(read_only=True), args.project)
            with stage("serialization_ms"):
                output = json.dumps(result, ensure_ascii=False, indent=2)
            print(output)
    if getattr(args, "diagnostics", False):
        print(json.dumps({"bootstrap_timing": timing_summary(timing),
                          "canonical_opens": restores}), file=sys.stderr)
    return 0 if result.get("status") == ENGINEERING_CONTEXT_READY else 2


def cmd_produce_receipt(args):
    """Generate a schema-valid Receipt and optionally submit to the Gateway."""
    producer = ReceiptProducer(args.repo_root, gateway=_gateway())
    try:
        raw_result = producer.load_task_result(args.task_result)
        receipt, digest = producer.generate_receipt_payload(raw_result)
        output = write_receipt(args.output, receipt, force=args.force)
        submission = None
        if args.submit:
            submission = producer.submit_gateway(receipt, transport="CLI")
    except (ReceiptProducerError, ReceiptValidationError) as exc:
        print(json.dumps({
            "status": "RECEIPT_PRODUCTION_FAILED",
            "reason_code": getattr(exc, "code", type(exc).__name__),
            "message": str(exc),
        }, ensure_ascii=False))
        return 2
    result = {
        "status": "RECEIPT_GENERATED",
        "path": str(output),
        "receipt_id": receipt["receipt_id"],
        "receipt_digest": digest,
        "submitted": submission is not None,
    }
    if submission is not None:
        result["gateway"] = submission
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if submission is None:
        return 0
    if submission.get("transport_status") != "OK":
        return 3
    return 0 if submission.get("ingestion_status") in (
        "ACCEPTED", "REVIEW_REQUIRED") else 2


def cmd_validate_receipt(args):
    """Validate schema, identity and semantic secret safety without writes."""
    try:
        with open(args.file, "r", encoding="utf-8") as handle:
            receipt = json.load(handle)
    except OSError as exc:
        print(json.dumps({
            "status": "FAIL",
            "reason_code": "RECEIPT_FILE_ERROR",
            "message": type(exc).__name__,
        }, ensure_ascii=False))
        return 2
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "status": "FAIL",
            "reason_code": "RECEIPT_JSON_INVALID",
            "message": type(exc).__name__,
        }, ensure_ascii=False))
        return 2
    try:
        normalized, digest = normalize_receipt(receipt)
    except ReceiptValidationError as exc:
        print(json.dumps({
            "status": "FAIL",
            "reason_code": exc.code,
            "message": str(exc),
        }, ensure_ascii=False))
        return 2
    project_roots = set(WriteLoop._known_project_roots())
    project_roots.add(_WORKSPACE)
    preflight = classify_structured_source(
        normalized, project_roots=sorted(project_roots))
    if (preflight["classification"] == SECRET_BLOCKED
            or preflight["decision"] == SEMANTIC_INVALID_INPUT):
        diagnostic = preflight.get("diagnostic") or {
            "field_path": "$",
            "rule_id": preflight["reason_code"],
            "value_type": "structured",
            "value_length": 0,
            "redacted_shape": "STRUCTURED_REDACTED",
        }
        print(json.dumps({
            "status": "BLOCK",
            "classification": ("INVALID_INPUT"
                               if preflight["decision"] == SEMANTIC_INVALID_INPUT
                               else SECRET_BLOCKED),
            "field_path": diagnostic["field_path"],
            "rule_id": diagnostic["rule_id"],
            "value_type": diagnostic["value_type"],
            "value_length": diagnostic["value_length"],
            "redacted_shape": diagnostic["redacted_shape"],
        }, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({
        "status": "PASS",
        "receipt_id": normalized["receipt_id"],
        "digest": digest,
        "secret_preflight": "PASS",
        "classification": preflight["classification"],
    }, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# candidate 子命令
# ---------------------------------------------------------------------------
def cmd_candidate(args):
    return CANDIDATE_SUBCOMMANDS[args.candidate_action](args)


def _candidate_list(args):
    store = _store()
    candidates = store.all(status=args.status, candidate_type=args.candidate_type)
    if not candidates:
        print("（无 candidate%s）" % (" status=" + args.status if args.status else ""))
        return 0
    for c in candidates:
        print("%-26s %-20s %-17s %-16s %s" % (
            c["candidate_id"], c["candidate_type"], c["status"],
            c["project_id"], c["claim"][:60]))
    return 0


def _candidate_show(args):
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    print(json.dumps(c, ensure_ascii=False, indent=2))
    return 0


def _candidate_prepare(args):
    result = _loop().prepare(args.candidate_id)
    print("status=%s" % result["status"])
    if result.get("prepare_report"):
        report = result["prepare_report"]
        print("  sensitivity : %s" % report.get("sensitivity", {}).get("class"))
        print("  admission   : %s" % report.get("admission", {}).get("decision"))
        print("  review_packet_digest: %s" % report.get("review_packet_digest"))
        for cand in report.get("candidates", []):
            print("  candidate   : %s %s" % (cand["entity_type"], cand["entity_id"]))
    for err in result.get("errors", []):
        print("  error: %s" % err, file=sys.stderr)
    return 0


def _candidate_approve(args):
    """显式确认 digest 后才批准（禁止 auto-approve）。"""
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    if c["status"] != "READY_FOR_REVIEW":
        print("candidate 状态 %s，必须先 prepare（READY_FOR_REVIEW 才可批准）"
              % c["status"], file=sys.stderr)
        return 1
    print("候选内容: %s" % c["claim"])
    print("candidate_digest      : %s" % c["candidate_digest"])
    print("review_packet_digest  : %s" % c["review_packet_digest"])
    print("批准将触发 canonical commit（journal + checkpoint + SQLite + FTS + "
          "Read Model）")
    print("输入两个 digest 确认（每行一个；Ctrl-C 取消）：")
    try:
        d1 = input("candidate_digest> ").strip()
        d2 = input("review_packet_digest> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if not d1 or not d2:
        print("digest 不得为空；已取消", file=sys.stderr)
        return 1
    result = _loop().approve(
        args.candidate_id, candidate_digest_confirm=d1,
        review_packet_digest_confirm=d2, approved_by=args.approved_by)
    print("status=%s" % result["status"])
    if result.get("canonical_refs"):
        refs = result["canonical_refs"]
        print("  canonical_revision: %s" % refs.get("canonical_revision"))
        print("  checkpoint_id     : %s" % refs.get("checkpoint_id"))
        print("  memory_id         : %s" % refs.get("memory_id"))
        print("  provenance_id     : %s" % refs.get("provenance_id"))
    return 0


def _candidate_reject(args):
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    print("拒绝: %s" % c["claim"][:120])
    print("输入原因（Enter 直接取消）：")
    try:
        reason = input("reason> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if not reason:
        print("原因为空；已取消", file=sys.stderr)
        return 1
    updated = _loop().reject(args.candidate_id, reason)
    print("status=%s" % updated["status"])
    return 0


# ---------------------------------------------------------------------------
# relation 子命令（本地确认边界）
# ---------------------------------------------------------------------------
def cmd_relation(args):
    return RELATION_SUBCOMMANDS[args.relation_action](args)


def _relation_confirm_local(args):
    """Issue the existing operation-bound local confirmation for MCP commit."""
    try:
        confirmation = _relations().confirm_local(
            args.operation_id,
            review_packet_digest_confirm=args.review_packet_digest_confirm,
            approved_by=args.approved_by,
            approval_note=args.approval_note,
            ttl_seconds=args.ttl_seconds)
    except RelationWorkError as exc:
        print(json.dumps({
            "status": "ERROR",
            "reason_code": type(exc).__name__.upper(),
            "message": str(exc),
        }, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({
        "status": "CONFIRMATION_ISSUED",
        "confirmation": confirmation,
        "next_action": {
            "tool": "emh_relation_work",
            "action": "commit",
            "request": {"operation_id": args.operation_id},
        },
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_remember(args):
    """explicit remember：`emh remember <claim> --source <path> --project <pid>`。"""
    if not args.source:
        print("必须提供 --source <file>（证据文件；只投递 Candidate，不直接写 "
              "Journal）", file=sys.stderr)
        return 1
    loop = _loop()
    candidate = loop.intake_file(
        args.source, source_type=args.source_type,
        candidate_type="EXPLICIT_REMEMBER", claim=args.claim,
        claim_domain=args.claim_domain, project_id=args.project,
        working_dir=args.working_dir, sensitivity_hint=args.sensitivity_hint,
        note="emh remember")
    print("candidate=%s status=%s room=%s" % (
        candidate["candidate_id"], candidate["status"], candidate["room_id"]))
    print("claim=%s" % candidate["claim"])
    print("（被动投递完成；journal 零写入。接下来: emh candidate prepare %s）"
          % candidate["candidate_id"])
    return 0


CANDIDATE_SUBCOMMANDS = {
    "list": _candidate_list,
    "show": _candidate_show,
    "prepare": _candidate_prepare,
    "approve": _candidate_approve,
    "reject": _candidate_reject,
}

RELATION_SUBCOMMANDS = {
    "confirm-local": _relation_confirm_local,
}


def cmd_material_batch(args):
    """Formal post-hoc material batch -> synthesis Candidate."""
    try:
        items = []
        if args.manifest:
            authorization = check_manifest_intake_authorization(args.manifest)
            if authorization["status"] == INTAKE_NOT_AUTHORIZED:
                print(json.dumps({
                    "status": "BATCH_FAILED",
                    "reason_code": INTAKE_NOT_AUTHORIZED,
                    "machine_reason": authorization["reason_code"],
                    "message": "migration intake authorization 未通过前置校验",
                }, ensure_ascii=False))
                return 2
            items.extend(load_manifest(args.manifest))
        if args.directory:
            items.extend(bounded_directory(
                args.directory, recursive=args.recursive,
                source_type=args.source_type))
        items.extend({"kind": "file", "path": path,
                      "source_type": args.source_type}
                     for path in (args.file or []))
        items.extend({"kind": "handoff", "path": path}
                     for path in (args.handoff or []))
        if not items:
            raise MaterialBatchError("MATERIAL_INPUT_REQUIRED")
        result = MaterialMainline(_loop()).intake(
            items, project_id=args.project, working_dir=args.working_dir,
            candidate_type=args.candidate_type,
            claim_domain=args.claim_domain, explicit_claim=args.claim,
            prepare=args.prepare)
    except (MaterialBatchError, ProjectResolutionError, WriteLoopError) as exc:
        if isinstance(exc, MaterialBatchError):
            reason_code = str(exc)
        elif isinstance(exc, ProjectResolutionError):
            reason_code = "PROJECT_CONTEXT_REQUIRED"
        else:
            reason_code = "MATERIAL_MAINLINE_FAILED"
        print(json.dumps({
            "status": "BATCH_FAILED",
            "reason_code": reason_code,
            "machine_reason": reason_code,
            "message": "material-batch 输入或项目上下文未通过受控校验",
        }, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("candidate") is not None else 2


def cmd_doctor(args):
    if args.live or args.state_root is not None or args.project_id is not None or args.credential_stdin:
        from console_runtime.standalone_connection import live_report
        if not args.live or args.state_root is None or args.control_root is not None or args.skip_canonical:
            report = {"status": "BLOCKED", "reason_code": "STANDALONE_DOCTOR_ARGUMENTS_INVALID"}
        else:
            report = live_report(args.state_root, args.project_id, lambda: _setup_credential(args))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "OK" else 2
    from console_runtime.installation import InstallationError, doctor_report
    try:
        report = doctor_report(
            control_root=args.control_root,
            include_canonical=not args.skip_canonical,
        )
    except InstallationError as exc:
        print(json.dumps({"status": "BLOCKED", "reason_code": exc.code}, ensure_ascii=False))
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["overall_status"] == "HEALTHY" else 2


def cmd_epistemic(args):
    from ingestion.projection_restore import restore_mode
    with restore_mode(True):
        result = _gateway(read_only=True).inspect(
            kind="epistemic",
            project_id=args.project,
            limit=args.limit,
            identifier=args.entity_id,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("status") == "OK" else 2


def cmd_protocol_conformance(args):
    from console_runtime.protocol_conformance import run_conformance_vectors
    try:
        report = run_conformance_vectors(args.vectors)
    except (OSError, json.JSONDecodeError, TypeError, KeyError, ValueError) as exc:
        print(json.dumps({
            "implementation": "python-emh-v1",
            "status": "ERROR",
            "error": "%s: %s" % (type(exc).__name__, exc),
        }, indent=2, ensure_ascii=False))
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["failed"] == 0 else 1


def cmd_submit_receipt(args):
    """Submit one JSON Engineering Fact Receipt through the shared Gateway."""
    try:
        with open(args.file, "r", encoding="utf-8") as handle:
            receipt = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"transport_status": "OK", "ingestion_status": "REJECTED",
                          "reason_code": "RECEIPT_FILE_INVALID",
                          "message": type(exc).__name__}, ensure_ascii=False))
        return 2
    result = _gateway().submit_engineering_receipt(
        receipt, transport="CLI", submission_scope=args.submission_scope)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("transport_status") != "OK":
        return 3
    return 0 if result.get("ingestion_status") in (
        "ACCEPTED", "REVIEW_REQUIRED") else 2


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(prog="emh", description="EMH CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    from console_runtime.workspace_backup import register as register_backup
    register_backup(sub)
    sub.add_parser("update-check", help="检查已安装 Wheel 的 GitHub 更新，输出 JSON，不下载或安装")
    sub.add_parser("installation", help="受信制品选择、恢复与当前用户安装控制（无需 resident）")

    sub.add_parser("status", help="系统健康").set_defaults(fn=cmd_status)
    p = sub.add_parser("setup", help="显式 Setup 状态分类与初始化")
    setup_sub = p.add_subparsers(dest="setup_action", required=True)
    setup_status = setup_sub.add_parser(
        "status", help="显式 roots 的只读、零副作用分类")
    setup_status.add_argument("--state-root", required=True)
    setup_status.add_argument("--install-root", required=True)
    setup_status.add_argument("--resource-root", required=True)
    setup_status.add_argument("--data-root", default=None)
    setup_status.add_argument("--config-root", default=None)
    setup_status.add_argument("--run-root", default=None)
    setup_status.set_defaults(fn=cmd_setup_status)
    setup_init = setup_sub.add_parser(
        "init", help="Owner-supplied credential 的幂等 State Genesis")
    setup_init.add_argument("--state-root", required=True)
    setup_init.add_argument("--install-root", required=True)
    setup_init.add_argument("--resource-root", required=True)
    setup_init.add_argument("--data-root", default=None)
    setup_init.add_argument("--config-root", default=None)
    setup_init.add_argument("--run-root", default=None)
    setup_init.add_argument("--project-id", required=True)
    setup_init.add_argument("--actor-id", required=True)
    setup_init.add_argument("--actor-role", required=True)
    setup_init.add_argument(
        "--credential-stdin", action="store_true",
        help="从显式 stdin 读取一次 credential；不回显、不进入 JSON")
    setup_init.add_argument(
        "--enable-standalone-local-writes", action="store_true",
        help="由 Owner 显式启用独立本机工作区的普通工程回执写入权限（绝不用于托管现网）")
    setup_init.set_defaults(fn=cmd_setup_init)
    setup_run = setup_sub.add_parser(
        "run", help="单一路径初始化/续跑并验证 EMH Ready")
    setup_run.add_argument("--state-root", required=True)
    setup_run.add_argument("--installation-control-root", default=None)
    setup_run.add_argument("--write-operation-id", default=None)
    setup_run.add_argument("--expected-control-sha256", default=None)
    setup_run.add_argument("--install-root", default=None)
    setup_run.add_argument("--resource-root", default=None)
    setup_run.add_argument("--data-root", default=None)
    setup_run.add_argument("--config-root", default=None)
    setup_run.add_argument("--run-root", default=None)
    project_input = setup_run.add_mutually_exclusive_group(required=True)
    project_input.add_argument("--project-id")
    project_input.add_argument("--working-dir")
    setup_run.add_argument("--actor-id", required=True)
    setup_run.add_argument("--actor-role", default="OWNER")
    setup_run.add_argument(
        "--credential-stdin", action="store_true",
        help="从显式 stdin 读取一次 credential；不回显、不进入 JSON")
    setup_run.set_defaults(fn=cmd_setup_run)
    p = sub.add_parser(
        "preflight", help="Zero-to-Ready 只读、零副作用目标检查")
    p.add_argument("--mode", choices=[item.value for item in DistributionMode],
                   required=True)
    p.add_argument("--deployment-profile",
                   choices=["CORE_ONLY", "LOCAL_CONSOLE", "GATEWAY_ONLY",
                            "REMOTE_TUNNEL"], required=True)
    p.add_argument("--install-root", required=True)
    p.add_argument("--resource-root", required=True)
    p.add_argument("--data-root", required=True)
    p.add_argument("--runtime-root", required=True)
    p.add_argument("--config-root", required=True)
    p.add_argument("--interpreter", default=None)
    p.add_argument("--integration", action="append", default=[])
    p.add_argument("--emh-version", default="UNKNOWN")
    p.set_defaults(fn=cmd_preflight)
    p = sub.add_parser(
        "discover", help="机器级 EMH 定位（不要求 repo 或 Project）")
    location = p.add_mutually_exclusive_group()
    location.add_argument("--state-root", type=Path,
                          help="Read this standalone workspace's default run/discovery.json")
    location.add_argument("--locator-path", type=Path,
                          help="Read the exact locator configured for mcp-serve")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true",
                        help="输出机器可读 discovery contract")
    output.add_argument("--format", choices=("json", "vscode"), default="json",
                        help="Use vscode with --state-root for a token-free mcp.json template")
    p.set_defaults(fn=cmd_discover)
    p = sub.add_parser(
        "mcp-serve", help="针对显式本机工作区启动回环 MCP Gateway（支持优雅 stop-file 停服）")
    p.add_argument("--no-update-check", action="store_true",
                   help="关闭公开 Wheel 启动后及每日的 GitHub 更新检查，亦可设置 EMH_UPDATE_CHECK=0")
    location = p.add_mutually_exclusive_group(required=True)
    location.add_argument("--state-root")
    location.add_argument("--workspace", type=Path,
                          help="Reuse an initialized workspace containing state, install and resource")
    p.add_argument("--install-root", default=None)
    p.add_argument("--resource-root", default=None)
    p.add_argument("--data-root", default=None)
    p.add_argument("--config-root", default=None)
    p.add_argument("--run-root", default=None)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18790,
                   help="Standalone gateway port (default: 18790)")
    p.add_argument(
        "--delegation-mode",
        choices=("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT"),
        default="CONFIRM_ON_HIGH_IMPACT")
    p.add_argument(
        "--standalone-local-writes", action="store_true",
        help="启用已由 Owner 显式授权的独立本机工作区回执写入")
    p.add_argument("--projection-restore", action="store_true",
                   help="Use verified projection restore for gateway requests when a journal proof exists")
    p.add_argument("--stop-file", default=None)
    p.add_argument("--locator-path", default=None)
    p.set_defaults(fn=cmd_mcp_serve)
    p = sub.add_parser(
        "gateway-lifecycle", help="制品内当前用户 Gateway 生命周期")
    lifecycle_sub = p.add_subparsers(
        dest="gateway_lifecycle_action", required=True)
    for lifecycle_action in ("install", "status", "start", "stop", "uninstall"):
        lifecycle = lifecycle_sub.add_parser(lifecycle_action)
        lifecycle.add_argument("--state-root", required=True)
        lifecycle.add_argument("--install-root", default=None)
        lifecycle.add_argument("--resource-root", default=None)
        lifecycle.add_argument("--data-root", default=None)
        lifecycle.add_argument("--config-root", default=None)
        lifecycle.add_argument("--run-root", default=None)
        lifecycle.add_argument("--interpreter", default=None)
        lifecycle.add_argument("--port", type=int, default=8790,
                               help="Managed gateway port (default: 8790)")
        lifecycle.add_argument(
            "--delegation-mode",
            choices=("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT"),
            default="CONFIRM_ON_HIGH_IMPACT")
        lifecycle.add_argument("--wait-seconds", type=float, default=30)
        lifecycle.set_defaults(fn=cmd_gateway_lifecycle)
    sub.add_parser("projects", help="已知项目").set_defaults(fn=cmd_projects)
    sub.add_parser("rooms", help="Room 列表").set_defaults(fn=cmd_rooms)

    p = sub.add_parser("actor", help="本地 Actor identity owner 控制面")
    asub = p.add_subparsers(dest="actor_action", required=True)
    ar = asub.add_parser("register", help="注册稳定 Actor 并一次性签发 credential")
    ar.add_argument("actor_id")
    ar.set_defaults(fn=cmd_actor)
    arc = asub.add_parser(
        "rotate-credential",
        help="原子替换已注册 Actor credential；不改变启用状态")
    arc.add_argument("actor_id")
    arc.set_defaults(fn=cmd_actor)
    al = asub.add_parser("list", help="列出 Actor；不显示 credential verifier")
    al.set_defaults(fn=cmd_actor)
    ash = asub.add_parser("show", help="显示一个 Actor identity 状态")
    ash.add_argument("actor_id")
    ash.set_defaults(fn=cmd_actor)
    ae = asub.add_parser("enable", help="启用已注册 Actor")
    ae.add_argument("actor_id")
    ae.set_defaults(fn=cmd_actor)
    ad = asub.add_parser("disable", help="停用已注册 Actor")
    ad.add_argument("actor_id")
    ad.set_defaults(fn=cmd_actor)

    p = sub.add_parser("project", help="本机项目建档和 Actor 绑定")
    psub = p.add_subparsers(dest="project_action", required=True)
    pc = psub.add_parser("create", allow_abbrev=False, help="预检新项目，显式 --apply 才建档")
    pc.add_argument("--state-root", required=True, help="已启用独立本机写入的工作区绝对路径")
    pc.add_argument("--install-root", default=_WORKSPACE)
    pc.add_argument("--resource-root", default=_WORKSPACE)
    pc.add_argument("--ack-backup-limit", action="store_true", help=argparse.SUPPRESS)
    pc.add_argument("--project-id", required=True)
    pc.add_argument("--title", required=True)
    pc.add_argument("--directory", required=True)
    pc.add_argument("--actor-id", required=True)
    pc.add_argument("--apply", action="store_true", help="确认创建并绑定现有 Actor")
    pc.set_defaults(fn=cmd_project_create)
    pb = psub.add_parser("bind-actor", help="将稳定 Actor 加入现有 Project")
    pb.add_argument("actor_id")
    pb.add_argument("project_id")
    pb.set_defaults(fn=cmd_project_actor)
    pu = psub.add_parser("unbind-actor", help="解除 Actor membership；不改历史")
    pu.add_argument("actor_id")
    pu.add_argument("project_id")
    pu.set_defaults(fn=cmd_project_actor)
    pl = psub.add_parser("list-actors", help="列出现有 Project 的 Actor bindings")
    pl.add_argument("project_id")
    pl.set_defaults(fn=cmd_project_actor)

    p = sub.add_parser(
        "transport-principal",
        help="本地 Owner 管理 external principal 到现有 Actor 的绑定")
    tsub = p.add_subparsers(dest="transport_principal_action", required=True)
    tl = tsub.add_parser("list", help="列出 transport principal bindings")
    tl.set_defaults(fn=cmd_transport_principal)
    ti = tsub.add_parser("inspect", help="按 exact binding_id 检查 binding")
    ti.add_argument("binding_id")
    ti.set_defaults(fn=cmd_transport_principal)
    tb = tsub.add_parser("bind", help="绑定 verified principal 到已注册 Actor")
    tb.add_argument("--profile-id", required=True)
    tb.add_argument("--issuer", required=True)
    tb.add_argument("--subject", required=True)
    tb.add_argument("--client-id", required=True)
    tb.add_argument("--actor-id", required=True)
    tb.set_defaults(fn=cmd_transport_principal)
    for action, help_text in (
            ("disable", "立即停用 exact binding"),
            ("enable", "重新启用 exact binding"),
            ("unbind", "按 exact binding_id 删除 binding")):
        item = tsub.add_parser(action, help=help_text)
        item.add_argument("binding_id")
        item.set_defaults(fn=cmd_transport_principal)

    p = sub.add_parser(
        "bootstrap", help="只读恢复工程上下文（CLI/MCP 共用合同）")
    p.add_argument("--diagnostics", action="store_true",
                   help="将有界阶段计时写入 stderr；stdout 保持 Bootstrap JSON")
    p.add_argument("--project", required=True,
                   help="显式 project:<name>；禁止猜测或自动注册")
    p.set_defaults(fn=cmd_bootstrap)

    p = sub.add_parser(
        "local-connector", help="Generic local STDIO connector owner 控制面")
    local_sub = p.add_subparsers(
        dest="local_connector_area", required=True)

    profile = local_sub.add_parser("profile", help="管理非秘密 fixed profile")
    profile_sub = profile.add_subparsers(
        dest="local_connector_action", required=True)
    provision = profile_sub.add_parser("provision")
    provision.add_argument("--profile-id", required=True)
    provision.add_argument("--expected-instance-id", required=True)
    provision.add_argument("--expected-actor-id", required=True)
    provision.add_argument("--expected-project-id", required=True)
    provision.set_defaults(fn=cmd_local_connector)
    profile_status = profile_sub.add_parser("status")
    profile_status.add_argument("--profile-id", required=True)
    profile_status.set_defaults(fn=cmd_local_connector)

    credential = local_sub.add_parser(
        "credential", help="经 stdin 验证后管理 protected credential")
    credential_sub = credential.add_subparsers(
        dest="local_connector_action", required=True)
    for action in ("set", "replace"):
        item = credential_sub.add_parser(action)
        item.add_argument("--profile-id", required=True)
        item.add_argument("--credential-stdin", action="store_true",
                          help="必需；credential 仅从当前 stdin 读取")
        item.set_defaults(fn=cmd_local_connector)
    credential_delete = credential_sub.add_parser("delete")
    credential_delete.add_argument("--profile-id", required=True)
    credential_delete.set_defaults(fn=cmd_local_connector)

    client_config = local_sub.add_parser(
        "client-config", help="渲染通用、无秘密 STDIO 配置")
    client_sub = client_config.add_subparsers(
        dest="local_connector_action", required=True)
    render = client_sub.add_parser("render")
    render.add_argument("--profile-id", required=True)
    render.add_argument("--interpreter", default=sys.executable)
    render.set_defaults(fn=cmd_local_connector)

    p = sub.add_parser(
        "produce-receipt",
        help="Task Result + machine facts -> ENGINEERING_FACT_RECEIPT_V1")
    p.add_argument("--task-result", required=True,
                   help="bounded UTF-8 JSON Task Result")
    p.add_argument("--output", required=True, help="Receipt JSON output")
    p.add_argument("--repo-root", default=_WORKSPACE,
                   help="Git machine fact repository root")
    p.add_argument("--force", action="store_true",
                   help="允许覆盖指定 Receipt output")
    p.add_argument("--submit", action="store_true",
                   help="提交既有 Gateway；routine 完整机器合同可自动晋升")
    p.set_defaults(fn=cmd_produce_receipt)

    p = sub.add_parser(
        "validate-receipt",
        help="纯本地校验并派生 Receipt identity；不提交、不创建 Candidate")
    p.add_argument("--file", required=True, help="UTF-8 JSON receipt 文件")
    p.set_defaults(fn=cmd_validate_receipt)

    p = sub.add_parser("search", help="FTS 搜索")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--projection-restore", action="store_true",
                   help="Use verified projection restore when a journal proof exists")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("context", help="Recall Context Pack")
    p.add_argument("query")
    p.add_argument("--project", default=None)
    p.add_argument("--intent", default="CURRENT_CONTEXT",
                   choices=["CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION",
                            "INCIDENT", "EVIDENCE", "PROVENANCE", "TIMELINE"])
    p.add_argument("--budget", type=int, default=DEFAULT_RECALL_BUDGET)
    p.add_argument("--history", action="store_true")
    p.add_argument("--provenance", action="store_true")
    p.add_argument("--detail", type=int, default=10)
    p.add_argument("--projection-restore", action="store_true",
                   help="Use verified projection restore when a journal proof exists")
    p.set_defaults(fn=cmd_context)

    p = sub.add_parser("remember", help="Explicit Remember（投递 Candidate）")
    p.add_argument("claim")
    p.add_argument("--source", default=None, help="证据文件路径")
    p.add_argument("--source-type", default="DOCUMENT")
    p.add_argument("--project", default=None)
    p.add_argument("--working-dir", default=None)
    p.add_argument("--claim-domain", default="INTERPRETATION")
    p.add_argument("--sensitivity-hint", default=None)
    p.set_defaults(fn=cmd_remember)

    p = sub.add_parser("candidate", help="Candidate 队列操作")
    csub = p.add_subparsers(dest="candidate_action", required=True)
    cl = csub.add_parser("list", help="列出 candidates")
    cl.add_argument("--status", default=None)
    cl.add_argument("--candidate-type", default=None)
    cl.set_defaults(fn=cmd_candidate)
    cs = csub.add_parser("show", help="显示 candidate 详情")
    cs.add_argument("candidate_id")
    cs.set_defaults(fn=cmd_candidate)
    cp = csub.add_parser("prepare", help="全链校验生成 Review Packet")
    cp.add_argument("candidate_id")
    cp.set_defaults(fn=cmd_candidate)
    ca = csub.add_parser("approve", help="显式确认 digest 后批准（禁 auto-approve）")
    ca.add_argument("candidate_id")
    ca.add_argument("--approved-by", default="cli-user")
    ca.set_defaults(fn=cmd_candidate)
    cr = csub.add_parser("reject", help="拒绝 candidate")
    cr.add_argument("candidate_id")
    cr.set_defaults(fn=cmd_candidate)

    p = sub.add_parser(
        "relation", help="Relation 本地确认入口；prepare/commit 继续走 MCP Gateway")
    rsub = p.add_subparsers(dest="relation_action", required=True)
    rc = rsub.add_parser(
        "confirm-local",
        help="为 READY_FOR_REVIEW Relation 签发一次性本地确认")
    rc.add_argument("operation_id")
    rc.add_argument("--review-packet-digest-confirm", required=True)
    rc.add_argument("--approved-by", required=True,
                    help="真实本地复核者身份；WEB_CHATGPT 被拒绝")
    rc.add_argument("--approval-note", default=None)
    rc.add_argument("--ttl-seconds", type=int, default=900)
    rc.set_defaults(fn=cmd_relation)

    p = sub.add_parser(
        "material-batch",
        help="Post-hoc materials -> synthesis Candidate（不自动批准）")
    p.add_argument("--manifest", default=None, help="JSON material manifest")
    p.add_argument("--directory", default=None, help="bounded material directory")
    p.add_argument("--recursive", action="store_true")
    p.add_argument("--file", action="append", default=[],
                   help="普通工程材料文件；可重复")
    p.add_argument("--handoff", action="append", default=[],
                   help="handoff Markdown/TXT/JSON；可重复")
    p.add_argument("--source-type", default="DOCUMENT")
    p.add_argument("--project", default=None)
    p.add_argument("--working-dir", default=None)
    p.add_argument("--candidate-type", default="TASK_CLOSEOUT")
    p.add_argument("--claim-domain", default="INTERPRETATION")
    p.add_argument("--claim", default=None,
                   help="显式 claim；缺省执行 deterministic synthesis")
    p.add_argument("--prepare", action="store_true",
                   help="生成 Review Packet；仍不 approve/canonical write")
    p.set_defaults(fn=cmd_material_batch)

    p = sub.add_parser(
        "submit-receipt",
        help="Submit ENGINEERING_FACT_RECEIPT_V1（共享 MCP/CLI Gateway）")
    p.add_argument("--file", required=True, help="UTF-8 JSON receipt 文件")
    p.add_argument(
        "--submission-scope",
        choices=(SUBMISSION_SCOPE_PROJECT,
                 SUBMISSION_SCOPE_GLOBAL_GOVERNANCE),
        default=SUBMISSION_SCOPE_PROJECT,
        help="System-resolved target scope; GLOBAL_GOVERNANCE is local CLI only")
    p.set_defaults(fn=cmd_submit_receipt)
    p = sub.add_parser(
        "doctor",
        help="只读统一运维诊断：汇聚控制态、载体收敛、自动重启策略、Canonical 状态与下一步建议")
    p.add_argument("--control-root", default=None, help="控制目录路径（默认读取 EMH_CONTROL_ROOT 或默认控制目录）")
    p.add_argument("--skip-canonical", action="store_true", help="跳过 Canonical 只读校验（更快）")
    p.add_argument("--state-root", type=Path, help="Standalone workspace for --live")
    p.add_argument("--live", action="store_true",
                   help="Check the local MCP identity, project and advisory write contract without writing")
    p.add_argument("--project-id", help="Expected project for --live (optional with one binding)")
    p.add_argument("--credential-stdin", action="store_true",
                   help="Read the --live credential from stdin instead of a hidden prompt")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser(
        "epistemic",
        help="只读认知评估：查看项目或单实体的证据资格、适用范围、冲突与待查清单")
    p.add_argument("--project", required=True, help="工程记录所属的项目 ID")
    p.add_argument("--entity-id", default=None, help="可选单实体 ID（如 MEM-.../DEC-.../INC-...）")
    p.add_argument("--limit", type=int, default=50, help="项目汇总最大返回条数")
    p.set_defaults(fn=cmd_epistemic)
    p = sub.add_parser(
        "protocol-conformance",
        help="只读协议一致性验证：对中立测试向量执行 EMH_PROTOCOL_V1 校验")
    p.add_argument("--vectors", required=True, help="中立协议一致性测试向量 JSON 文件路径")
    p.set_defaults(fn=cmd_protocol_conformance)
    return parser


def main(argv=None):
    global _SELECTED_ROOT_ROUTES
    # Windows pipes can default to a code page that cannot encode CLI help
    # or project text. Leave consoles, host-supplied streams and stdin alone.
    if (sys.platform == "win32" and argv is None and sys.stdout is not None
            and sys.stdout is sys.__stdout__ and not sys.stdout.isatty()):
        sys.stdout.reconfigure(encoding="utf-8")
    if os.environ.get("EMH_EXPLICIT_PRODUCER_ROOTS") == "1":
        from console_runtime.paths import validate_producer_environment
        try:
            validate_producer_environment()
        except (ValueError, OSError) as exc:
            print(json.dumps({"status": "BLOCKED", "reason_code": str(exc)}))
            return 2
    values = list(sys.argv[1:] if argv is None else argv)
    if values and values[0] == "root-relocation":
        from console_runtime.root_relocation import main as relocation_main
        return relocation_main(values[1:])
    if values and values[0] == "normal-target-handoff":
        # Construction provides a LAB API only. No production execution switch.
        print(json.dumps({"status": "BLOCKED", "reason_code":
            "LAB_QUALIFIED_PERMIT_NOT_PRODUCTION_AUTHORITY", "mutation_performed": False}))
        return 2
    if values and values[0] == "installation":
        from console_runtime.installation import main as installation_main
        return installation_main(values[1:])
    parser = build_parser()
    args = parser.parse_args(values)
    if args.command == "update-check":
        from console_runtime.update_check import main as check_updates
        return check_updates()
    if args.command == "backup":
        from console_runtime.workspace_backup import main as run_backup
        return run_backup(args)
    if args.command == "project" and args.project_action == "create":
        # Only the explicit standalone workspace is eligible for this operation.
        return args.fn(args)
    previous = _SELECTED_ROOT_ROUTES
    previous_gateway = _CLI_BUSINESS_GATEWAY.set(None)
    route_environment = {key: os.environ.get(key) for key in (
        "EMH_INSTALL_ROOT", "EMH_RESOURCE_ROOT", "EMH_DATA_ROOT", "EMH_RUNTIME_ROOT",
        "EMH_CONFIG_ROOT", "EMH_CANONICAL_ROOT", "EMH_RUN_DIR", "EMH_READMODEL_DIR",
        "EMH_DISCOVERY_LOCATOR")}
    try:
        if args.command not in ("setup", "preflight", "discover", "gateway-lifecycle", "mcp-serve", "doctor", "protocol-conformance"):
            from console_runtime.installation import (
                selected_cli_routes, selected_cli_migration_mode, InstallationError)
            try:
                with selected_cli_migration_mode(_migration_read_only_cli(args)):
                    control_root = os.environ.get("EMH_CONTROL_ROOT")
                    if control_root is not None:
                        if not control_root or control_root.strip() != control_root:
                            raise InstallationError("CONTROL_ROOT_INVALID")
                        if not Path(control_root).is_absolute():
                            raise InstallationError("ABSOLUTE_CONTROL_ROOT_REQUIRED")
                        if not Path(control_root).is_dir():
                            raise InstallationError("CONTROL_ROOT_NOT_FOUND")
                    route_arguments = {} if control_root is None else {"control_root": control_root}
                    _SELECTED_ROOT_ROUTES = selected_cli_routes(
                        Path(__file__).resolve().parents[1], **route_arguments)
            except InstallationError as exc:
                print(json.dumps({"status": "BLOCKED", "reason_code": exc.code}))
                return 2
        if _requires_cli_generation_admission(args):
            from console_runtime.installation import InstallationError
            try:
                _require_cli_generation_admission()
            except InstallationError as exc:
                print(json.dumps({
                    "status": "BLOCKED",
                    "reason_code": exc.code,
                    "generation_status": "NOT_READY",
                    "candidate_created": False,
                    "canonical_effect": "NONE",
                }, ensure_ascii=False))
                return 2
        if not _migration_read_only_cli(args) and args.command not in ("setup", "preflight", "discover", "gateway-lifecycle", "mcp-serve", "doctor"):
            from console_runtime import installation
            gateway = (None if args.command in ("local-connector", "transport-principal")
                       else _gateway())
            token = _CLI_BUSINESS_GATEWAY.set(gateway)
            store_token = None
            try:
                stores = {}
                if args.command == "local-connector":
                    stores[args.command] = _local_connector_store()
                elif args.command == "transport-principal":
                    stores[args.command] = _transport_bindings()
                store_token = _CLI_CONTROL_STORES.set(stores)
                targets = _cli_business_targets(args)
                route_binding = {name: os.environ.get(name) for name in (
                    "EMH_RUN_DIR", "EMH_CONFIG_ROOT", "EMH_CANONICAL_ROOT", "EMH_READMODEL_DIR",
                    "EMH_DATA_ROOT", "EMH_RUNTIME_ROOT", "EMH_CONTROL_ROOT")}
                directories = (() if args.command == "local-connector" or gateway is None or args.command in ("actor", "project") else
                    (gateway.run_dir, gateway.config_root, Path(gateway.data_dir)))
                # The original publisher atomically replaces the readmodel leaf.
                # Classify its actual path, but pin its stable parent location.
                local_outputs = ((Path(os.path.abspath(args.output)),)
                    if args.command == "produce-receipt" else ())
                with installation.cli_business_scope(targets, directories=directories, local_outputs=local_outputs):
                    if any(os.environ.get(name) != value for name, value in route_binding.items()):
                        raise installation.InstallationError("CLI_BUSINESS_ROUTE_CHANGED")
                    return args.fn(args)
            except installation.InstallationError as exc:
                print(json.dumps({"status": "BLOCKED", "reason_code": exc.code}))
                return 2
            finally:
                if store_token is not None:
                    _CLI_CONTROL_STORES.reset(store_token)
                _CLI_BUSINESS_GATEWAY.reset(token)
        return args.fn(args)
    finally:
        _SELECTED_ROOT_ROUTES = previous
        _CLI_BUSINESS_GATEWAY.reset(previous_gateway)
        for key, value in route_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    sys.exit(main())
