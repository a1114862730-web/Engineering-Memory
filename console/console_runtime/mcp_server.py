"""Independent loopback-only Streamable HTTP MCP server for EMH."""
import argparse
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

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .bootstrap import restore_engineering_context
from .gateway_contracts import DELEGATION_MODES
from .orchestrator import OrchestratorGateway
from .paths import ensure_run_dir, run_dir
from .security import loopback_only


DEFAULT_MCP_PORT = 8790
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024

_TOOL_CALL_LOGGER = logging.getLogger("emh.mcp")
_SAFE_RESULT_STATUS = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_RECEIPT_ID = re.compile(r"^EFR-[A-Z0-9-]{1,64}$")
_SAFE_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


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
                     host="127.0.0.1", port=DEFAULT_MCP_PORT):
    loopback_only(host)
    gateway = OrchestratorGateway(
        canonical_root_dir=canonical_root_dir, run_dir_path=run_dir_path,
        readmodel_dir_path=readmodel_dir_path, delegation_mode=delegation_mode)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:%d" % port, "localhost:%d" % port,
                       "[::1]:%d" % port],
        allowed_origins=["http://127.0.0.1:%d" % port,
                         "http://localhost:%d" % port])
    mcp = FastMCP(
        "EMH Engineering Orchestrator Gateway",
        instructions=(
            "At the start of an engineering project task, use emh_project_discover "
            "when project_id is unknown, then prefer emh_bootstrap with the resolved "
            "project_id to restore project context. This is guidance, "
            "not forced execution. Use EMH for historical WHY, "
            "evidence verification, decision reconstruction, or controlled memory work. "
            "Before any write, call emh_write_contract. Submit completed, blocked, "
            "failed, or friction-bearing engineering work through the versioned "
            "engineering receipt tool; direct Candidate work is an authorized exception. "
            "Do not repeat recall when the current conversation already has a current pack. "
            "The server fixes actor identity to WEB_CHATGPT and enforces canonical policy."),
        host=host, port=port, streamable_http_path="/mcp",
        json_response=True, stateless_http=True, transport_security=security)

    @mcp.tool(
        name="emh_bootstrap", structured_output=True,
        description=("Restore engineering project context through project context, "
                     "CURRENT_CONTEXT recall, and projection inspection. Requires an "
                     "explicit project_id and fails closed on any inconsistency."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_bootstrap(project_id: str | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_bootstrap",
            lambda: restore_engineering_context(gateway, project_id))

    @mcp.tool(
        name="emh_project_discover", structured_output=True,
        description=("Mechanically discover a project_id from working_dir or a known "
                     "query alias. Fails closed when neither uniquely resolves."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_project_discover(query: str | None = None,
                             working_dir: str | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_project_discover",
            lambda: gateway.project_discover(query=query, working_dir=working_dir))

    @mcp.tool(
        name="emh_project_context", structured_output=True,
        description="Load the current project's GLOBAL + ACTIVE room context and CLOSED catalog.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_project_context(project_id: str | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_project_context", lambda: gateway.project_context(project_id))

    @mcp.tool(
        name="emh_recall", structured_output=True,
        description=("Scoped deterministic recall. Intents: CURRENT_CONTEXT, HISTORY, WHY, "
                     "DECISION, INCIDENT, EVIDENCE, PROVENANCE, TIMELINE."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_recall(query: str, project_id: str | None = None,
                   intent: str = "CURRENT_CONTEXT", budget: int = 8000,
                   include_history: bool = False,
                   include_provenance: bool = False,
                   closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_recall",
            lambda: gateway.recall(
                query=query, project_id=project_id, intent=intent, budget=budget,
                include_history=include_history, include_provenance=include_provenance,
                closed_room_ids=closed_room_ids))

    @mcp.tool(
        name="emh_explain", structured_output=True,
        description="Bounded explicit WHY traversal with evidence-chain gaps reported, never inferred.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_explain(query: str, project_id: str | None = None,
                    budget: int = 8000,
                    closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_explain",
            lambda: gateway.explain(
                query=query, project_id=project_id, budget=budget,
                closed_room_ids=closed_room_ids))

    @mcp.tool(
        name="emh_write_contract", structured_output=True,
        description=("Read this first before any EMH write. Returns the machine-readable "
                     "Receipt-first route, exact memory_work actions and request fields, "
                     "lifecycle, examples, and human approval boundaries. Read-only; "
                     "requires no project or chat context."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_write_contract() -> dict[str, Any]:
        return _observe_tool_call(
            "emh_write_contract", lambda: gateway.write_contract())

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
    def emh_memory_work(action: str, request: dict) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_memory_work",
            lambda: gateway.memory_work(action=action, request=request))

    @mcp.tool(
        name="emh_submit_engineering_receipt", structured_output=True,
        description=("Primary write entry for completed, blocked, failed, or friction-bearing "
                      "engineering work. Call emh_write_contract first, then submit "
                      "EMH_ENGINEERING_FACT_RECEIPT_V1 through the shared Receipt Gateway. "
                      "This MCP transport requires actor WEB_CHATGPT and actor_role "
                      "ORCHESTRATOR; mismatches fail with ACTOR_IDENTITY_CONFLICT. "
                      "A routine machine-contract-complete record is promoted through the "
                      "existing digest-bound WriteLoop/Pipeline as EMH_MACHINE_CONTRACT; "
                      "MANUAL mode retains the review boundary."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_submit_engineering_receipt(receipt: dict) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_submit_engineering_receipt",
            lambda: gateway.submit_engineering_receipt(receipt, transport="MCP"))

    @mcp.tool(
        name="emh_relation_work", structured_output=True,
        description=("Prepare, inspect, reject or commit an explicit canonical Relation. "
                     "SUPERSEDES direction is new-to-old. High-impact commit requires the "
                     "operation-bound one-shot confirmation issued locally by `emh relation "
                     "confirm-local`; public confirm fields cannot issue it."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    def emh_relation_work(action: str, request: dict) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_relation_work",
            lambda: gateway.relation_work(action=action, request=request))

    @mcp.tool(
        name="emh_inspect", structured_output=True,
        description=("Inspect sanitized candidates, exact receipt-to-candidate bindings, "
                     "relations, authority, audit, failures, projection or policy."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_inspect(kind: str, project_id: str | None = None, limit: int = 50,
                    identifier: str | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_inspect",
            lambda: gateway.inspect(
                kind=kind, project_id=project_id, limit=limit,
                identifier=identifier))

    @mcp.tool(
        name="emh_health", structured_output=True,
        description="Read canonical/projection/FTS/read-model and controlled workflow health.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_health(project_id: str | None = None) -> dict[str, Any]:
        return _observe_tool_call(
            "emh_health", lambda: gateway.health(project_id))

    return mcp, gateway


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
    mcp, _gateway = build_mcp_server(
        canonical_root_dir=args.canonical_root, run_dir_path=args.run_dir,
        readmodel_dir_path=args.readmodel_dir,
        delegation_mode=args.delegation_mode, host=args.host, port=args.port)
    app = RequestSizeLimitMiddleware(mcp.streamable_http_app())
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
