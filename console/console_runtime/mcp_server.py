"""Independent loopback-only Streamable HTTP MCP server for EMH."""
import argparse
import json
import logging
import os
import re
import site
import sys
import uuid
from pathlib import Path
from typing import Any


_RUNTIME_SITE_FLAG = "--runtime-site-packages"


def _activate_runtime_site_packages(argv):
    """Load a selected venv when a real base pythonw.exe is the carrier.

    Some managed Windows venvs install identical console launchers as both
    python.exe and pythonw.exe.  The scheduled task therefore invokes the
    base interpreter's genuine GUI-subsystem pythonw.exe and supplies the
    venv site-packages path explicitly.  This bootstrap must run before the
    MCP imports below.
    """
    if _RUNTIME_SITE_FLAG not in argv:
        return
    index = argv.index(_RUNTIME_SITE_FLAG)
    if index + 1 >= len(argv):
        raise SystemExit("--runtime-site-packages requires a path")
    selected = Path(argv[index + 1]).resolve()
    if not selected.is_dir():
        raise SystemExit("--runtime-site-packages must be a directory")
    site.addsitedir(str(selected))


_activate_runtime_site_packages(sys.argv)

_WORKSPACE = str(Path(__file__).resolve().parents[2])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .bootstrap import restore_engineering_context
from .gateway_contracts import DELEGATION_MODES, GatewayError
from .orchestrator import OrchestratorGateway
from .paths import ensure_run_dir, run_dir
from .receipt_producer import submit_receipt_input
from .security import loopback_only
from .transport_auth import (
    DUAL, LEGACY_FIXED, OAUTH_ONLY, LegacyActorAccessToken,
    TransportAuthError, TransportProfileMiddleware, TransportTokenVerifier,
    VerifiedPrincipalAccessToken, normalize_external_issuer,
    normalize_resource, validate_auth_mode,
)
from .transport_principal_bindings import (
    TransportPrincipalBindingError, TransportPrincipalBindings,
)


DEFAULT_MCP_PORT = 8790
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
DISCOVERY_LOCATOR_VERSION = "EMH_DISCOVERY_LOCATOR_V1"
DISCOVERY_PROTOCOL = "MCP_STREAMABLE_HTTP"

_TOOL_CALL_LOGGER = logging.getLogger("emh.mcp")
_SAFE_RESULT_STATUS = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_RECEIPT_ID = re.compile(r"^EFR-[A-Z0-9-]{1,64}$")
_SAFE_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_DISCOVERY_GATEWAY = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost|\[::1\]):(?P<port>\d{1,5})/mcp$")
_DISCOVERY_FIELDS = frozenset({
    "contract_version", "installed", "instance_id", "protocol", "gateway",
    "onboarding", "cli_entry", "project_discovery", "project_id_required",
    "project_membership_embedded", "secret_material", "runtime_status",
    "locator_semantics",
})


def discovery_locator_path(*, environ=None, home_dir=None):
    """Return the stable per-user EMH locator path without project knowledge."""
    environment = os.environ if environ is None else environ
    override = environment.get("EMH_DISCOVERY_LOCATOR")
    if override:
        return Path(override)
    base = (environment.get("XDG_CONFIG_HOME")
            or environment.get("LOCALAPPDATA")
            or environment.get("APPDATA"))
    if base:
        return Path(base) / "emh" / "locator.json"
    home = Path.home() if home_dir is None else Path(home_dir)
    return home / ".config" / "emh" / "locator.json"


def build_discovery_locator(*, host="127.0.0.1", port=DEFAULT_MCP_PORT,
                            cli_entry=None):
    """Build non-secret deployment facts shared by resident and CLI discovery."""
    loopback_only(host)
    if not 1 <= int(port) <= 65535:
        raise ValueError("port must be in [1, 65535]")
    entry = Path(cli_entry) if cli_entry is not None else \
        Path(__file__).resolve().parents[1] / "emh.py"
    return {
        "contract_version": DISCOVERY_LOCATOR_VERSION,
        "installed": True,
        "instance_id": "EMH_LOCAL_USER_DEFAULT",
        "protocol": DISCOVERY_PROTOCOL,
        "gateway": "http://%s:%d/mcp" % (host, int(port)),
        "onboarding": "AVAILABLE",
        "cli_entry": str(entry.resolve()),
        "project_discovery": "emh_project_discover",
        "project_id_required": False,
        "project_membership_embedded": False,
        "secret_material": False,
        "runtime_status": "CONFIGURED",
        "locator_semantics": "STANDARD_USER_CONFIG_HOME",
    }


def publish_discovery_locator(*, host="127.0.0.1", port=DEFAULT_MCP_PORT,
                              cli_entry=None, locator_path=None):
    """Atomically publish the one machine-level locator used by all adapters."""
    path = (discovery_locator_path() if locator_path is None
            else Path(locator_path))
    body = build_discovery_locator(
        host=host, port=port, cli_entry=cli_entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    try:
        temporary.write_text(
            json.dumps(body, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n",
            encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return body


def read_discovery_locator(*, locator_path=None):
    """Read only the closed, non-secret locator contract; never echo extras."""
    path = (discovery_locator_path() if locator_path is None
            else Path(locator_path))
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "contract_version": DISCOVERY_LOCATOR_VERSION,
            "installed": False,
            "onboarding": "UNAVAILABLE",
            "reason_code": "EMH_LOCATOR_NOT_AVAILABLE",
            "project_id_required": False,
            "project_membership_embedded": False,
            "secret_material": False,
        }
    expected = _DISCOVERY_FIELDS
    gateway = value.get("gateway") if isinstance(value, dict) else None
    gateway_match = (_SAFE_DISCOVERY_GATEWAY.fullmatch(gateway)
                     if isinstance(gateway, str) else None)
    cli_entry = value.get("cli_entry") if isinstance(value, dict) else None
    if (not isinstance(value, dict)
            or value.get("contract_version") != DISCOVERY_LOCATOR_VERSION
            or set(value) != expected
            or value.get("installed") is not True
            or value.get("instance_id") != "EMH_LOCAL_USER_DEFAULT"
            or value.get("protocol") != DISCOVERY_PROTOCOL
            or value.get("onboarding") != "AVAILABLE"
            or gateway_match is None
            or not 1 <= int(gateway_match.group("port")) <= 65535
            or not isinstance(cli_entry, str) or not 1 <= len(cli_entry) <= 4096
            or "\n" in cli_entry or "\r" in cli_entry
            or Path(cli_entry).name.casefold() != "emh.py"
            or value.get("project_discovery") != "emh_project_discover"
            or value.get("project_id_required") is not False
            or value.get("project_membership_embedded") is not False
            or value.get("secret_material") is not False
            or value.get("runtime_status") != "CONFIGURED"
            or value.get("locator_semantics") != "STANDARD_USER_CONFIG_HOME"):
        return {
            "contract_version": DISCOVERY_LOCATOR_VERSION,
            "installed": False,
            "onboarding": "UNAVAILABLE",
            "reason_code": "EMH_LOCATOR_INVALID",
            "project_id_required": False,
            "project_membership_embedded": False,
            "secret_material": False,
        }
    return {key: value[key] for key in expected}


def _bearer_credential(ctx):
    try:
        request = ctx.request_context.request
        authorization = request.headers.get("authorization", "")
    except (AttributeError, ValueError):
        authorization = ""
    scheme, separator, credential = authorization.partition(" ")
    if (separator != " " or scheme.casefold() != "bearer"
            or not credential or credential != credential.strip()):
        raise GatewayError(
            "ACTOR_CREDENTIAL_REQUIRED",
            "Authorization: Bearer actor credential is required")
    return credential


def _transport_actor(actor_id):
    return {"actor_id": actor_id, "role": "MCP_CLIENT"}


def _stamp_transport_actor(result, actor_id):
    if isinstance(result, dict):
        result = dict(result)
        result["actor"] = (_transport_actor(actor_id) if actor_id is not None
                           else {"actor_id": None, "role": "UNAUTHENTICATED"})
    return result


def _access_failure(exc, actor_id=None):
    return {
        "status": exc.code,
        "actor": (_transport_actor(actor_id) if actor_id is not None
                  else {"actor_id": None, "role": "UNAUTHENTICATED"}),
        "project": {}, "scope": {}, "canonical_revision": None,
        "evidence": [],
        "result": {"reason_code": exc.code, "message": str(exc)},
        "warnings": [],
    }


def _sdk_actor(gateway, transport_bindings):
    access_token = get_access_token()
    if isinstance(access_token, LegacyActorAccessToken):
        actor = gateway.actors.show(access_token.actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        if actor["onboarding_status"] != "ENABLED":
            raise GatewayError("ACTOR_DISABLED", "actor is disabled")
        return actor["actor_id"]
    if isinstance(access_token, VerifiedPrincipalAccessToken):
        try:
            return transport_bindings.resolve(
                access_token.principal())["actor_id"]
        except TransportPrincipalBindingError as exc:
            raise GatewayError(exc.code, str(exc)) from exc
    raise GatewayError(
        "TRANSPORT_PRINCIPAL_REQUIRED", "verified transport principal is required")


def _authenticated_call(tool_name, gateway, ctx, invoke, *, project_id=None,
                        require_membership=False, auth_mode=LEGACY_FIXED,
                        transport_bindings=None):
    def call():
        actor_id = None
        try:
            if auth_mode == LEGACY_FIXED:
                actor = gateway.authenticate_actor(_bearer_credential(ctx))
                actor_id = actor["actor_id"]
            else:
                actor_id = _sdk_actor(gateway, transport_bindings)
            if require_membership:
                gateway.require_project_access(actor_id, project_id)
            return _stamp_transport_actor(invoke(actor_id), actor_id)
        except GatewayError as exc:
            return _access_failure(exc, actor_id)

    return _observe_tool_call(tool_name, call)


def _candidate_project_id(gateway, request):
    if not isinstance(request, dict):
        return None
    project_id = request.get("project_id")
    if project_id is not None:
        return project_id
    candidate_id = request.get("candidate_id")
    candidate = gateway.write_loop.store.get(candidate_id) if candidate_id else None
    return None if candidate is None else candidate.get("project_id")


def _relation_project_id(gateway, request):
    if not isinstance(request, dict):
        return None
    project_id = request.get("project_id")
    if project_id is not None:
        return project_id
    operation_id = request.get("operation_id")
    operation = gateway.relations.get(operation_id) if operation_id else None
    return None if operation is None else operation.get("project_id")


def _safe_log_token(value, pattern):
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


def _observe_tool_call(tool_name, invoke):
    """Log only allowlisted server-side tool-call correlation metadata."""
    correlation_id = uuid.uuid4().hex
    _TOOL_CALL_LOGGER.info(
        "MCP_TOOL_CALL phase=START correlation_id=%s tool_name=%s",
        correlation_id, tool_name)
    try:
        result = invoke()
    except Exception as exc:
        error_type = _safe_log_token(type(exc).__name__, _SAFE_ERROR_TYPE) or "Exception"
        _TOOL_CALL_LOGGER.info(
            "MCP_TOOL_CALL phase=ERROR correlation_id=%s tool_name=%s error_type=%s",
            correlation_id, tool_name, error_type)
        raise

    result_status = None
    receipt_id = None
    if isinstance(result, dict):
        for field in ("status", "ingestion_status", "transport_status"):
            result_status = _safe_log_token(result.get(field), _SAFE_RESULT_STATUS)
            if result_status is not None:
                break
        receipt_id = _safe_log_token(result.get("receipt_id"), _SAFE_RECEIPT_ID)

    suffix = ""
    if result_status is not None:
        suffix += " result_status=%s" % result_status
    if receipt_id is not None:
        suffix += " receipt_id=%s" % receipt_id
    _TOOL_CALL_LOGGER.info(
        "MCP_TOOL_CALL phase=END correlation_id=%s tool_name=%s%s",
        correlation_id, tool_name, suffix)
    return result


class RequestSizeLimitMiddleware:
    """Bound request bodies, including chunked requests, before MCP parsing."""
    def __init__(self, app, max_bytes=MAX_HTTP_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = {key.lower(): value for key, value in scope.get("headers") or []}
        length = headers.get(b"content-length")
        if length:
            try:
                if int(length) > self.max_bytes:
                    return await self._reject(send)
            except ValueError:
                return await self._reject(send)
        messages, total = [], 0
        while True:
            message = await receive()
            messages.append(message)
            if message.get("type") == "http.request":
                total += len(message.get("body") or b"")
                if total > self.max_bytes:
                    return await self._reject(send)
                if not message.get("more_body"):
                    break
            else:
                break
        index = 0

        async def replay():
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            return {"type": "http.disconnect"}

        return await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send):
        body = b'{"error":"REQUEST_TOO_LARGE"}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode("ascii"))]})
        await send({"type": "http.response.body", "body": body})


def build_mcp_server(*, canonical_root_dir=None, run_dir_path=None,
                     readmodel_dir_path=None, delegation_mode=None,
                     host="127.0.0.1", port=DEFAULT_MCP_PORT,
                     auth_mode=LEGACY_FIXED, external_verifier=None,
                     auth_issuer=None, auth_resource=None,
                     auth_required_scope=None):
    loopback_only(host)
    validate_auth_mode(auth_mode)
    gateway = OrchestratorGateway(
        canonical_root_dir=canonical_root_dir, run_dir_path=run_dir_path,
        readmodel_dir_path=readmodel_dir_path, delegation_mode=delegation_mode)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:%d" % port, "localhost:%d" % port,
                       "[::1]:%d" % port],
        allowed_origins=["http://127.0.0.1:%d" % port,
                         "http://localhost:%d" % port])
    auth_settings = None
    token_verifier = None
    transport_bindings = None
    if auth_mode != LEGACY_FIXED:
        if external_verifier is None:
            raise TransportAuthError(
                "EXTERNAL_VERIFIER_REQUIRED", "external verifier is required")
        auth_issuer = normalize_external_issuer(auth_issuer)
        auth_resource = normalize_resource(auth_resource)
        token_verifier = TransportTokenVerifier(
            mode=auth_mode, actor_registry=gateway.actors,
            external_verifier=external_verifier, issuer=auth_issuer,
            resource=auth_resource, required_scope=auth_required_scope)
        auth_settings = AuthSettings(
            issuer_url=auth_issuer, resource_server_url=auth_resource,
            required_scopes=[auth_required_scope])
        transport_bindings = TransportPrincipalBindings(
            run_dir_path or gateway.run_dir, actor_registry=gateway.actors)
    mcp = FastMCP(
        "EMH Engineering Orchestrator Gateway",
        instructions=(
            "A fresh client first reads the machine-level EMH locator, then uses "
            "emh_project_discover when project_id is unknown. Before Bootstrap it "
            "must call emh_actor_context and verify registered=true, "
            "onboarding_status=ENABLED, and the expected actor_id; tools/list or tool "
            "visibility alone does not establish authentication. Then prefer "
            "emh_bootstrap with the resolved project_id to restore project context. "
            "Use EMH for historical WHY, "
            "evidence verification, decision reconstruction, or controlled memory work. "
            "Before any write, call emh_write_contract. Submit completed, blocked, "
            "failed, or friction-bearing engineering work through the versioned "
            "engineering receipt tool; direct Candidate work is an authorized exception. "
            "Do not repeat recall when the current conversation already has a current pack. "
            "Project-scoped calls require a registered, enabled Actor credential and an "
            "Actor-to-Project binding. Receipt executor provenance is independent from "
            "the authenticated MCP transport Actor."),
        host=host, port=port, streamable_http_path="/mcp",
        json_response=True, stateless_http=True, transport_security=security,
        auth=auth_settings, token_verifier=token_verifier)

    def authenticated_call(tool_name, ctx, invoke, *, project_id=None,
                           require_membership=False):
        return _authenticated_call(
            tool_name, gateway, ctx, invoke, project_id=project_id,
            require_membership=require_membership, auth_mode=auth_mode,
            transport_bindings=transport_bindings)

    @mcp.tool(
        name="emh_bootstrap", structured_output=True,
        description=("Restore engineering project context through project context, "
                     "CURRENT_CONTEXT recall, and projection inspection. Requires an "
                     "explicit project_id and fails closed on any inconsistency."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_bootstrap(ctx: Context,
                      project_id: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_bootstrap", ctx,
            lambda _actor: restore_engineering_context(gateway, project_id),
            project_id=project_id, require_membership=True)

    @mcp.tool(
        name="emh_project_discover", structured_output=True,
        description=("Mechanically discover a project_id from working_dir or a known "
                     "query alias. Fails closed when neither uniquely resolves."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_project_discover(ctx: Context, project_id: str | None = None,
                             query: str | None = None,
                             working_dir: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_project_discover", ctx,
            lambda actor: gateway.project_discover(
                project_id=project_id, query=query, working_dir=working_dir,
                transport_actor=actor))

    @mcp.tool(
        name="emh_actor_context", structured_output=True,
        description=("Inspect the authenticated Actor registration state and current "
                     "project bindings. Does not require an existing project binding."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_actor_context(ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_actor_context", ctx,
            lambda actor: gateway.actor_context(actor))

    @mcp.tool(
        name="emh_project_context", structured_output=True,
        description="Load the current project's GLOBAL + ACTIVE room context and CLOSED catalog.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_project_context(ctx: Context,
                            project_id: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_project_context", ctx,
            lambda _actor: gateway.project_context(project_id),
            project_id=project_id, require_membership=True)

    @mcp.tool(
        name="emh_recall", structured_output=True,
        description=("Scoped deterministic recall. Intents: CURRENT_CONTEXT, HISTORY, WHY, "
                     "DECISION, INCIDENT, EVIDENCE, PROVENANCE, TIMELINE."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_recall(query: str, ctx: Context, project_id: str | None = None,
                   intent: str = "CURRENT_CONTEXT", budget: int = 8000,
                   include_history: bool = False,
                   include_provenance: bool = False,
                   closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_recall", ctx,
            lambda _actor: gateway.recall(
                query=query, project_id=project_id, intent=intent, budget=budget,
                include_history=include_history, include_provenance=include_provenance,
                closed_room_ids=closed_room_ids),
            project_id=project_id, require_membership=True)

    @mcp.tool(
        name="emh_explain", structured_output=True,
        description="Bounded explicit WHY traversal with evidence-chain gaps reported, never inferred.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_explain(query: str, ctx: Context, project_id: str | None = None,
                    budget: int = 8000,
                    closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_explain", ctx,
            lambda _actor: gateway.explain(
                query=query, project_id=project_id, budget=budget,
                closed_room_ids=closed_room_ids),
            project_id=project_id, require_membership=True)

    @mcp.tool(
        name="emh_write_contract", structured_output=True,
        description=("Read this first before any EMH write. Returns the machine-readable "
                     "Receipt-first route, exact memory_work actions and request fields, "
                     "lifecycle, examples, and human approval boundaries. Read-only; "
                     "requires no project or chat context."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_write_contract(ctx: Context) -> dict[str, Any]:
        if auth_mode != LEGACY_FIXED:
            return authenticated_call(
                "emh_write_contract", ctx,
                lambda actor: _stamp_transport_actor(
                    gateway.write_contract(), actor))
        return _observe_tool_call(
            "emh_write_contract",
            lambda: _stamp_transport_actor(gateway.write_contract(), None))

    @mcp.tool(
        name="emh_memory_work", structured_output=True,
        description=("Controlled Candidate exception, not the normal engineering write "
                     "entry. Call emh_write_contract first. Exact wire actions: list, "
                     "inspect, create, revise, attach_evidence, reject, prepare, approve, "
                     "ingest. Unknown request fields are forbidden; public callers cannot "
                     "self-approve. Use emh_submit_engineering_receipt for engineering "
                     "results or friction."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    def emh_memory_work(action: str, request: dict,
                        ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_memory_work", ctx,
            lambda actor: gateway.memory_work(
                action=action, request=request, transport_actor=actor),
            project_id=_candidate_project_id(gateway, request),
            require_membership=True)

    @mcp.tool(
        name="emh_submit_engineering_receipt", structured_output=True,
        description=("Primary write entry for completed, blocked, failed, or friction-bearing "
                      "engineering work. Call emh_write_contract first, then submit "
                      "either EMH_ENGINEERING_FACT_RECEIPT_V1 or the closed "
                      "EMH_RECEIPT_PRODUCER_INPUT_V1 through the shared Receipt Gateway. "
                      "The authenticated transport Actor comes from the local Bearer "
                      "credential and may differ from Receipt executor provenance. "
                      "A routine machine-contract-complete record is promoted through the "
                      "existing digest-bound WriteLoop/Pipeline as EMH_MACHINE_CONTRACT; "
                      "MANUAL mode retains the review boundary."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_submit_engineering_receipt(receipt: dict,
                                       ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_submit_engineering_receipt", ctx,
            lambda actor: submit_receipt_input(
                gateway, receipt, transport="MCP", transport_actor=actor))

    @mcp.tool(
        name="emh_relation_work", structured_output=True,
        description=("Prepare, inspect, reject or commit an explicit canonical Relation. "
                     "SUPERSEDES direction is new-to-old. High-impact commit requires the "
                     "operation-bound one-shot confirmation issued locally by `emh relation "
                     "confirm-local`; public confirm fields cannot issue it."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    def emh_relation_work(action: str, request: dict,
                          ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_relation_work", ctx,
            lambda actor: gateway.relation_work(
                action=action, request=request, transport_actor=actor),
            project_id=_relation_project_id(gateway, request),
            require_membership=True)

    @mcp.tool(
        name="emh_inspect", structured_output=True,
        description=("Inspect sanitized candidates, exact receipt-to-candidate bindings, "
                     "relations, authority, audit, failures, projection or policy."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_inspect(kind: str, ctx: Context, project_id: str | None = None,
                    limit: int = 50,
                    identifier: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_inspect", ctx,
            lambda actor: gateway.inspect(
                kind=kind, project_id=project_id, limit=limit,
                identifier=identifier, transport_actor=actor),
            project_id=project_id, require_membership=True)

    @mcp.tool(
        name="emh_health", structured_output=True,
        description="Read canonical/projection/FTS/read-model and controlled workflow health.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_health(ctx: Context,
                   project_id: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_health", ctx,
            lambda _actor: gateway.health(project_id),
            project_id=project_id, require_membership=True)

    return mcp, gateway


def build_mcp_application(**kwargs):
    """Assemble the ASGI boundary without activating any resident runtime."""
    auth_mode = kwargs.get("auth_mode", LEGACY_FIXED)
    mcp, gateway = build_mcp_server(**kwargs)
    app = mcp.streamable_http_app()
    if auth_mode != LEGACY_FIXED:
        app = TransportProfileMiddleware(app, auth_mode)
    return RequestSizeLimitMiddleware(app), gateway, mcp


def main(argv=None):
    parser = argparse.ArgumentParser(prog="emh-mcp-gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_MCP_PORT)
    parser.add_argument("--canonical-root", default=None)
    parser.add_argument("--run-dir", default=None)
    parser.add_argument("--readmodel-dir", default=None)
    parser.add_argument(_RUNTIME_SITE_FLAG, default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument("--delegation-mode", choices=DELEGATION_MODES,
                        default="CONFIRM_ON_HIGH_IMPACT")
    parser.add_argument("--auth-mode", choices=(LEGACY_FIXED, DUAL, OAUTH_ONLY),
                        default=LEGACY_FIXED)
    args = parser.parse_args(argv)
    loopback_only(args.host)
    if not 1 <= args.port <= 65535:
        parser.error("port must be in [1, 65535]")
    if args.run_dir:
        os.environ["EMH_RUN_DIR"] = args.run_dir
    if args.canonical_root:
        os.environ["EMH_CANONICAL_ROOT"] = args.canonical_root
    if args.readmodel_dir:
        os.environ["EMH_READMODEL_DIR"] = args.readmodel_dir
    run_path = Path(args.run_dir or run_dir())
    run_path.mkdir(parents=True, exist_ok=True)
    log_file = run_path / "mcp-gateway.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")])
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    app, _gateway, _mcp = build_mcp_application(
        canonical_root_dir=args.canonical_root, run_dir_path=args.run_dir,
        readmodel_dir_path=args.readmodel_dir,
        delegation_mode=args.delegation_mode, host=args.host, port=args.port,
        auth_mode=args.auth_mode)
    publish_discovery_locator(host=args.host, port=args.port)
    pid_file = run_path / "mcp-gateway.pid"
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    logging.getLogger("emh.mcp").info(
        "EMH MCP Gateway listening on loopback port=%d pid=%d mode=%s",
        args.port, os.getpid(), args.delegation_mode)
    import uvicorn
    try:
        # A genuine pythonw.exe has no stdout/stderr handles.  Uvicorn's
        # default logging config targets those handles and exits during
        # startup, so the resident process uses the file logger configured
        # above exclusively.
        uvicorn.run(app, host=args.host, port=args.port, log_config=None,
                    log_level="warning", access_log=False)
    finally:
        try:
            if pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
