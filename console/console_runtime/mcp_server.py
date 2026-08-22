"""Independent loopback-only Streamable HTTP MCP server for EMH."""
import argparse
import logging
import os
import site
import sys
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

from .gateway_contracts import DELEGATION_MODES
from .orchestrator import OrchestratorGateway
from .paths import ensure_run_dir, run_dir
from .security import loopback_only


DEFAULT_MCP_PORT = 8790
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024

_BOOTSTRAP_READY = "ENGINEERING_CONTEXT_READY"
_BOOTSTRAP_NOT_READY = "ENGINEERING_CONTEXT_NOT_READY"
_BOOTSTRAP_INCLUDED_BUCKETS = (
    "memories", "decisions", "incidents", "constraints",
)


def _bootstrap_not_ready(*, project_id=None, failed_step, reason, error=None,
                         responses=()):
    revisions = sorted({
        item.get("canonical_revision")
        for item in responses
        if isinstance(item, dict) and item.get("canonical_revision") is not None
    })
    warnings = []
    for item in responses:
        if isinstance(item, dict):
            warnings.extend(item.get("warnings") or [])
    return {
        "status": _BOOTSTRAP_NOT_READY,
        "reason": reason,
        "project_id": project_id,
        "project": ({"project_id": project_id} if project_id else {}),
        "current_context": [],
        "active_constraints": [],
        "latest_decision": None,
        "canonical_revision": None,
        "observed_canonical_revisions": revisions,
        "failed_step": failed_step,
        "error": error or reason,
        "evidence_gaps": [reason],
        "warnings": list(dict.fromkeys(warnings)),
    }


def _bootstrap_response_error(body):
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return "MALFORMED_TOOL_RESPONSE"
    code = result.get("error_code")
    message = result.get("message")
    if code and message:
        return "%s: %s" % (code, message)
    return str(code or message or "TOOL_NOT_READY")


def _bootstrap_latest_decision(decisions, evidence_gaps):
    if not decisions:
        evidence_gaps.append("LATEST_DECISION_MISSING")
        return None
    comparable = []
    for decision in decisions:
        temporal = decision.get("temporal") or {}
        decided_at = temporal.get("decided_at")
        if not isinstance(decided_at, str) or not decided_at.strip():
            evidence_gaps.append("LATEST_DECISION_TIME_INCOMPLETE")
            return None
        comparable.append((decided_at, decision))
    latest_time = max(item[0] for item in comparable)
    latest = [item[1] for item in comparable if item[0] == latest_time]
    if len(latest) != 1:
        evidence_gaps.append("LATEST_DECISION_NOT_UNIQUE")
        return None
    return latest[0]


def _bootstrap_ready_response(project_context, recall, projection):
    included = recall["result"]["included"]
    current_context = []
    seen = set()
    for bucket in _BOOTSTRAP_INCLUDED_BUCKETS:
        for item in included[bucket]:
            entity_id = item.get("entity_id")
            identity = entity_id or (bucket, len(current_context))
            if identity in seen:
                continue
            seen.add(identity)
            current_context.append(item)

    active_constraints = list(included["constraints"])
    evidence_gaps = []
    warnings = []
    if not current_context:
        evidence_gaps.append("CURRENT_CONTEXT_EMPTY")
    if not active_constraints:
        evidence_gaps.append("ACTIVE_CONSTRAINTS_EMPTY")

    decisions = list(included["decisions"])
    latest_decision = _bootstrap_latest_decision(decisions, evidence_gaps)
    for item in current_context:
        if item.get("entity_type") == "MEMORY" \
                and item.get("freshness_status") is None:
            evidence_gaps.append(
                "FRESHNESS_UNKNOWN:%s" % (item.get("entity_id") or "UNKNOWN"))

    excluded = recall["result"].get("excluded") or {}
    for key in sorted(excluded):
        count = len(excluded[key] or [])
        if count:
            evidence_gaps.append("RECALL_EXCLUDED_%s:%d" % (key.upper(), count))
            warnings.append("Recall excluded %d %s item(s)." % (count, key))
    for body in (project_context, recall, projection):
        warnings.extend(body.get("warnings") or [])

    project = dict(project_context["project"])
    project["active_project_room_id"] = project_context["scope"].get(
        "active_project_room_id")
    return {
        "status": _BOOTSTRAP_READY,
        "project": project,
        "current_context": current_context,
        "active_constraints": active_constraints,
        "latest_decision": latest_decision,
        "canonical_revision": project_context["canonical_revision"],
        "evidence_gaps": list(dict.fromkeys(evidence_gaps)),
        "warnings": list(dict.fromkeys(warnings)),
    }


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
            "At the start of an engineering project task, prefer emh_bootstrap with "
            "an explicit project_id to restore project context. This is guidance, "
            "not forced execution. Use EMH for historical WHY, "
            "evidence verification, decision reconstruction, or controlled memory work. "
            "Submit completed or blocked engineering work through the versioned "
            "engineering receipt tool. "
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
        if not isinstance(project_id, str) or not project_id.strip():
            return _bootstrap_not_ready(
                failed_step="emh_project_context", reason="PROJECT_ID_REQUIRED")
        project_id = project_id.strip()
        try:
            project_context = gateway.project_context(project_id)
        except Exception:
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_project_context",
                reason="PROJECT_CONTEXT_NOT_READY")
        if (not isinstance(project_context, dict)
                or project_context.get("status") != "OK"):
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_project_context",
                reason="PROJECT_CONTEXT_NOT_READY",
                error=_bootstrap_response_error(project_context),
                responses=(project_context,))

        try:
            recall = gateway.recall(
                query="恢复当前工程状态", project_id=project_id,
                intent="CURRENT_CONTEXT", include_history=False,
                include_provenance=True)
        except Exception:
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_recall",
                reason="RECALL_NOT_READY", responses=(project_context,))
        if not isinstance(recall, dict) or recall.get("status") != "OK":
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_recall",
                reason="RECALL_NOT_READY", error=_bootstrap_response_error(recall),
                responses=(project_context, recall))

        try:
            projection = gateway.inspect(kind="projection", project_id=project_id)
        except Exception:
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_inspect",
                reason="PROJECTION_NOT_READY",
                responses=(project_context, recall))
        if not isinstance(projection, dict) or projection.get("status") != "OK":
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_inspect",
                reason="PROJECTION_NOT_READY",
                error=_bootstrap_response_error(projection),
                responses=(project_context, recall, projection))

        responses = (project_context, recall, projection)
        projects = [item.get("project") for item in responses]
        observed_project_ids = {
            item.get("project_id") for item in projects if isinstance(item, dict)
        }
        recall_result = recall.get("result")
        recall_project = recall_result.get("project") \
            if isinstance(recall_result, dict) else None
        recall_project_id = recall_project.get("project_id") \
            if isinstance(recall_project, dict) else None
        if (any(not isinstance(item, dict) for item in projects)
                or observed_project_ids != {project_id}
                or recall_project_id != project_id):
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="project_consistency",
                reason="PROJECT_ID_MISMATCH", responses=responses)

        revisions = [item.get("canonical_revision") for item in responses]
        projection_result = projection.get("result") or {}
        projection_canonical = projection_result.get("canonical") \
            if isinstance(projection_result, dict) else None
        projection_revision = projection_canonical.get("revision") \
            if isinstance(projection_canonical, dict) else None
        projection_read_model = projection_result.get("read_model") \
            if isinstance(projection_result, dict) else None
        if (any(revision is None for revision in revisions)
                or len(set(revisions)) != 1
                or projection_revision != revisions[0]):
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="revision_consistency",
                reason="CANONICAL_REVISION_MISMATCH", responses=responses)

        if (not isinstance(projection_result, dict)
                or projection_result.get("sqlite") != "CURRENT_AT_CHECKPOINT"
                or projection_result.get("fts") != "CURRENT_AT_PROJECTION"
                or not isinstance(projection_read_model, dict)
                or projection_read_model.get("status") != "OK"):
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_inspect",
                reason="PROJECTION_NOT_READY", responses=responses)

        included = recall_result.get("included") \
            if isinstance(recall_result, dict) else None
        if (not isinstance(recall_result, dict)
                or recall_result.get("intent") != "CURRENT_CONTEXT"
                or not isinstance(project_context.get("scope"), dict)
                or not isinstance(included, dict)
                or any(not isinstance(included.get(bucket), list)
                       for bucket in _BOOTSTRAP_INCLUDED_BUCKETS)
                or any(not isinstance(item, dict)
                       for bucket in _BOOTSTRAP_INCLUDED_BUCKETS
                       for item in (included.get(bucket) or []))):
            return _bootstrap_not_ready(
                project_id=project_id, failed_step="emh_recall",
                reason="RECALL_RESULT_UNUSABLE", responses=responses)

        return _bootstrap_ready_response(project_context, recall, projection)

    @mcp.tool(
        name="emh_project_context", structured_output=True,
        description="Load the current project's GLOBAL + ACTIVE room context and CLOSED catalog.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_project_context(project_id: str | None = None) -> dict[str, Any]:
        return gateway.project_context(project_id)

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
        return gateway.recall(
            query=query, project_id=project_id, intent=intent, budget=budget,
            include_history=include_history, include_provenance=include_provenance,
            closed_room_ids=closed_room_ids)

    @mcp.tool(
        name="emh_explain", structured_output=True,
        description="Bounded explicit WHY traversal with evidence-chain gaps reported, never inferred.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_explain(query: str, project_id: str | None = None,
                    budget: int = 8000,
                    closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return gateway.explain(query=query, project_id=project_id, budget=budget,
                               closed_room_ids=closed_room_ids)

    @mcp.tool(
        name="emh_memory_work", structured_output=True,
        description=("Create, inspect, revise, attach evidence, reject, prepare or approve a "
                     "memory candidate through the existing controlled WriteLoop."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    def emh_memory_work(action: str, request: dict) -> dict[str, Any]:
        return gateway.memory_work(action=action, request=request)

    @mcp.tool(
        name="emh_submit_engineering_receipt", structured_output=True,
        description=("Submit EMH_ENGINEERING_FACT_RECEIPT_V1 through the shared "
                     "Receipt Gateway. Submission prepares a review-bound Candidate; "
                     "it never auto-approves or directly writes the Journal."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_submit_engineering_receipt(receipt: dict) -> dict[str, Any]:
        return gateway.submit_engineering_receipt(receipt, transport="MCP")

    @mcp.tool(
        name="emh_relation_work", structured_output=True,
        description=("Prepare, inspect, reject or commit an explicit canonical Relation. "
                     "SUPERSEDES direction is new-to-old and high impact requires confirmation."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    def emh_relation_work(action: str, request: dict) -> dict[str, Any]:
        return gateway.relation_work(action=action, request=request)

    @mcp.tool(
        name="emh_inspect", structured_output=True,
        description=("Inspect sanitized candidates, relations, authority, audit, failures, "
                     "projection or policy."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_inspect(kind: str, project_id: str | None = None, limit: int = 50,
                    identifier: str | None = None) -> dict[str, Any]:
        return gateway.inspect(kind=kind, project_id=project_id, limit=limit,
                               identifier=identifier)

    @mcp.tool(
        name="emh_health", structured_output=True,
        description="Read canonical/projection/FTS/read-model and controlled workflow health.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    def emh_health(project_id: str | None = None) -> dict[str, Any]:
        return gateway.health(project_id)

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
