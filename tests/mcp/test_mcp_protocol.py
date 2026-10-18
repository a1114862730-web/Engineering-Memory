import anyio
import asyncio
from contextlib import asynccontextmanager
import httpx
from mcp.shared._httpx_utils import MCP_DEFAULT_TIMEOUT, MCP_DEFAULT_SSE_READ_TIMEOUT
import json
import logging
import pytest
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import uvicorn

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp.exceptions import ToolError

import console_runtime.mcp_server as mcp_server_module
import emh as emh_cli
from console_runtime.mcp_server import (
    MAX_HTTP_BODY_BYTES,
    RequestSizeLimitMiddleware,
    build_mcp_server,
    measure_actual_mcp_call_tool_result_chars,
)
from console_runtime.canonical import CanonicalSession
from console_runtime.receipt_schema import normalize_receipt


EXPECTED_TOOLS = {
    "emh_actor_context",
    "emh_bootstrap",
    "emh_project_discover",
    "emh_project_context",
    "emh_recall",
    "emh_explain",
    "emh_write_contract",
    "emh_memory_work",
    "emh_submit_engineering_receipt",
    "emh_relation_work",
    "emh_inspect",
    "emh_health",
}

BOOTSTRAP_STATUSES = {
    "ENGINEERING_CONTEXT_READY",
    "ENGINEERING_CONTEXT_NOT_READY",
}

EXPECTED_CRITICAL_INPUT_SCHEMAS = {
    "emh_bootstrap": {
        "properties": {
            "project_id": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "title": "Project Id",
            },
        },
        "title": "emh_bootstrapArguments",
        "type": "object",
    },
    "emh_submit_engineering_receipt": {
        "properties": {
            "receipt": {
                "additionalProperties": True,
                "title": "Receipt",
                "type": "object",
            },
            "status_only": {
                "default": False,
                "title": "Status Only",
                "type": "boolean",
            },
        },
        "required": ["receipt"],
        "title": "emh_submit_engineering_receiptArguments",
        "type": "object",
    },
}

_CORRELATION_PATTERN = re.compile(r"correlation_id=([0-9a-f]{32})")

READ_ONLY_TOOL_CALLS = {
    "emh_actor_context": {},
    "emh_bootstrap": {"project_id": "project:sandbox-alpha"},
    "emh_project_discover": {"query": "sandbox alpha"},
    "emh_project_context": {"project_id": "project:sandbox-alpha"},
    "emh_recall": {
        "query": "sandbox alpha",
        "project_id": "project:sandbox-alpha",
        "intent": "CURRENT_CONTEXT",
    },
    "emh_explain": {
        "query": "retry budget",
        "project_id": "project:sandbox-alpha",
    },
    "emh_write_contract": {},
    "emh_memory_work": {
        "action": "list",
        "request": {"project_id": "project:sandbox-alpha",
                    "actor": {"actor_id": "SPOOFED"}},
    },
    "emh_submit_engineering_receipt": {"receipt": {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-MCP-PROTOCOL",
        "task_id": "TASK-READINESS",
        "actor": "WEB_CHATGPT",
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {}},
        "facts": [{"fact": "MCP receipt protocol is reachable"}],
        "decisions": [], "friction": [], "verification": [],
        "unresolved": [], "next_actions": [], "constraints": [],
        "evidence": [], "git": {"before": None, "after": None},
    }},
    "emh_relation_work": {
        "action": "list",
        "request": {"project_id": "project:sandbox-alpha"},
    },
    "emh_inspect": {
        "kind": "authority", "project_id": "project:sandbox-alpha",
    },
    "emh_health": {"project_id": "project:sandbox-alpha"},
}

WEB_CREDENTIAL = "web-chatgpt-test-token-0001"
CLAUDE_CREDENTIAL = "claude-mcp-test-token-0001"
CURSOR_CREDENTIAL = "cursor-mcp-test-token-0001"
UNBOUND_CREDENTIAL = "unbound-mcp-test-token-0001"


def producer_receipt_input(task_id, *, facts=None):
    return {
        "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-MCP-PRODUCER",
        "task_id": task_id,
        "executor": {"actor": "CODEX", "actor_role": "CONSTRUCTOR"},
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "PRODUCER_COMPILED"},
        },
        "facts": facts or [{"fact": "bounded Producer MCP acceptance"}],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": [],
        "constraints": [{"constraint": "NO_DIRECT_CANONICAL_WRITE"}],
        "evidence": [],
        "git_evidence_mode": "NOT_APPLICABLE",
    }


def _auth_headers(credential=WEB_CREDENTIAL):
    return {"Authorization": "Bearer " + credential}


@asynccontextmanager
async def _authenticated_streams(endpoint, credential=WEB_CREDENTIAL):
    async with httpx.AsyncClient(
            headers=_auth_headers(credential),
            timeout=httpx.Timeout(MCP_DEFAULT_TIMEOUT,
                                  read=MCP_DEFAULT_SSE_READ_TIMEOUT)) as http:
        async with streamable_http_client(
                endpoint, http_client=http) as streams:
            yield streams


def _assert_bootstrap_contract(body):
    assert isinstance(body, dict), "emh_bootstrap response must be an object"
    assert {
        "status", "project", "current_context", "active_constraints",
        "latest_decision", "canonical_revision", "evidence_gaps", "warnings",
    }.issubset(body), "emh_bootstrap response schema is incomplete"
    assert body["status"] in BOOTSTRAP_STATUSES, \
        "emh_bootstrap returned an unknown status"
    assert isinstance(body["project"], dict), \
        "emh_bootstrap project must be an object"
    assert body["project"].get("project_id") == "project:sandbox-alpha", \
        "emh_bootstrap returned the wrong project"
    assert isinstance(body["current_context"], dict), \
        "emh_bootstrap current_context must be an object"
    assert {
        "memories", "decisions", "incidents", "constraints", "projection",
    } == set(body["current_context"]), \
        "emh_bootstrap current_context buckets are incomplete"
    projection = body["current_context"]["projection"]
    assert projection["projection_version"] == \
        "EMH_CURRENT_CONTEXT_PROJECTION_V1"
    for field in ("active_goal", "current_phase", "latest_decision",
                  "next_action", "blockers"):
        assert {"value", "status", "source", "reason"} == \
            set(projection[field]), field
        assert projection[field]["status"] in (
            "AVAILABLE", "SUPERSEDED", "INVALID", "EVIDENCE_GAP")
    assert isinstance(body["active_constraints"], list), \
        "emh_bootstrap active_constraints must be a list"
    assert isinstance(body["evidence_gaps"], list), \
        "emh_bootstrap evidence_gaps must be a list"
    assert isinstance(body["warnings"], list), \
        "emh_bootstrap warnings must be a list"

    if body["status"] == "ENGINEERING_CONTEXT_READY":
        assert isinstance(body["canonical_revision"], str) \
            and body["canonical_revision"].startswith("journal:"), \
            "ready emh_bootstrap response must bind a journal revision"
        return

    assert {
        "reason", "project_id", "observed_canonical_revisions",
        "failed_step", "error",
    }.issubset(body), "not-ready emh_bootstrap response schema is incomplete"
    assert body["project_id"] == "project:sandbox-alpha", \
        "not-ready emh_bootstrap response returned the wrong project_id"
    assert body["canonical_revision"] is None, \
        "not-ready emh_bootstrap response must not claim a canonical revision"
    assert isinstance(body["observed_canonical_revisions"], list), \
        "not-ready emh_bootstrap observed revisions must be a list"
    assert isinstance(body["reason"], str) and body["reason"], \
        "not-ready emh_bootstrap response must explain the reason"
    assert isinstance(body["failed_step"], str) and body["failed_step"], \
        "not-ready emh_bootstrap response must identify the failed step"
    assert isinstance(body["error"], str) and body["error"], \
        "not-ready emh_bootstrap response must include a sanitized error"
    assert body["reason"] in body["evidence_gaps"], \
        "not-ready emh_bootstrap reason must be recorded as an evidence gap"


def _server(gateway_world, port=8790):
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
        host="127.0.0.1", port=port,
    )
    for actor_id, credential in (
            ("WEB_CHATGPT", WEB_CREDENTIAL),
            ("CLAUDE_TEST", CLAUDE_CREDENTIAL),
            ("CURSOR_TEST", CURSOR_CREDENTIAL)):
        gateway.actors.register(actor_id, credential=credential)
        gateway.bind_actor_project(actor_id, "project:sandbox-alpha")
    return mcp, gateway


def test_fastmcp_registers_exact_tool_contract(gateway_world):
    mcp, _gateway = _server(gateway_world)

    async def run():
        tools = await mcp.list_tools()
        actual_tools = {tool.name for tool in tools}
        assert actual_tools == EXPECTED_TOOLS, \
            "FastMCP registered tool surface differs from the formal contract"
        actual_schemas = {
            tool.name: tool.inputSchema for tool in tools
            if tool.name in EXPECTED_CRITICAL_INPUT_SCHEMAS
        }
        assert actual_schemas == EXPECTED_CRITICAL_INPUT_SCHEMAS, \
            "MCP observability changed a critical FastMCP input schema"
        discovery = next(tool for tool in tools
                         if tool.name == "emh_project_discover")
        assert discovery.annotations.readOnlyHint is True
        assert discovery.annotations.idempotentHint is True
        assert discovery.annotations.openWorldHint is False

    anyio.run(run)


def test_inspect_and_write_contract_schemas_expose_closed_enums(gateway_world):
    mcp, _gateway = _server(gateway_world)

    async def run():
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        inspect_enum = tools["emh_inspect"].inputSchema[
            "properties"]["kind"]["enum"]
        section = tools["emh_write_contract"].inputSchema[
            "properties"]["section"]
        assert set(inspect_enum) == {
            "candidates", "receipt_candidate", "relation_operations",
            "relations", "audit", "authority", "goal_current",
            "goal_history", "goal_evidence", "failures", "projection",
            "policy", "handoff_snapshots", "exact_lookup",
        }
        assert set(section["enum"]) == {
            "FULL", "INDEX", "ONBOARDING", "RECEIPT_FIRST",
            "RECEIPT_PRODUCER", "GIT", "CANDIDATE", "RELATION",
            "SECURITY",
        }
        assert section["default"] == "INDEX"
        assert len(tools) == 12

    anyio.run(run)


def test_same_mcp_tool_dispatches_producer_and_keeps_exact_tool_count(
        gateway_world):
    mcp, _gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        ambiguous = await session.call_tool(
                            "emh_submit_engineering_receipt", {"receipt": {
                                "receipt_version":
                                    "EMH_ENGINEERING_FACT_RECEIPT_V1",
                                "producer_input_version":
                                    "EMH_RECEIPT_PRODUCER_INPUT_V1",
                            }})
                        accepted = await session.call_tool(
                            "emh_submit_engineering_receipt", {"receipt":
                                producer_receipt_input("MCP-PRODUCER-ACCEPT")})
                        return tools, ambiguous.structuredContent, \
                            accepted.structuredContent

    tools, ambiguous, accepted = anyio.run(run)
    assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS
    assert len(tools.tools) == 12
    assert ambiguous["producer_status"] == "PRODUCER_REJECTED"
    assert ambiguous["reason_code"] == "AMBIGUOUS_INPUT_DISCRIMINATOR"
    assert ambiguous["candidate_id"] is None
    assert accepted["ingestion_status"] == "ACCEPTED"
    assert accepted["executor_actor"] == {
        "actor": "CODEX", "actor_role": "CONSTRUCTOR"}
    assert accepted["transport_actor"] == {
        "actor_id": "WEB_CHATGPT", "role": "MCP_CLIENT"}


def test_full_and_producer_routes_share_secret_scanner_with_zero_candidate(
        gateway_world):
    mcp, gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)
    revision = gateway.project_context(
        "project:sandbox-alpha")["canonical_revision"]
    synthetic_secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
    safe_block_fixture = [{"credential": synthetic_secret}]
    full = {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-MCP-PRODUCER",
        "task_id": "MCP-FULL-SECRET-BLOCK",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": revision, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {}},
        "facts": safe_block_fixture,
        "decisions": [], "friction": [], "verification": [],
        "unresolved": [], "next_actions": [], "constraints": [],
        "evidence": [], "git": {"before": None, "after": None},
    }
    candidate_count = len(gateway.write_loop.store.all())

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        full_result = await session.call_tool(
                            "emh_submit_engineering_receipt", {"receipt": full})
                        producer_result = await session.call_tool(
                            "emh_submit_engineering_receipt", {"receipt":
                                producer_receipt_input(
                                    "MCP-PRODUCER-SECRET-BLOCK",
                                    facts=safe_block_fixture)})
                        return full_result.structuredContent, \
                            producer_result.structuredContent

    full_result, producer_result = anyio.run(run)
    for body in (full_result, producer_result):
        assert body["ingestion_status"] == "REJECTED"
        assert body["reason_code"] == "SECRET_BLOCKED"
        assert body["candidate_id"] is None
        assert body["canonical_effect"] == "NONE"
        assert set(body["diagnostic"]) == {"field_path", "rule_id"}
        assert synthetic_secret not in json.dumps(body)
    assert producer_result["producer_status"] == "PRODUCER_REJECTED"
    assert producer_result["producer_stage"] == "PRE_INTAKE_VALIDATION"
    assert len(gateway.write_loop.store.all()) == candidate_count


def test_machine_discovery_locator_and_cli_are_path_independent(
        tmp_path, monkeypatch, capsys):
    locator = tmp_path / "user-config" / "emh" / "locator.json"
    relocated_cli = tmp_path / "relocated-install" / "console" / "emh.py"
    monkeypatch.setenv("EMH_DISCOVERY_LOCATOR", str(locator))

    published = mcp_server_module.publish_discovery_locator(
        host="127.0.0.1", port=9988, cli_entry=relocated_cli)
    assert locator.is_file()
    assert published["installed"] is True
    assert published["protocol"] == "MCP_STREAMABLE_HTTP"
    assert published["gateway"] == "http://127.0.0.1:9988/mcp"
    assert published["cli_entry"] == str(relocated_cli.resolve())
    assert published["project_id_required"] is False
    assert published["project_membership_embedded"] is False
    assert published["secret_material"] is False

    assert emh_cli.main(["discover", "--json"]) == 0
    cli_result = json.loads(capsys.readouterr().out)
    assert cli_result == published
    assert "project:" not in json.dumps(cli_result)
    assert "credential" not in json.dumps(cli_result).casefold()
    assert "token" not in json.dumps(cli_result).casefold()

    tampered = dict(published)
    tampered["credential"] = "sk-never-echo-this-value-123456"
    locator.write_text(json.dumps(tampered), encoding="utf-8")
    filtered = mcp_server_module.read_discovery_locator()
    assert "credential" not in filtered
    assert "sk-never-echo" not in json.dumps(filtered)

    fallback = mcp_server_module.discovery_locator_path(
        environ={}, home_dir=tmp_path / "another-home")
    assert fallback == tmp_path / "another-home" / ".config" / "emh" / \
        "locator.json"


def test_project_resolution_priority_longest_match_and_fail_closed(
        gateway_world, tmp_path):
    _mcp, gateway = _server(gateway_world)
    parent = tmp_path / "workspace"
    nested = parent / "nested-project"
    nested.mkdir(parents=True)
    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {
            "project:sandbox-alpha": {
                "title": "Sandbox Alpha", "directories": [str(parent)]},
            "project:quant-research-workbench": {
                "title": "Quant", "directories": [str(nested)]},
        },
    }
    (gateway_world["run_dir"] / "project-registry.json").write_text(
        json.dumps(registry), encoding="utf-8")

    explicit = gateway.project_discover(project_id="project:sandbox-alpha")
    workspace = gateway.project_discover(working_dir=str(parent / "src"))
    alias = gateway.project_discover(query="sandbox alpha")
    ambiguous = gateway.project_discover(query="sandbox alpha quant")
    conflict = gateway.project_discover(
        project_id="project:sandbox-alpha",
        working_dir=str(nested / "src"))
    unknown = gateway.project_discover(query="unmapped natural language")

    assert explicit["result"]["resolution_status"] == "RESOLVED"
    assert explicit["result"]["resolution_method"] == "explicit_project_id"
    assert workspace["result"]["resolution_status"] == "RESOLVED"
    assert workspace["result"]["resolved_project_id"] \
        == "project:sandbox-alpha"
    assert workspace["result"]["resolution_method"] == "project_registry"
    assert workspace["result"]["workspace_match_policy"] == "LONGEST"
    assert alias["result"]["resolution_status"] == "RESOLVED"
    assert alias["result"]["resolution_method"] == "query_alias"
    assert ambiguous["result"]["resolution_status"] == "AMBIGUOUS"
    assert conflict["result"]["resolution_status"] == "CONFLICT"
    assert unknown["result"]["resolution_status"] == "NOT_FOUND"
    assert any(item["project_id"] == "project:quant-research-workbench"
               for item in unknown["result"]["known_projects"])

    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        longest = gateway._resolve_workspace_project(
            str(nested / "src"), canon, gateway._known_projects(canon))
    assert longest["project_id"] == "project:quant-research-workbench"
    assert longest["method"] == "project_registry"


def test_mcp_tool_call_logs_pair_and_isolate_correlation_ids(
        gateway_world, monkeypatch, caplog):
    mcp, _gateway = _server(gateway_world)
    monkeypatch.setattr(
        mcp_server_module, "restore_engineering_context",
        lambda gateway, project_id: {"status": "ENGINEERING_CONTEXT_READY"})
    caplog.set_level(logging.INFO, logger="emh.mcp")

    async def run():
        for _ in range(2):
            await mcp._tool_manager.call_tool(
                "emh_write_contract", {})

    anyio.run(run)
    messages = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("MCP_TOOL_CALL")]
    starts = [message for message in messages if "phase=START" in message]
    ends = [message for message in messages if "phase=END" in message]
    assert len(starts) == len(ends) == 2
    start_ids = [_CORRELATION_PATTERN.search(message).group(1)
                 for message in starts]
    end_ids = [_CORRELATION_PATTERN.search(message).group(1)
               for message in ends]
    assert start_ids == end_ids
    assert start_ids[0] != start_ids[1]
    assert all("tool_name=emh_write_contract" in message for message in messages)
    assert all("result_status=OK" in message
               for message in ends)


def test_mcp_receipt_log_bridge_has_argument_zero_footprint(
        gateway_world, monkeypatch, caplog):
    mcp, gateway = _server(gateway_world)
    sentinel = "SUPER_SECRET_SENTINEL_DO_NOT_LOG_928374"

    def submit(receipt, *, transport, transport_actor=None):
        assert receipt["evidence_text"] == sentinel
        assert transport == "MCP"
        assert transport_actor == "WEB_CHATGPT"
        return {
            "transport_status": "OK",
            "ingestion_status": "ACCEPTED",
            "receipt_id": "EFR-TEST-123",
        }

    monkeypatch.setattr(gateway, "submit_engineering_receipt", submit)
    caplog.set_level(logging.INFO, logger="emh.mcp")

    async def run():
        base_app = mcp.streamable_http_app()
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=RequestSizeLimitMiddleware(base_app))
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        await session.call_tool(
                            "emh_submit_engineering_receipt",
                            {"receipt": {
                                "receipt_version":
                                    "EMH_ENGINEERING_FACT_RECEIPT_V1",
                                "evidence_text": sentinel,
                            }})

    anyio.run(run)
    captured = caplog.text
    assert "phase=START" in captured
    assert "phase=END" in captured
    assert "tool_name=emh_submit_engineering_receipt" in captured
    assert "result_status=ACCEPTED" in captured
    assert "receipt_id=EFR-TEST-123" in captured
    assert sentinel not in captured


def test_mcp_tool_error_log_omits_exception_message(
        gateway_world, monkeypatch, caplog):
    mcp, _gateway = _server(gateway_world)
    sentinel = "SUPER_SECRET_ERROR_MESSAGE_DO_NOT_LOG_482910"

    def fail(_self, _section="FULL"):
        raise ValueError(sentinel)

    monkeypatch.setattr(type(_gateway), "write_contract", fail)
    caplog.set_level(logging.INFO, logger="emh.mcp")

    async def run():
        with pytest.raises(ToolError):
            await mcp._tool_manager.call_tool(
                "emh_write_contract", {})

    anyio.run(run)
    messages = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("MCP_TOOL_CALL")]
    starts = [message for message in messages if "phase=START" in message]
    errors = [message for message in messages if "phase=ERROR" in message]
    assert len(starts) == len(errors) == 1
    assert _CORRELATION_PATTERN.search(starts[0]).group(1) == \
        _CORRELATION_PATTERN.search(errors[0]).group(1)
    assert "tool_name=emh_write_contract" in errors[0]
    assert "error_type=ValueError" in errors[0]
    assert sentinel not in caplog.text


def test_real_mcp_client_lists_and_calls_over_streamable_http(gateway_world):
    mcp, _gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        initialized = await session.initialize()
                        assert initialized.serverInfo.name \
                            == "EMH Engineering Orchestrator Gateway"
                        tools = await session.list_tools()
                        actual_tools = {tool.name for tool in tools.tools}
                        assert actual_tools == EXPECTED_TOOLS, \
                            "Streamable HTTP tool surface differs from the formal contract"
                        visibility = {}
                        for name in sorted(EXPECTED_TOOLS):
                            result = await session.call_tool(
                                name, READ_ONLY_TOOL_CALLS[name])
                            assert result.isError is False, name
                            visibility[name] = {
                                "structured_content_present": (
                                    result.structuredContent is not None),
                                "text_content_present": bool(result.content),
                            }
                            assert visibility[name] == {
                                "structured_content_present": True,
                                "text_content_present": True,
                            }, name
                            body = result.structuredContent
                            if name == "emh_bootstrap":
                                _assert_bootstrap_contract(body)
                                continue
                            if name == "emh_submit_engineering_receipt":
                                assert body["transport_status"] == "OK"
                                assert body["ingestion_status"] == "ACCEPTED"
                                assert body["canonical_effect"] \
                                    == "CANONICAL_COMMITTED"
                                assert body["approved_by"] \
                                    == "EMH_MACHINE_CONTRACT"
                                continue
                            if name == "emh_write_contract":
                                index = body["result"]
                                assert index["selected_section"] == "INDEX"
                                assert json.loads(result.content[0].text) == body
                                assert index["primary_receipt_route"]["tool"] == \
                                    "emh_submit_engineering_receipt"
                                assert index["primary_receipt_route"][
                                    "routine_boundary"][
                                        "per_record_human_confirmation_required"] \
                                    is False
                            assert body["status"] in ("OK", "EVIDENCE_GAP"), name
                            assert {
                                "status", "actor", "project", "scope",
                                "canonical_revision", "evidence", "result", "warnings",
                            }.issubset(body), name
                            expected_actor = {
                                "actor_id": "WEB_CHATGPT", "role": "MCP_CLIENT"}
                            assert body["actor"] == expected_actor
                        return visibility

    visibility = anyio.run(run)
    assert set(visibility) == EXPECTED_TOOLS


def test_mcp_multi_actor_auth_and_transport_executor_separation(gateway_world):
    mcp, gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)
    gateway.actors.register("UNBOUND_TEST", credential=UNBOUND_CREDENTIAL)

    def receipt(actor, actor_role, task_id):
        return {
            "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
            "project_id": "project:sandbox-alpha",
            "goal_id": "GOAL-MCP-ACTOR-BINDING",
            "task_id": task_id,
            "actor": actor,
            "actor_role": actor_role,
            "receipt_type": "CONSTRUCTION",
            "baseline": {"revision": None, "starting_state": {}},
            "outcome": {"result": "PASS", "resulting_state": {}},
            "facts": [{"fact": "authenticated transport differs from executor"}],
            "decisions": [], "friction": [], "verification": [],
            "unresolved": [], "next_actions": [], "constraints": [],
            "evidence": [], "git": {"before": None, "after": None},
        }

    async def run():
        async def call(credential, tool_name, arguments):
            transport = httpx.ASGITransport(app=app)
            headers = {} if credential is None else _auth_headers(credential)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790",
                    headers=headers) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(
                            streams[0], streams[1]) as session:
                        await session.initialize()
                        if tool_name is None:
                            return await session.list_tools()
                        return await session.call_tool(tool_name, arguments)

        async with base_app.router.lifespan_context(base_app):
            web_receipt = await call(
                WEB_CREDENTIAL, "emh_submit_engineering_receipt",
                {"receipt": receipt("CODEX", "CONSTRUCTOR", "CODEX-EXECUTOR")})
            claude = await call(
                CLAUDE_CREDENTIAL, "emh_actor_context", {})
            cursor = await call(
                CURSOR_CREDENTIAL, "emh_actor_context", {})
            plain_name = await call("WEB_CHATGPT", "emh_actor_context", {})
            unknown = await call(
                "unknown-credential-0001", "emh_actor_context", {})
            unauthenticated_tools = await call(None, None, {})
            missing = await call(None, "emh_actor_context", {})
            gateway.actors.set_enabled("CURSOR_TEST", False)
            disabled = await call(
                CURSOR_CREDENTIAL, "emh_actor_context", {})
            unbound_actor = await call(
                UNBOUND_CREDENTIAL, "emh_actor_context", {})
            unbound_discovery = await call(
                UNBOUND_CREDENTIAL, "emh_project_discover",
                {"project_id": "project:sandbox-alpha"})
            unbound_context = await call(
                UNBOUND_CREDENTIAL, "emh_project_context",
                {"project_id": "project:sandbox-alpha"})
            unknown_project = await call(
                CLAUDE_CREDENTIAL, "emh_project_context",
                {"project_id": "project:does-not-exist"})
        return tuple(item.structuredContent for item in (
            web_receipt, claude, cursor, plain_name, unknown, missing, disabled,
            unbound_actor, unbound_discovery, unbound_context,
            unknown_project)), unauthenticated_tools

    ((body, claude, cursor, plain_name, unknown, missing, disabled,
      unbound_actor, unbound_discovery, unbound_context, unknown_project),
     unauthenticated_tools) = anyio.run(run)
    assert body["ingestion_status"] == "ACCEPTED"
    assert body["transport_actor"] == {
        "actor_id": "WEB_CHATGPT", "role": "MCP_CLIENT"}
    assert body["executor_actor"] == {
        "actor": "CODEX", "actor_role": "CONSTRUCTOR"}
    candidate = gateway.write_loop.store.get(body["candidate_id"])
    assert candidate["evidence"]["source_ref"].startswith("agent-report://CODEX/")
    assert gateway.audit.recent()[-1]["actor"] == {
        "actor_id": "WEB_CHATGPT", "role": "MCP_CLIENT"}
    assert claude["actor"]["actor_id"] == "CLAUDE_TEST"
    assert claude["result"]["actor"]["registered"] is True
    assert claude["result"]["actor"]["onboarding_status"] == "ENABLED"
    assert claude["result"]["actor"]["actor_id"] == "CLAUDE_TEST"
    assert cursor["actor"]["actor_id"] == "CURSOR_TEST"
    assert plain_name["status"] == "ACTOR_CREDENTIAL_INVALID"
    assert unknown["status"] == "ACTOR_CREDENTIAL_INVALID"
    assert {tool.name for tool in unauthenticated_tools.tools} == EXPECTED_TOOLS
    assert missing["status"] == "ACTOR_CREDENTIAL_REQUIRED"
    assert disabled["status"] == "ACTOR_DISABLED"
    assert unbound_actor["result"]["project_bindings"] == []
    assert unbound_discovery["result"]["resolution_status"] == "RESOLVED"
    assert unbound_discovery["result"]["membership"] == "NOT_BOUND"
    assert unbound_context["status"] == "ACTOR_NOT_BOUND"
    assert unknown_project["status"] == "PROJECT_NOT_FOUND"
    for path in gateway_world["run_dir"].rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            for credential in (
                    WEB_CREDENTIAL, CLAUDE_CREDENTIAL, CURSOR_CREDENTIAL,
                    UNBOUND_CREDENTIAL):
                assert credential.encode("utf-8") not in raw


def test_mcp_secret_blocked_returns_zero_original_diagnostic(gateway_world):
    mcp, gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)
    canary = "sk-abcdefghijklmnopqrstuvwxyz123456"
    receipt = json.loads(json.dumps(
        READ_ONLY_TOOL_CALLS["emh_submit_engineering_receipt"]["receipt"]))
    receipt["task_id"] = "MCP-SECRET-DIAGNOSTIC"
    receipt["facts"] = [{"credential": canary}]

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(
                            streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool(
                            "emh_submit_engineering_receipt",
                            {"receipt": receipt})
                        return result.structuredContent

    body = anyio.run(run)
    assert body["ingestion_status"] == "REJECTED"
    assert body["reason_code"] == "SECRET_BLOCKED"
    assert body["diagnostic"]["field_path"].startswith("$")
    assert body["diagnostic"]["rule_id"].startswith(
        "HIGH_RISK_SECRET_PATTERNS[")
    serialized = json.dumps(body, ensure_ascii=False)
    assert canary not in serialized
    assert canary[3:20] not in serialized
    assert "credential" not in serialized.casefold()
    assert gateway.write_loop.store.all() == []


def test_http_body_host_origin_and_loopback_boundaries(gateway_world):
    mcp, _gateway = _server(gateway_world)
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(base_app)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790") as client:
                too_large = await client.post(
                    "/mcp", content=b"x" * (MAX_HTTP_BODY_BYTES + 1),
                    headers={"content-type": "application/json"})
                assert too_large.status_code == 413
                assert too_large.json() == {"error": "REQUEST_TOO_LARGE"}

                malformed = await client.post(
                    "/mcp", content=b"{not-json",
                    headers={"content-type": "application/json",
                             "accept": "application/json, text/event-stream"})
                assert malformed.status_code == 400

                bad_host = await client.get("/mcp", headers={"host": "evil.example"})
                assert bad_host.status_code in (403, 421)
                bad_origin = await client.get(
                    "/mcp", headers={"origin": "https://evil.example"})
                assert bad_origin.status_code in (403, 421)

    anyio.run(run)

    with pytest.raises(Exception):
        build_mcp_server(
            canonical_root_dir=str(gateway_world["canonical"]),
            run_dir_path=str(gateway_world["run_dir"]),
            readmodel_dir_path=str(gateway_world["readmodel_dir"]),
            host="0.0.0.0", port=8790)


@pytest.mark.parametrize("chunks", [[], [b"abc"], [b"ab", b"", b"cd"]],
                         ids=["empty", "single", "multiple"])
def test_receive_replay_waits_for_real_disconnect(chunks):
    async def run():
        messages = [
            {"type": "http.request", "body": chunk,
             "more_body": index < len(chunks) - 1}
            for index, chunk in enumerate(chunks)
        ] or [{"type": "http.request", "body": b"", "more_body": False}]
        upstream = asyncio.Queue()
        for message in messages:
            upstream.put_nowait(message)
        delegated, finished = asyncio.Event(), asyncio.Event()
        calls, observed = [], []
        disconnect = {"type": "http.disconnect"}

        async def receive():
            calls.append(True)
            if len(calls) > len(messages):
                delegated.set()
            return await upstream.get()

        async def app(scope, receive, send):
            for expected in messages:
                actual = await receive()
                assert actual is expected
                observed.append(actual)
            observed.append(await receive())
            finished.set()

        async def send(message):
            pytest.fail("receive-only app must not send a response")

        task = asyncio.create_task(RequestSizeLimitMiddleware(app)(
            {"type": "http", "headers": []}, receive, send))
        pending = asyncio.create_task(delegated.wait())
        try:
            await asyncio.wait({task, pending}, timeout=2,
                               return_when=asyncio.FIRST_COMPLETED)
            assert not finished.is_set(), (
                "upstream has no disconnect, but replay returned one")
            assert delegated.is_set(), "cache exhaustion must await original receive"
            assert not task.done()
            assert len(calls) == len(messages) + 1
            upstream.put_nowait(disconnect)
            await asyncio.wait_for(task, 2)
            assert observed == messages + [disconnect]
            assert observed[-1] is disconnect
        finally:
            for child in (task, pending):
                if not child.done():
                    child.cancel()
            await asyncio.gather(task, pending, return_exceptions=True)

    asyncio.run(run())


def test_receive_replay_preserves_cached_disconnect():
    async def run():
        disconnect = {"type": "http.disconnect"}
        calls = []

        async def receive():
            calls.append(True)
            assert len(calls) == 1
            return disconnect

        async def app(scope, replay, send):
            assert await replay() is disconnect

        await RequestSizeLimitMiddleware(app)(
            {"type": "http", "headers": []}, receive, None)
        assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("exception_type", [RuntimeError, asyncio.CancelledError])
def test_receive_replay_propagates_original_failure(exception_type):
    async def run():
        failure = exception_type("synthetic receive failure")
        calls = 0

        async def receive():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            raise failure

        async def app(scope, replay, send):
            await replay()
            await replay()

        with pytest.raises(exception_type) as caught:
            await RequestSizeLimitMiddleware(app)(
                {"type": "http", "headers": []}, receive, None)
        assert caught.value is failure
        assert calls == 2

    asyncio.run(run())


@pytest.mark.parametrize("scope_type", ["lifespan", "websocket"])
def test_receive_replay_non_http_passthrough(scope_type):
    async def run():
        scope, receive, send = {"type": scope_type}, object(), object()

        async def app(actual_scope, actual_receive, actual_send):
            assert (actual_scope, actual_receive, actual_send) == (scope, receive, send)
            return "passthrough"

        assert await RequestSizeLimitMiddleware(app)(scope, receive, send) == "passthrough"

    asyncio.run(run())


@pytest.mark.parametrize("length,chunks,status", [
    (b"5", [b"abcde"], 413), (b"invalid", [], 413),
    (None, [b"abc", b"de"], 413), (None, [b"ab", b"cd"], 204),
    (b"4", [b"abcd"], 204),
], ids=["declared_over", "invalid_length", "chunked_over", "chunked_limit", "declared_limit"])
def test_receive_replay_body_limits(length, chunks, status):
    async def run():
        messages = [{"type": "http.request", "body": chunk,
                     "more_body": index < len(chunks) - 1}
                    for index, chunk in enumerate(chunks)]
        pending, sent, consumed = list(messages), [], []

        async def receive():
            return pending.pop(0)

        async def send(message):
            sent.append(message)

        async def app(scope, replay, send):
            for message in messages:
                actual = await replay()
                assert actual is message
                consumed.append(actual)
            await send({"type": "http.response.start", "status": 204})
            await send({"type": "http.response.body", "body": b""})

        headers = [] if length is None else [(b"content-length", length)]
        await RequestSizeLimitMiddleware(app, max_bytes=4)(
            {"type": "http", "headers": headers}, receive, send)
        assert sent[0]["status"] == status
        assert sent[-1]["type"] == "http.response.body"
        assert not sent[-1].get("more_body", False)
        assert consumed == (messages if status == 204 else [])
        if status == 413:
            assert json.loads(sent[-1]["body"]) == {"error": "REQUEST_TOO_LARGE"}
        if length in (b"5", b"invalid"):
            assert pending == messages  # Reject declared excess before reading.

    asyncio.run(run())


def test_receive_lifecycle_loopback_official_assembly(gateway_world, tmp_path, caplog):
    """Real assembly and socket: request EOF stays open until transport closes."""
    asyncio.run(_receive_lifecycle_loopback(gateway_world, tmp_path, finite=False))
    assert "ASGI callable returned without completing response" not in caplog.text


def test_receive_lifecycle_loopback_finite_sse(tmp_path, caplog):
    """A connected finite stream must send completion and reach normal client EOF."""
    asyncio.run(_receive_lifecycle_loopback(None, tmp_path, finite=True))
    assert "ASGI callable returned without completing response" not in caplog.text


async def _receive_lifecycle_loopback(world, tmp_path, *, finite):
    from sse_starlette.sse import EventSourceResponse
    from starlette.applications import Starlette
    from starlette.routing import Route

    events, traces = [], []
    release = asyncio.Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    port = sock.getsockname()[1]
    assert port not in (8787, 8790)
    server = server_task = None

    def record(kind, **fields):
        events.append({"event": kind, **fields})

    async def finite_endpoint(request):
        async def source():
            yield {"data": "synthetic-first"}
            await release.wait()
            yield {"data": "synthetic-last"}
        return EventSourceResponse(source())

    try:
        if finite:
            app = RequestSizeLimitMiddleware(Starlette(routes=[Route("/mcp", finite_endpoint)]))
        else:
            app, gateway, _mcp = mcp_server_module.build_mcp_application(
                canonical_root_dir=str(world["canonical"]),
                run_dir_path=str(world["run_dir"]),
                readmodel_dir_path=str(world["readmodel_dir"]),
                delegation_mode="CONFIRM_ON_HIGH_IMPACT", host="127.0.0.1", port=port)
            gateway.actors.register("WEB_CHATGPT", credential=WEB_CREDENTIAL)
            gateway.bind_actor_project("WEB_CHATGPT", "project:sandbox-alpha")

        async def traced(scope, receive, send):
            if scope["type"] != "http":
                return await app(scope, receive, send)
            state = {"pending": asyncio.Event(), "returned": asyncio.Event(),
                     "disconnect": False, "complete": False, "calls": 0,
                     "rid": len(traces)}
            traces.append(state)

            async def observed_receive():
                state["calls"] += 1
                if state["calls"] > 1:
                    state["pending"].set()
                message = await receive()
                if message["type"] == "http.disconnect":
                    state["disconnect"] = True
                record("receive", rid=state["rid"], type=message["type"],
                       more_body=message.get("more_body"))
                return message

            async def observed_send(message):
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    state["complete"] = True
                record("send", rid=state["rid"], type=message["type"],
                       status=message.get("status"), more_body=message.get("more_body"))

            try:
                await app(scope, observed_receive, observed_send)
            finally:
                record("app_returned", rid=state["rid"], complete=state["complete"],
                       disconnect=state["disconnect"])
                state["returned"].set()

        server = uvicorn.Server(uvicorn.Config(
            traced, host="127.0.0.1", port=port, http="h11", log_config=None,
            access_log=False, timeout_graceful_shutdown=2))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        with anyio.fail_after(5):
            while not server.started:
                if server_task.done():
                    await server_task
                    pytest.fail("owned server exited before startup")
                await asyncio.sleep(0.01)
        headers = {"accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18", **_auth_headers()}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",
                                     trust_env=False, timeout=5, headers=headers) as client:
            if not finite:
                payloads = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                        "protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "synthetic-lifecycle", "version": "1"}}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                        "name": "emh_actor_context", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "synthetic_missing_tool", "arguments": {}}},
                ]
                for payload in payloads:
                    response = await client.post("/mcp", json=payload)
                    assert response.status_code == 200
                    body = response.json()
                    assert body["id"] == payload["id"]
                    assert "result" in body
                    if payload["id"] == 2:
                        assert body["result"]["structuredContent"]["actor"]["actor_id"] == "WEB_CHATGPT"
                    if payload["id"] == 3:
                        assert body["result"]["isError"] is True
                    await asyncio.wait_for(traces[-1]["returned"].wait(), 2)
                    assert traces[-1]["complete"]

            async with client.stream("GET", "/mcp") as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                state = traces[-1]
                waiters = [asyncio.create_task(state[key].wait()) for key in ("pending", "returned")]
                try:
                    await asyncio.wait(waiters, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                    assert state["pending"].is_set(), "original receive must await the live connection"
                    assert not state["returned"].is_set(), "request EOF prematurely ended SSE"
                    assert not state["disconnect"]
                finally:
                    for waiter in waiters:
                        waiter.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
                if finite:
                    data = []
                    with anyio.fail_after(3):
                        async for line in response.aiter_lines():
                            if line.startswith("data: "):
                                data.append(line)
                                if len(data) == 1:
                                    assert not state["returned"].is_set()
                                    release.set()
                    assert data == ["data: synthetic-first", "data: synthetic-last"]
                    record("client_normal_eof")
                else:
                    record("client_close_requested")
            await asyncio.wait_for(state["returned"].wait(), 3)
            if finite:
                assert state["complete"], "natural EOF requires terminal response body"
            else:
                assert state["disconnect"], "client close must reach original receive"
    finally:
        release.set()
        if server is not None:
            server.should_exit = True
        if server_task is not None:
            await asyncio.wait_for(server_task, 5)
        sock.close()
        (tmp_path / "receive-lifecycle-events.json").write_text(
            json.dumps({"port": port, "finite": finite, "events": events,
                        "server_stopped": server_task is not None and server_task.done()}, indent=2),
            encoding="utf-8")


def test_loopback_socket_fastmcp_client_lists_and_calls_all_tools(gateway_world):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    mcp, gateway = _server(gateway_world, port=port)
    app = RequestSizeLimitMiddleware(mcp.streamable_http_app())
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_config=None,
        log_level="critical", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("loopback MCP server did not become ready")

    async def run():
        async with _authenticated_streams(
                "http://127.0.0.1:%d/mcp" % port) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                tools = await session.list_tools()
                actual_tools = {tool.name for tool in tools.tools}
                assert actual_tools == EXPECTED_TOOLS, \
                    "Loopback HTTP tool surface differs from the formal contract"
                for name in sorted(EXPECTED_TOOLS):
                    result = await session.call_tool(
                        name, READ_ONLY_TOOL_CALLS[name])
                    assert result.isError is False, name
                    body = result.structuredContent
                    if name == "emh_bootstrap":
                        _assert_bootstrap_contract(body)
                        continue
                    if name == "emh_submit_engineering_receipt":
                        assert body["transport_status"] == "OK"
                        assert body["ingestion_status"] == "ACCEPTED"
                        continue
                    assert {
                        "status", "actor", "project", "scope",
                        "canonical_revision", "evidence", "result", "warnings",
                    }.issubset(body), name
                    assert body["actor"]["actor_id"] == "WEB_CHATGPT"

                ids = gateway_world["world"]["ids"]
                prepared_call = await session.call_tool(
                    "emh_relation_work", {
                        "action": "prepare",
                        "request": {
                            "project_id": "project:sandbox-alpha",
                            "from_entity_id": ids["mem_c"],
                            "to_entity_id": ids["mem_x"],
                            "relation_type": "SUPERSEDES",
                            "provenance_refs": [ids["prov_a"]],
                        },
                    })
                prepared = prepared_call.structuredContent
                assert prepared["status"] == "READY_FOR_REVIEW"
                operation = prepared["result"]
                confirmation = await session.call_tool(
                    "emh_relation_work", {
                        "action": "commit",
                        "request": {"operation_id": operation["operation_id"]},
                    })
                assert confirmation.structuredContent["status"] \
                    == "REQUIRE_CONFIRMATION"
                caller_bound = await session.call_tool(
                    "emh_relation_work", {
                        "action": "commit",
                        "request": {
                            "operation_id": operation["operation_id"],
                            "confirm": True,
                            "review_packet_digest_confirm": operation[
                                "review_packet_digest"],
                        },
                    })
                assert caller_bound.structuredContent["status"] \
                    == "REQUIRE_CONFIRMATION"
                local_confirmation = gateway.relations.confirm_local(
                    operation["operation_id"],
                    review_packet_digest_confirm=operation[
                        "review_packet_digest"],
                    approved_by="LOCAL_SOCKET_REVIEWER")
                committed = await session.call_tool(
                    "emh_relation_work", {
                        "action": "commit",
                        "request": {
                            "operation_id": operation["operation_id"],
                        },
                    })
                committed_body = committed.structuredContent
                assert committed_body["status"] == "COMMITTED_CHECKPOINTED"
                assert committed_body["policy"]["confirmation_used"] is True
                assert committed_body["result"]["approval"]["confirmation_id"] \
                    == local_confirmation["confirmation_id"]
                assert committed_body["audit_receipt"]["receipt_digest"]

    try:
        anyio.run(run)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_loopback_socket_memory_write_e2e_and_fresh_recall(gateway_world):
    """Task-card section 24 local-client fallback acceptance on temp canonical."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    mcp, gateway = _server(gateway_world, port=port)
    app = RequestSizeLimitMiddleware(mcp.streamable_http_app())
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_config=None,
        log_level="critical", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("loopback MCP server did not become ready")

    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        sequence_before = canon.sequence()

    async def run():
        endpoint = "http://127.0.0.1:%d/mcp" % port
        async with _authenticated_streams(endpoint) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                created_call = await session.call_tool(
                    "emh_memory_work", {
                        "action": "create",
                        "request": {
                            "project_id": "project:sandbox-alpha",
                            "candidate_type": "EXPLICIT_REMEMBER",
                            "claim": (
                                "MCP gateway acceptance preserves multi-source "
                                "provenance links."),
                            "claim_domain": "RUNTIME",
                            "evidence_text": (
                                "Primary local MCP acceptance evidence: a controlled "
                                "memory write retains every declared source."),
                            "report_id": "mcp-e2e-primary",
                            "source_revision": "primary-v1",
                            "sensitivity_hint": "INTERNAL",
                            "confidence": "HIGH",
                        },
                    })
                created = created_call.structuredContent
                assert created["status"] == "DETECTED"
                assert created["audit_receipt"]["receipt_digest"]
                candidate_id = created["result"]["candidate_id"]
                primary_hash = created["result"]["evidence"]["content_hash"]

                attached_call = await session.call_tool(
                    "emh_memory_work", {
                        "action": "attach_evidence",
                        "request": {
                            "candidate_id": candidate_id,
                            "evidence_text": (
                                "Independent supporting local MCP evidence confirms "
                                "the multi-source provenance contract."),
                            "report_id": "mcp-e2e-support",
                            "source_revision": "support-v1",
                            "sensitivity_hint": "INTERNAL",
                            "attachment_type": "SUPPORTING",
                        },
                    })
                attached = attached_call.structuredContent
                assert attached["status"] == "DETECTED"
                assert attached["audit_receipt"]["receipt_digest"]
                attachments = attached["result"]["evidence"]["attachments"]
                assert len(attachments) == 1
                support_hash = attachments[0]["evidence"]["content_hash"]
                assert support_hash != primary_hash

                prepared_call = await session.call_tool(
                    "emh_memory_work", {
                        "action": "prepare",
                        "request": {"candidate_id": candidate_id},
                    })
                prepared = prepared_call.structuredContent
                assert prepared["status"] == "READY_FOR_REVIEW"
                assert prepared["audit_receipt"]["receipt_digest"]
                candidate = prepared["result"]
                assert candidate["candidate_digest"]
                assert candidate["review_packet_digest"]
                assert candidate["review_packet"]["claim"] == (
                    "MCP gateway acceptance preserves multi-source provenance links.")
                assert len(candidate["review_packet"]["attachments"]) == 1

                caller_approval = await session.call_tool(
                    "emh_memory_work", {
                        "action": "approve",
                        "request": {
                            "candidate_id": candidate_id,
                            "confirm": True,
                            "candidate_digest_confirm": candidate["candidate_digest"],
                            "review_packet_digest_confirm": candidate[
                                "review_packet_digest"],
                            "approval_note": "local MCP capability acceptance",
                        },
                    })
                caller_body = caller_approval.structuredContent
                assert caller_body["status"] == "REQUIRE_CONFIRMATION"
                assert caller_body["policy"]["confirmation_used"] is False
                assert caller_body["audit_receipt"]["receipt_digest"]

                # Existing Console/WriteLoop is the out-of-band approval
                # boundary.  The MCP client can prepare and later consume the
                # committed fact, but cannot approve its own public digest.
                approved = gateway.write_loop.approve(
                    candidate_id,
                    candidate_digest_confirm=candidate["candidate_digest"],
                    review_packet_digest_confirm=candidate[
                        "review_packet_digest"],
                    approved_by="LOCAL_SOCKET_REVIEWER",
                    approval_note="local socket capability acceptance")
                assert approved["status"] == "APPROVED"
                assert approved["commit_report"]["approval"]["approved_by"] \
                    == "LOCAL_SOCKET_REVIEWER"
                assert approved["commit_report"]["audit"]["attempt_status"] \
                    == "COMMITTED_CHECKPOINTED"
                refs = approved["canonical_refs"]
                assert refs["events_appended"] == 3
                assert len(refs["provenance_ids"]) == 2
                assert refs["provenance_id"] == refs["provenance_ids"][0]
                memory_id = refs["memory_id"]
                provenance_ids = refs["provenance_ids"]

        # A second MCP session proves recall reads canonical/projection state,
        # not state cached in the write session.
        async with _authenticated_streams(endpoint) as fresh_streams:
            async with ClientSession(
                    fresh_streams[0], fresh_streams[1]) as fresh_session:
                await fresh_session.initialize()
                recalled_call = await fresh_session.call_tool(
                    "emh_recall", {
                        "query": "multi-source provenance links",
                        "project_id": "project:sandbox-alpha",
                        "intent": "CURRENT_CONTEXT",
                        "include_provenance": True,
                        "budget": 16000,
                    })
                recalled = recalled_call.structuredContent
                assert recalled["status"] == "OK"
                included = recalled["result"]["included"]
                recalled_ids = {
                    item["entity_id"] for bucket in included.values()
                    for item in bucket}
                assert memory_id in recalled_ids
                assert set(provenance_ids).issubset({
                    item["provenance_id"] for item in recalled["evidence"]})

        return memory_id, provenance_ids, {primary_hash, support_hash}

    try:
        memory_id, provenance_ids, expected_hashes = anyio.run(run)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()

    with CanonicalSession(str(gateway_world["canonical"])) as canon:
        assert canon.sequence() == sequence_before + 3
        memory = canon.get_entity(memory_id)
        assert memory["provenance_refs"] == provenance_ids
        actual_hashes = {
            canon.get_entity(provenance_id)["content_hash"]
            for provenance_id in provenance_ids}
    assert actual_hashes == expected_hashes


def test_deep_history_bound_preserves_short_body_and_fails_closed():
    short = {
        "status": "OK",
        "actor": {"actor_id": "DEEPSEEK", "role": "INVESTIGATOR"},
        "project": {"project_id": "project:sandbox-alpha"},
        "scope": {"active_project_room_id": "ROOM-SANDBOX"},
        "canonical_revision": "journal:" + "a" * 64,
        "evidence": [],
        "result": {
            "status": "OK",
            "project_id": "project:sandbox-alpha",
            "goal_id": "GOAL-SHORT-HISTORY",
            "parentage": "RECORDED",
            "receipt_refs": ["receipt:EFR-ONE"],
            "candidate_refs": [],
            "canonical_revisions": [],
            "handoff_refs": [],
            "provenance_refs": [],
            "evidence_gaps": [],
            "structure_errors": [],
        },
        "warnings": [],
    }
    original = json.loads(json.dumps(short))
    short_result = mcp_server_module._bounded_deep_history_result(
        short, "goal_evidence", 32768)
    assert short_result.structuredContent == original
    assert json.loads(short_result.content[0].text) == original
    assert "bounded" not in short_result.structuredContent["result"]
    assert short == original

    extreme = json.loads(json.dumps(short))
    extreme["result"]["goal_id"] = "G" * 40000
    extreme_result = mcp_server_module._bounded_deep_history_result(
        extreme, "goal_evidence", 32768)
    extreme_body = extreme_result.structuredContent
    assert measure_actual_mcp_call_tool_result_chars(extreme_result) <= 32768
    assert extreme_body["status"] == "EVIDENCE_GAP"
    assert extreme_body["reason_code"] == \
        "DEEP_HISTORY_RESPONSE_BOUND_EXCEEDED"
    assert extreme_body["result"]["goal_identifier_omitted"] is True
    assert len(extreme_body["result"]["goal_identifier_sha256"]) == 64
    assert extreme_body["result"]["source_locator"] is None
    assert json.loads(extreme_result.content[0].text) == extreme_body


@pytest.mark.parametrize(
    "source_tree, expected_count, expected_omitted",
    [
        (None, 1, 0),
        ({"goal_id": "GOAL-TREE-MATRIX", "children": []}, 1, 0),
        ({
            "goal_id": "GOAL-TREE-MATRIX",
            "children": [
                {"goal_id": "GOAL-TREE-CHILD-%d" % index, "children": []}
                for index in range(4)
            ],
        }, 5, 4),
    ],
)
def test_deep_history_bounded_tree_metadata_is_consistent(
        source_tree, expected_count, expected_omitted):
    body = {
        "status": "OK",
        "actor": {"actor_id": "DEEPSEEK", "role": "INVESTIGATOR"},
        "project": {"project_id": "project:sandbox-alpha"},
        "scope": {"active_project_room_id": "ROOM-SANDBOX"},
        "canonical_revision": "journal:" + "a" * 64,
        "evidence": [],
        "result": {
            "status": "OK",
            "root_goal_id": "GOAL-TREE-MATRIX",
            "root_lifecycle": "ACTIVE",
            "tree": source_tree,
            "nodes": [{
                "goal_id": "GOAL-TREE-MATRIX",
                "detail": "N" * 40000,
            }],
            "evidence_gaps": [],
            "structure_errors": [],
        },
        "warnings": [],
    }

    first = mcp_server_module._bounded_deep_history_result(
        body, "goal_history", 32768)
    second = mcp_server_module._bounded_deep_history_result(
        body, "goal_history", 32768)
    result = first.structuredContent["result"]

    assert measure_actual_mcp_call_tool_result_chars(first) <= 32768
    assert first.model_dump(mode="json") == second.model_dump(mode="json")
    assert result["tree"] == {
        "goal_id": "GOAL-TREE-MATRIX", "children": []}
    assert result["tree_node_count"] == expected_count
    assert result["tree_nodes_omitted_count"] == expected_omitted
    assert (1 + result["tree_nodes_omitted_count"]
            == result["tree_node_count"])


@pytest.mark.parametrize(
    "case, kind",
    [
        ("oversized_goal_id", "goal_evidence"),
        ("oversized_root_goal_id", "goal_history"),
        ("oversized_root_lifecycle", "goal_history"),
        ("oversized_parentage", "goal_evidence"),
        ("oversized_status", "goal_history"),
        ("several_pathological_fields", "goal_history"),
        ("escaped_unicode_controls", "goal_evidence"),
    ],
)
def test_deep_history_gap_fallback_bounds_pathological_metadata(case, kind):
    identifier_field = (
        "root_goal_id" if kind == "goal_history" else "goal_id")
    result = {
        "status": "OK",
        identifier_field: "GOAL-GAP-MATRIX",
        "nodes": [],
        "evidence_gaps": [],
        "structure_errors": [],
    }
    if kind == "goal_history":
        result.update({
            "root_lifecycle": "ACTIVE",
            "tree": {"goal_id": "GOAL-GAP-MATRIX", "children": []},
        })
    else:
        result["parentage"] = "RECORDED"
        for field in mcp_server_module._GOAL_EVIDENCE_COLLECTIONS:
            result.setdefault(field, [])
    body = {
        "status": "OK",
        "actor": {"actor_id": "DEEPSEEK", "role": "INVESTIGATOR"},
        "project": {"project_id": "project:sandbox-alpha"},
        "scope": {"active_project_room_id": "ROOM-SANDBOX"},
        "canonical_revision": "journal:" + "a" * 64,
        "evidence": [],
        "result": result,
        "warnings": [],
    }
    canary = "PATHOLOGICAL_%s_DO_NOT_LEAK" % case.upper()
    payload = canary + "Q" * 40000
    if case == "oversized_goal_id" or case == "oversized_root_goal_id":
        result[identifier_field] = payload
    elif case == "oversized_root_lifecycle":
        result["root_lifecycle"] = payload
    elif case == "oversized_parentage":
        result["parentage"] = payload
    elif case == "oversized_status":
        body["status"] = payload
        result["status"] = payload
    elif case == "several_pathological_fields":
        body.update({
            "actor": {"actor_id": payload},
            "project": {"project_id": payload},
            "scope": {"active_project_room_id": payload},
            "canonical_revision": payload,
        })
        result.update({"status": payload, "root_lifecycle": payload})
    else:
        payload = canary + ("\\\"\n\u0000雪" * 8000)
        result["parentage"] = payload

    first = mcp_server_module._bounded_deep_history_result(
        body, kind, 32768)
    second = mcp_server_module._bounded_deep_history_result(
        body, kind, 32768)
    gap = first.structuredContent
    rendered = json.dumps(gap, ensure_ascii=False, sort_keys=True)

    assert measure_actual_mcp_call_tool_result_chars(first) <= 32768
    assert first.model_dump(mode="json") == second.model_dump(mode="json")
    assert gap["status"] == "EVIDENCE_GAP"
    assert gap["reason_code"] == "DEEP_HISTORY_RESPONSE_BOUND_EXCEEDED"
    assert gap["result"]["status"] == "EVIDENCE_GAP"
    assert gap["result"]["bounded"] is True
    assert canary not in rendered
    assert payload not in rendered
    assert "_omitted" in rendered
    assert "sha256" in rendered
    assert json.loads(first.content[0].text) == gap


def test_deep_history_gap_extreme_identifier_keeps_tree_counts_consistent():
    identifier = "ROOT_CANARY_DO_NOT_LEAK" + "R" * 40000
    body = {
        "status": "OK",
        "result": {
            "status": "OK",
            "root_goal_id": identifier,
            "root_lifecycle": "ACTIVE",
            "tree": {"goal_id": identifier, "children": []},
            "nodes": [],
            "evidence_gaps": [],
            "structure_errors": [],
        },
    }

    call = mcp_server_module._bounded_deep_history_result(
        body, "goal_history", 32768)
    result = call.structuredContent["result"]
    rendered = json.dumps(call.structuredContent, ensure_ascii=False)

    assert result["tree"] is None
    assert result["tree_node_count"] == 1
    assert result["tree_nodes_omitted_count"] == 1
    assert result["goal_identifier_omitted"] is True
    assert len(result["goal_identifier_sha256"]) == 64
    assert identifier not in rendered


def test_loopback_streamable_http_deep_history_pathological_gap_is_bounded(
        gateway_world, monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    mcp, gateway = _server(gateway_world, port=port)
    canary = "LOOPBACK_PATHOLOGICAL_METADATA_DO_NOT_LEAK"
    payload = canary + "W" * 40000

    def inspect(*, kind=None, identifier=None, **_kwargs):
        common = {
            "status": "OK",
            "actor": {"actor_id": "DEEPSEEK", "role": "INVESTIGATOR"},
            "project": {"project_id": "project:sandbox-alpha"},
            "scope": {"active_project_room_id":
                      gateway_world["world"]["ids"]["active_room"]},
            "canonical_revision": "journal:" + "a" * 64,
            "evidence": [],
            "warnings": [],
        }
        if kind == "goal_history":
            common["result"] = {
                "status": "OK",
                "root_goal_id": identifier,
                "root_lifecycle": payload,
                "tree": None,
                "nodes": [],
                "evidence_gaps": [],
                "structure_errors": [],
            }
        else:
            common["result"] = {
                "status": "OK",
                "goal_id": identifier,
                "parentage": payload,
                "receipt_refs": [],
                "candidate_refs": [],
                "canonical_revisions": [],
                "handoff_refs": [],
                "provenance_refs": [],
                "evidence_gaps": [],
                "structure_errors": [],
            }
        return common

    monkeypatch.setattr(gateway, "inspect", inspect)
    app = RequestSizeLimitMiddleware(mcp.streamable_http_app())
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_config=None,
        log_level="critical", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("loopback MCP server did not become ready")

    async def run():
        wire_chars = []

        async def capture_wire(response):
            if response.headers.get("content-type", "").startswith(
                    "application/json"):
                raw = await response.aread()
                try:
                    payload_body = json.loads(raw)
                except (TypeError, ValueError):
                    return
                structured = (payload_body.get("result") or {}).get(
                    "structuredContent") or {}
                if structured.get("status") == "EVIDENCE_GAP":
                    wire_chars.append(len(raw.decode("utf-8")))

        endpoint = "http://127.0.0.1:%d/mcp" % port
        async with httpx.AsyncClient(
                headers=_auth_headers(),
                event_hooks={"response": [capture_wire]}) as http:
            async with streamable_http_client(
                    endpoint, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    calls = []
                    for kind in ("goal_history", "goal_evidence"):
                        calls.append(await session.call_tool(
                            "emh_inspect", {
                                "kind": kind,
                                "project_id": "project:sandbox-alpha",
                                "identifier": "GOAL-LOOPBACK-GAP",
                            }))
                    return calls, wire_chars

    try:
        calls, wire_chars = anyio.run(run)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(wire_chars) == 2
    assert all(chars <= 32768 for chars in wire_chars)
    for call in calls:
        rendered = json.dumps(call.structuredContent, ensure_ascii=False)
        assert call.isError is False
        assert call.structuredContent["status"] == "EVIDENCE_GAP"
        assert measure_actual_mcp_call_tool_result_chars(call) <= 32768
        assert canary not in rendered


def test_actual_asgi_wire_bounds_for_inspect_recall_and_write_contract(
        gateway_world, monkeypatch):
    mcp, gateway = _server(gateway_world)

    def response_body(result, status="OK"):
        return {
            "status": status,
            "actor": {"actor_id": None, "role": "UNAUTHENTICATED"},
            "project": {"project_id": "project:sandbox-alpha"},
            "scope": {"active_project_room_id":
                      gateway_world["world"]["ids"]["active_room"]},
            "canonical_revision": "journal:" + "a" * 64,
            "evidence": [],
            "result": result,
            "warnings": [],
        }

    def exact_body(identifier, detail):
        return response_body({
            "lookup_version": "EMH_EXACT_LOOKUP_V1",
            "identifier": identifier,
            "match_status": "FOUND",
            "identity_type": "RECEIPT",
            "target": {
                "locator": "receipt:%s" % identifier,
                "receipt_id": identifier,
                "candidate_id": "CAND-WIRE-LOOKUP",
                "task_id": "TASK-WIRE-LOOKUP",
                "goal_id": "GOAL-WIRE-LOOKUP",
                "candidate_status": "APPROVED",
                "canonical_refs": {"canonical_revision": "journal:wire"},
                "outcome": {
                    "result": "PASS",
                    "resulting_state": {"detail": detail},
                },
            },
            "related_locators": [],
            "omitted_related_count": 0,
        })

    review_identifier = "EFR-WIRE-REVIEW-LARGE"
    review_body = exact_body(review_identifier, "")
    review_base_chars = len(json.dumps(
        review_body, ensure_ascii=False, separators=(",", ":")))
    review_body = exact_body(
        review_identifier, "X" * (31684 - review_base_chars))
    assert len(json.dumps(
        review_body, ensure_ascii=False, separators=(",", ":"))) == 31684

    exact_responses = {
        "EFR-WIRE-SMALL": exact_body("EFR-WIRE-SMALL", "small"),
        review_identifier: review_body,
        "EFR-WIRE-OVERFLOW": exact_body("EFR-WIRE-OVERFLOW", "Y" * 40000),
    }
    long_goal_id = "GOAL-WIRE-LONG-LIFECYCLE"
    receipt_refs = [
        "receipt:EFR-%032X" % (index + 1) for index in range(120)]
    candidate_refs = [
        "candidate:CAND-WIRE-LONG-%04d" % index for index in range(120)]
    canonical_revisions = [
        "journal:%064x" % (index + 1) for index in range(120)]
    related_locators = [
        locator for pair in zip(receipt_refs, candidate_refs) for locator in pair]
    exact_responses[long_goal_id] = response_body({
        "lookup_version": "EMH_EXACT_LOOKUP_V1",
        "identifier": long_goal_id,
        "match_status": "FOUND",
        "identity_type": "GOAL",
        "target": {
            "locator": "goal:%s" % long_goal_id,
            "goal_id": long_goal_id,
            "canonical_refs": list(canonical_revisions),
            "goal_projection": {
                "status": "OK",
                "receipt_refs": list(receipt_refs),
                "candidate_refs": list(candidate_refs),
                "canonical_revisions": list(canonical_revisions),
                "evidence_gaps": [
                    "SYNTHETIC_WIRE_GAP_%04d" % index
                    for index in range(120)],
            },
        },
        "related_locators": related_locators,
        "omitted_related_count": 0,
    })

    history_goal_id = "GOAL-WIRE-DEEP-HISTORY"
    history_nodes = [{
        "goal_id": "%s-%04d" % (history_goal_id, index),
        "root_goal_id": history_goal_id,
        "parent_goal_id": history_goal_id if index else None,
        "relation_type": "CHILD" if index else "ROOT",
        "parentage": "RECORDED",
        "lifecycle_status": "COMPLETED",
        "result_status": "PASS",
        "receipt_refs": ["receipt:EFR-%032X" % (index + 1)],
        "candidate_refs": ["candidate:CAND-WIRE-HISTORY-%04d" % index],
        "canonical_revisions": ["journal:%064x" % (index + 1)],
        "handoff_refs": [],
        "provenance_refs": [],
    } for index in range(240)]
    deep_history_responses = {
        "goal_history": response_body({
            "status": "OK",
            "project_id": "project:sandbox-alpha",
            "root_goal_id": history_goal_id,
            "root_lifecycle": "COMPLETED",
            "tree": {
                "goal_id": history_goal_id,
                "children": [{"goal_id": item["goal_id"], "children": []}
                             for item in history_nodes[1:]],
            },
            "nodes": history_nodes,
            "evidence_gaps": [],
            "structure_errors": [],
        }),
        "goal_evidence": response_body({
            "status": "OK",
            "project_id": "project:sandbox-alpha",
            "goal_id": history_goal_id,
            "parentage": "RECORDED",
            "receipt_refs": [
                "receipt:EFR-%032X" % (index + 1) for index in range(360)],
            "candidate_refs": [
                "candidate:CAND-WIRE-EVIDENCE-%04d" % index
                for index in range(360)],
            "canonical_revisions": [
                "journal:%064x" % (index + 1) for index in range(360)],
            "handoff_refs": [],
            "provenance_refs": [],
            "evidence_gaps": [],
            "structure_errors": [],
        }),
    }

    def inspect(*, kind=None, identifier=None, **_kwargs):
        if kind in deep_history_responses:
            return deep_history_responses[kind]
        return exact_responses[identifier]

    primary = {
        "entity_id": "MEM-WIRE-PRIMARY",
        "entity_type": "MEMORY",
        "locator": "canonical:MEM-WIRE-PRIMARY",
        "claim": "Primary included entity must remain selected.",
    }

    recall_call_count = 0

    def recall(*, query, budget, **_kwargs):
        nonlocal recall_call_count
        recall_call_count += 1
        excluded_items = [{
            "entity_id": "MEM-EXCLUDED-%04d" % index,
            "entity_type": "MEMORY",
            "exclusion_reason": "BUDGET",
            "locator": "canonical:MEM-EXCLUDED-%04d" % index,
        } for index in range(32 if budget == 8000 else 1800)]
        pack = {
            "project": {"project_id": "project:sandbox-alpha"},
            "scope": {"intent": "HISTORY"},
            "canonical_revision": "journal:" + "b" * 64,
            "intent": "HISTORY",
            "included": {
                "memories": [primary], "decisions": [],
                "incidents": [], "constraints": [],
            },
            "excluded": {
                "budget": {
                    "items": excluded_items,
                    "total_count": len(excluded_items),
                    "returned_ref_count": len(excluded_items),
                    "omitted_count": 0,
                },
            },
            "why_excluded": {"BUDGET": len(excluded_items)},
            "why_recalled": {"MEM-WIRE-PRIMARY": "PRIMARY_MATCH"},
            "diagnostics": {
                "query": query,
                "detail": "R" * (18000 if budget == 8000 else 40000),
            },
        }
        return response_body(pack)

    # Wire serialization fixtures must reach the actual consumer on each lane.
    # Exact lookup/recall use distinct readonly gateways; history remains work.
    def inspect_on_lane(instance, **kwargs):
        if kwargs.get("kind") == "exact_lookup":
            assert instance.read_only
        return inspect(**kwargs)

    def recall_on_lane(instance, **kwargs):
        assert instance.read_only
        return recall(**kwargs)

    monkeypatch.setattr(type(gateway), "inspect", inspect_on_lane)
    monkeypatch.setattr(type(gateway), "recall", recall_on_lane)
    app = mcp.streamable_http_app()

    async def run():
        wire_messages = []

        async def capture_wire(response):
            if response.headers.get("content-type", "").startswith(
                    "application/json"):
                raw = await response.aread()
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    return
                result = payload.get("result") or {}
                if result.get("structuredContent") is not None:
                    wire_messages.append((payload, len(raw.decode("utf-8"))))

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers(),
                    event_hooks={"response": [capture_wire]}) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(
                            streams[0], streams[1]) as session:
                        await session.initialize()
                        exact = {}
                        for identifier in exact_responses:
                            exact[identifier] = await session.call_tool(
                                "emh_inspect", {
                                    "kind": "exact_lookup",
                                    "project_id": "project:sandbox-alpha",
                                    "identifier": identifier,
                                })
                        deep_history = {}
                        for kind in ("goal_history", "goal_evidence"):
                            deep_history[kind] = await session.call_tool(
                                "emh_inspect", {
                                    "kind": kind,
                                    "project_id": "project:sandbox-alpha",
                                    "identifier": history_goal_id,
                                })
                        default_recall = await session.call_tool(
                            "emh_recall", {
                                "query": (
                                    "WEB_CHATGPT_DISCOVER_DEEPSEEK_HANDOFF_"
                                    "AND_CLOSE_ACCEPTANCE"),
                                "project_id": "project:sandbox-alpha",
                                "intent": "HISTORY",
                                "budget": 8000,
                            })
                        general_recall = await session.call_tool(
                            "emh_recall", {
                                "query": "synthetic general wire bound",
                                "project_id": "project:sandbox-alpha",
                                "intent": "HISTORY",
                                "budget": 16000,
                            })
                        contracts = {}
                        for section in (
                                "FULL", "INDEX", "ONBOARDING",
                                "RECEIPT_FIRST", "RECEIPT_PRODUCER", "GIT",
                                "CANDIDATE", "RELATION", "SECURITY"):
                            contracts[section] = await session.call_tool(
                                "emh_write_contract", {"section": section})
                        invalid_contract = await session.call_tool(
                            "emh_write_contract", {"section": "NOT_A_SECTION"})
                        return (exact, deep_history, default_recall,
                                general_recall,
                                contracts, invalid_contract, wire_messages)

    (exact, deep_history, default_recall, general_recall, contracts,
     invalid_contract, wire_messages) = \
        anyio.run(run)

    def raw_wire_chars(predicate):
        matches = []
        for payload, chars in wire_messages:
            structured = (payload.get("result") or {}).get(
                "structuredContent") or {}
            if predicate(structured):
                matches.append(chars)
        assert len(matches) == 1
        return matches[0]

    def raw_wire_result(predicate):
        matches = []
        for payload, _chars in wire_messages:
            result = payload.get("result") or {}
            structured = result.get("structuredContent") or {}
            if predicate(structured):
                matches.append(result)
        assert len(matches) == 1
        return matches[0]

    for call in exact.values():
        assert call.isError is False
        assert call.structuredContent is not None
        assert len(call.content) == 1
        assert call.content[0].type == "text"
        assert json.loads(call.content[0].text) == call.structuredContent

    for call in (*deep_history.values(), default_recall, general_recall,
                 *contracts.values()):
        assert call.isError is False
        assert call.structuredContent is not None
        assert len(call.content) == 1
        assert call.content[0].type == "text"

    for call in (default_recall, general_recall):
        view = json.loads(call.content[0].text)
        assert view["compatibility_view_version"] == \
            "EMH_MODEL_VISIBLE_RECALL_VIEW_V1"
        assert view["project"]["project_id"] == "project:sandbox-alpha"
        assert view["canonical_revision"] == "journal:" + "a" * 64
        assert view["intent"] == "HISTORY"
        assert view["included"]["memories"][0]["entity_id"] == \
            "MEM-WIRE-PRIMARY"
        assert set(view["included"]) == {
            "memories", "decisions", "incidents", "constraints"}
        assert len(call.content[0].text.encode("utf-8")) <= 16384

    for section, call in contracts.items():
        rendered = json.loads(call.content[0].text)
        if section == "FULL":
            assert rendered == {
                "available_sections": [
                    "FULL", "INDEX", "ONBOARDING", "RECEIPT_FIRST",
                    "RECEIPT_PRODUCER", "GIT", "CANDIDATE", "RELATION",
                    "SECURITY",
                ],
                "default_section": "INDEX",
                "next_action": (
                    "Read INDEX or the required named detail section from "
                    "text-only clients."),
                "selected_section": "FULL",
                "structured_content_complete": True,
                "text_compatibility_complete": False,
            }
        else:
            assert rendered == call.structuredContent

    assert invalid_contract.isError is True
    assert invalid_contract.content
    assert invalid_contract.content[0].type == "text"
    assert recall_call_count == 2

    assert measure_actual_mcp_call_tool_result_chars(
        exact["EFR-WIRE-SMALL"]) <= 32768
    assert raw_wire_chars(lambda body: (body.get("result") or {}).get(
        "identifier") == "EFR-WIRE-SMALL") <= 32768
    assert exact["EFR-WIRE-SMALL"].structuredContent["status"] == "OK"
    small_wire = raw_wire_result(lambda body: (body.get("result") or {}).get(
        "identifier") == "EFR-WIRE-SMALL")
    assert len(small_wire["content"]) == 1
    assert small_wire["content"][0]["type"] == "text"
    assert json.loads(small_wire["content"][0]["text"]) == \
        small_wire["structuredContent"]
    assert measure_actual_mcp_call_tool_result_chars(
        exact[review_identifier]) <= 32768
    assert raw_wire_chars(lambda body: (body.get("result") or {}).get(
        "identifier") == review_identifier) <= 32768
    assert exact[review_identifier].structuredContent["result"][
        "match_status"] == "FOUND"
    overflow = exact["EFR-WIRE-OVERFLOW"]
    assert measure_actual_mcp_call_tool_result_chars(overflow) <= 32768
    assert raw_wire_chars(lambda body: (body.get("result") or {}).get(
        "identifier") == "EFR-WIRE-OVERFLOW") <= 32768
    assert overflow.structuredContent["status"] == "EVIDENCE_GAP"
    assert overflow.structuredContent["result"]["reason_code"] == \
        "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED"
    assert overflow.structuredContent["result"]["target"][
        "omitted_payload"] is True

    long_goal = exact[long_goal_id]
    long_body = long_goal.structuredContent
    long_result = long_body["result"]
    long_target = long_result["target"]
    long_projection = long_target["goal_projection"]
    assert measure_actual_mcp_call_tool_result_chars(long_goal) <= 32768
    assert raw_wire_chars(lambda body: (body.get("result") or {}).get(
        "identifier") == long_goal_id) <= 32768
    assert long_body["status"] == "OK"
    assert long_result["match_status"] == "FOUND"
    assert long_result["bounded"] is True
    assert long_result["reason_code"] == "EXACT_LOOKUP_RESPONSE_BOUNDED"
    assert long_target["locator"] == "goal:%s" % long_goal_id
    assert long_target["goal_id"] == long_goal_id
    assert long_target["history_summary"] == {
        "receipt_count": 120,
        "candidate_count": 120,
        "canonical_revision_count": 120,
    }
    for container, field, total in (
            (long_target, "canonical_refs", 120),
            (long_projection, "receipt_refs", 120),
            (long_projection, "candidate_refs", 120),
            (long_projection, "canonical_revisions", 120),
            (long_projection, "evidence_gaps", 120)):
        assert (len(container[field])
                + container["%s_omitted_count" % field]) == total
    assert (len(long_result["related_locators"])
            + long_result["omitted_related_count"]) == 240
    if len(long_result["related_locators"]) >= 2:
        assert any(item.startswith("receipt:")
                   for item in long_result["related_locators"])
        assert any(item.startswith("candidate:")
                   for item in long_result["related_locators"])
    assert "EVIDENCE_GAP" not in long_body["status"]

    history = deep_history["goal_history"]
    history_result = history.structuredContent["result"]
    assert json.loads(history.content[0].text) == history.structuredContent
    assert measure_actual_mcp_call_tool_result_chars(history) <= 32768
    assert raw_wire_chars(lambda body: (body.get("result") or {}).get(
        "root_goal_id") == history_goal_id) <= 32768
    assert history_result["status"] == "OK"
    assert history_result["bounded"] is True
    assert (len(history_result["nodes"])
            + history_result["nodes_omitted_count"]) == 240

    evidence = deep_history["goal_evidence"]
    evidence_result = evidence.structuredContent["result"]
    assert json.loads(evidence.content[0].text) == evidence.structuredContent
    assert measure_actual_mcp_call_tool_result_chars(evidence) <= 32768
    assert raw_wire_chars(lambda body: (
        (body.get("result") or {}).get("goal_id") == history_goal_id
        and "receipt_refs" in (body.get("result") or {}))) <= 32768
    assert evidence_result["status"] == "OK"
    assert evidence_result["bounded"] is True
    for field in (
            "receipt_refs", "candidate_refs", "canonical_revisions"):
        assert (len(evidence_result[field])
                + evidence_result["%s_omitted_count" % field]) == 360

    assert measure_actual_mcp_call_tool_result_chars(default_recall) <= 32768
    assert raw_wire_chars(lambda body: ((body.get("result") or {}).get(
        "diagnostics") or {}).get("query", "").startswith(
            "WEB_CHATGPT_DISCOVER")) <= 32768
    assert default_recall.structuredContent["result"]["included"][
        "memories"][0]["entity_id"] == "MEM-WIRE-PRIMARY"
    assert measure_actual_mcp_call_tool_result_chars(general_recall) <= 65536
    assert raw_wire_chars(lambda body: ((body.get("result") or {}).get(
        "diagnostics") or {}).get("query") ==
        "synthetic general wire bound") <= 65536
    assert general_recall.structuredContent["result"]["included"][
        "memories"][0]["entity_id"] == "MEM-WIRE-PRIMARY"

    assert mcp_server_module._WRITE_CONTRACT_WIRE_LIMITS == {
        "FULL": mcp_server_module.MAX_TOOL_STRING_CHARS,
        "INDEX": 8192,
        "ONBOARDING": 6144,
        "RECEIPT_PRODUCER": 8192,
        "GIT": 8192,
        "RECEIPT_FIRST": 8192,
        "CANDIDATE": 8192,
        "RELATION": 8192,
        "SECURITY": 8192,
    }
    for section, call in contracts.items():
        assert call.structuredContent["status"] == "OK", section
        structured_only = mcp_server_module._single_copy_call_tool_result(
            call.structuredContent)
        assert measure_actual_mcp_call_tool_result_chars(structured_only) \
            <= mcp_server_module._WRITE_CONTRACT_WIRE_LIMITS[section], section
        assert measure_actual_mcp_call_tool_result_chars(call) <= 32768, section
        assert raw_wire_chars(lambda body, expected=section: (
            body.get("result") or {}).get("selected_section") == expected) \
            <= 32768, section

    full_call = contracts["FULL"]
    full_result_chars = len(json.dumps(
        full_call.structuredContent["result"], ensure_ascii=False,
        separators=(",", ":")).encode())
    assert full_result_chars > 24576
    assert measure_actual_mcp_call_tool_result_chars(full_call) \
        <= mcp_server_module.MAX_TOOL_STRING_CHARS
    assert full_call.structuredContent.get("reason_code") is None
    assert full_call.structuredContent["result"].get("reason_code") != \
        "WRITE_CONTRACT_RESPONSE_BOUND_EXCEEDED"


def test_full_write_contract_still_fails_safe_above_formal_wire_bound():
    body = {
        "status": "OK",
        "actor": {"actor_id": None, "role": "UNAUTHENTICATED"},
        "project": {},
        "scope": {},
        "canonical_revision": None,
        "evidence": [],
        "result": {
            "contract_version": "EMH_WRITE_FRONTDOOR_CONTRACT_V1",
            "selected_section": "FULL",
            "authoritative": True,
            "available_sections": list(
                mcp_server_module._WRITE_CONTRACT_SECTIONS),
            "oversized_detail": "X" * 40000,
        },
        "warnings": [],
    }

    call = mcp_server_module._bounded_write_contract_result(
        body, "FULL", mcp_server_module._WRITE_CONTRACT_WIRE_LIMITS["FULL"],
        mcp_server_module._write_contract_wire_gap)

    assert call.structuredContent["status"] == "EVIDENCE_GAP"
    assert call.structuredContent["reason_code"] == \
        "WRITE_CONTRACT_RESPONSE_BOUND_EXCEEDED"
    assert measure_actual_mcp_call_tool_result_chars(call) \
        <= mcp_server_module.MAX_TOOL_STRING_CHARS


def test_long_goal_exact_lookup_uses_actual_mcp_envelope_as_final_bound():
    goal_id = "GOAL-DIRECT-WIRE-LONG-LIFECYCLE"
    receipt_refs = [
        "receipt:EFR-%032X" % (index + 1) for index in range(120)]
    candidate_refs = [
        "candidate:CAND-DIRECT-LONG-%04d" % index for index in range(120)]
    canonical_revisions = [
        "journal:%064x" % (index + 1) for index in range(120)]
    body = {
        "status": "OK",
        "project": {"project_id": "project:sandbox-alpha"},
        "scope": {},
        "canonical_revision": "journal:" + "a" * 64,
        "evidence": [],
        "warnings": [],
        "result": {
            "lookup_version": "EMH_EXACT_LOOKUP_V1",
            "identifier": goal_id,
            "match_status": "FOUND",
            "identity_type": "GOAL",
            "target": {
                "locator": "goal:%s" % goal_id,
                "goal_id": goal_id,
                "canonical_refs": list(canonical_revisions),
                "goal_projection": {
                    "status": "OK",
                    "receipt_refs": list(receipt_refs),
                    "candidate_refs": list(candidate_refs),
                    "canonical_revisions": list(canonical_revisions),
                    "evidence_gaps": [
                        "SYNTHETIC_DIRECT_GAP_%04d" % index
                        for index in range(120)],
                },
            },
            "related_locators": [
                locator for pair in zip(receipt_refs, candidate_refs)
                for locator in pair],
            "omitted_related_count": 0,
        },
    }

    call = mcp_server_module._bounded_exact_lookup_result(
        body, 32768, mcp_server_module._exact_lookup_wire_gap)
    bounded = call.structuredContent
    result = bounded["result"]
    target = result["target"]
    projection = target["goal_projection"]

    assert measure_actual_mcp_call_tool_result_chars(call) <= 32768
    assert bounded["status"] == "OK"
    assert result["match_status"] == "FOUND"
    assert result["bounded"] is True
    assert result["reason_code"] == "EXACT_LOOKUP_RESPONSE_BOUNDED"
    assert target["locator"] == "goal:%s" % goal_id
    assert target["history_summary"] == {
        "receipt_count": 120,
        "candidate_count": 120,
        "canonical_revision_count": 120,
    }
    for container, field, total in (
            (target, "canonical_refs", 120),
            (projection, "receipt_refs", 120),
            (projection, "candidate_refs", 120),
            (projection, "canonical_revisions", 120),
            (projection, "evidence_gaps", 120)):
        assert (len(container[field])
                + container["%s_omitted_count" % field]) == total
    assert not (len(target["canonical_refs"]) == 120
                and len(projection["canonical_revisions"]) == 120)
    assert len(target["canonical_refs"]) <= 5
    for field in (
            "receipt_refs", "candidate_refs", "canonical_revisions",
            "evidence_gaps"):
        assert len(projection[field]) <= 10
    assert len(result["related_locators"]) <= 20
    assert projection["evidence_gaps_omitted_count"] > 0
    assert (len(result["related_locators"])
            + result["omitted_related_count"]) == 240


@pytest.mark.parametrize("record_count", [300, 1000])
def test_recall_model_visible_view_is_bounded_deterministic_and_safe(
        record_count):
    sentinel = "Bearer MODEL_VISIBLE_SECRET_SENTINEL_928374"
    absolute_path = "C:\\Users\\Sensitive\\private.txt"
    items = [{
        "entity_id": "MEM-MODEL-VISIBLE-%04d" % index,
        "entity_type": "MEMORY",
        "status": "ACTIVE",
        "memory_type": "FACT",
        "freshness_status": "FRESH",
        "authority_scope": "ROOM",
        "claim": sentinel + absolute_path,
    } for index in range(record_count)]
    body = {
        "status": "OK",
        "project": {
            "project_id": "project:sandbox-alpha",
            "title": "Sandbox Alpha",
        },
        "canonical_revision": "journal:" + "d" * 64,
        "result": {
            "intent": "HISTORY",
            "included": {
                "memories": items,
                "decisions": [],
                "incidents": [],
                "constraints": [],
            },
            "historical": {"memories": []},
            "excluded": {},
            "why_recalled": {"debug": sentinel},
            "diagnostics": {
                "Authorization": sentinel,
                "Cookie": sentinel,
                "path": absolute_path,
                "stack": "private traceback",
            },
            "budget_summary": {
                "excluded_total": 0,
                "excluded_by_reason": {},
                "deep_history_available": True,
                "retrieval_tools": ["emh_recall", "emh_explain"],
            },
        },
    }
    first = mcp_server_module._recall_call_tool_result(body)
    second = mcp_server_module._recall_call_tool_result(body)
    assert first.structuredContent == body
    assert first.content[0].text == second.content[0].text
    assert len(first.content[0].text.encode("utf-8")) <= 16384
    view = json.loads(first.content[0].text)
    assert view["included"]["memories"][0]["entity_id"] == \
        "MEM-MODEL-VISIBLE-0000"
    assert view["completeness"]["complete"] is False
    assert view["completeness"]["omitted_count"] > 0
    assert view["completeness"]["omission_reason"] == \
        "MODEL_VISIBLE_VIEW_UTF8_BUDGET"
    assert "exact_lookup" in view["completeness"]["narrowing_guidance"]
    rendered = first.content[0].text
    assert sentinel not in rendered
    assert absolute_path not in rendered
    assert "Authorization" not in rendered
    assert "Cookie" not in rendered
    assert "traceback" not in rendered
    bounded = mcp_server_module._bounded_recall_result(body, 65536)
    assert measure_actual_mcp_call_tool_result_chars(bounded) <= 65536
    bounded_view = json.loads(bounded.content[0].text)
    assert bounded_view["completeness"]["omitted_count"] > 0
    assert bounded_view["included"]["memories"][0]["entity_id"] == \
        "MEM-MODEL-VISIBLE-0000"


def test_write_contract_documentation_matches_index_default():
    root = Path(__file__).resolve().parents[2]
    frontdoor = (root / "docs" / "contracts" /
                 "EMH_WRITE_FRONTDOOR_CONTRACT_V1.md").read_text(
                     encoding="utf-8")
    protocol = (root / "docs" / "contracts" /
                "EMH_MCP_USAGE_PROTOCOL_V1.md").read_text(encoding="utf-8")
    combined = frontdoor + "\n" + protocol
    assert "无参数等价于 `INDEX`" in frontdoor
    assert "省略 section 等价于\n`INDEX`" in protocol
    assert "`FULL` 是显式选择的完整合同 section" in protocol
    assert "无参数等价于 `FULL`" not in combined
    assert "省略 section 等价于\n`FULL`" not in combined
    assert "默认 `FULL`" not in combined


def test_cli_context_reads_compact_and_legacy_excluded_counts(
        monkeypatch, capsys):
    compact = {
        "project": {"project_id": "project:sandbox-alpha", "method": "explicit"},
        "intent": "HISTORY",
        "canonical_revision": "journal:" + "c" * 64,
        "context_chars": 100,
        "scope": {"rooms": [{"room_id": "ROOM-ACTIVE"}]},
        "included": {
            "memories": [], "decisions": [],
            "incidents": [], "constraints": [],
        },
        "excluded": {
            "stale": {"items": [], "total_count": 0,
                      "returned_ref_count": 0, "omitted_count": 0},
            "superseded": {"items": [{"entity_id": "MEM-OLD"}],
                           "total_count": 1,
                           "returned_ref_count": 1, "omitted_count": 0},
            "closed_room": {"refs": [], "count": 0, "omitted_count": 0},
            "wrong_project": [],
            "budget": {"items": [{"entity_id": "MEM-REF"}],
                       "total_count": 211,
                       "returned_ref_count": 1, "omitted_count": 210},
        },
    }

    class FakeRecallEngine:
        def __init__(self, _root):
            pass

        def recall(self, _request):
            return compact

    monkeypatch.setattr(emh_cli, "RecallEngine", FakeRecallEngine)
    args = SimpleNamespace(
        query="wire consumer", intent="HISTORY", budget=8000,
        history=False, provenance=False, project="project:sandbox-alpha",
        detail=1)

    assert emh_cli.cmd_context(args) == 0
    output = capsys.readouterr().out
    assert "excluded.budget: 211" in output
    assert "excluded.superseded: 1" in output
    assert "excluded.stale" not in output
    assert "excluded.closed_room" not in output
    assert "excluded.wrong_project" not in output
    assert "excluded.budget: 4" not in output

    compact["excluded"]["budget"] = [
        {"entity_id": "MEM-A"}, {"entity_id": "MEM-B"}]
    assert emh_cli.cmd_context(args) == 0
    legacy_output = capsys.readouterr().out
    assert "excluded.budget: 2" in legacy_output


def test_optional_project_scope_auto_resolves_only_sole_enabled_binding(
        gateway_world):
    mcp, gateway = _server(gateway_world)
    gateway.actors.register("UNBOUND_TEST", credential=UNBOUND_CREDENTIAL)
    exact_receipt = json.loads(json.dumps(
        READ_ONLY_TOOL_CALLS["emh_submit_engineering_receipt"]["receipt"]))
    exact_receipt["task_id"] = "SOLE-BINDING-EXACT-LOOKUP"
    normalized_exact, _digest = normalize_receipt(exact_receipt)
    gateway.submit_engineering_receipt(exact_receipt)
    exact_identifier = normalized_exact["receipt_id"]
    app = mcp.streamable_http_app()

    async def session_call(credential, calls):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8790",
                headers=_auth_headers(credential)) as http:
            async with streamable_http_client(
                    "http://127.0.0.1:8790/mcp", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    bodies = []
                    for name, arguments in calls:
                        result = await session.call_tool(name, arguments)
                        assert result.isError is False
                        bodies.append(result.structuredContent)
                    return bodies

    async def run():
        async with app.router.lifespan_context(app):
            sole, exact = await session_call(WEB_CREDENTIAL, [
                ("emh_project_context", {}),
                ("emh_inspect", {
                    "kind": "exact_lookup",
                    "identifier": exact_identifier,
                }),
            ])
            zero, = await session_call(
                UNBOUND_CREDENTIAL, [("emh_health", {})])
            gateway.actor_project_bindings.bind(
                "WEB_CHATGPT", "project:sandbox-beta")
            multi, explicit, isolated = await session_call(WEB_CREDENTIAL, [
                ("emh_health", {}),
                ("emh_health", {"project_id": "project:sandbox-alpha"}),
                ("emh_inspect", {
                    "kind": "exact_lookup",
                    "project_id": "project:sandbox-beta",
                    "identifier": exact_identifier,
                }),
            ])
            return sole, exact, zero, multi, explicit, isolated

    sole, exact, zero, multi, explicit, isolated = anyio.run(run)
    assert sole["status"] == "OK"
    assert sole["project"]["project_id"] == "project:sandbox-alpha"
    assert sole["project_resolution"]["resolution_method"] == \
        "SOLE_AUTHORIZED_ACTOR_BINDING"
    assert exact["result"]["match_status"] == "FOUND"
    assert exact["project_resolution"]["resolution_method"] == \
        "SOLE_AUTHORIZED_ACTOR_BINDING"
    assert zero["status"] == "PROJECT_CONTEXT_REQUIRED"
    assert zero["result"]["binding_count"] == 0
    assert zero["result"]["next_action"] == "PROJECT_DISCOVER_OR_OWNER_BIND"
    assert multi["status"] == "PROJECT_CONTEXT_REQUIRED"
    assert multi["result"]["binding_count"] == 2
    assert multi["result"]["next_action"] == "PROVIDE_EXPLICIT_PROJECT_ID"
    assert set(multi["result"]["authorized_project_ids"]) == {
        "project:sandbox-alpha", "project:sandbox-beta"}
    assert explicit["status"] == "OK"
    assert explicit["project_resolution"]["resolution_method"] == \
        "EXPLICIT_PROJECT_ID"
    assert isolated["status"] == "PROJECT_NOT_FOUND"
    assert exact_identifier not in json.dumps(isolated, ensure_ascii=False)


def test_runtime_diagnostics_are_deterministic_sanitized_and_restart_scoped(
        gateway_world):
    mcp, _gateway = _server(gateway_world)
    initial = mcp._emh_runtime_diagnostics.snapshot()
    assert initial["tools_list_count_since_start"] == 0
    assert initial["tool_call_count_since_start"] == 0
    app = mcp.streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8790",
                    headers=_auth_headers()) as http:
                async with streamable_http_client(
                        "http://127.0.0.1:8790/mcp",
                        http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert len(tools.tools) == 12
                        health = await session.call_tool("emh_health", {})
                        return health.structuredContent

    health = anyio.run(run)
    runtime = health["result"]["mcp_runtime"]
    shapes = health["result"]["mcp_result_shape"]
    shape = shapes["exact_lookup"]
    assert runtime["tool_count"] == 12
    assert runtime["tool_schema_fingerprint"] == \
        initial["tool_schema_fingerprint"]
    assert runtime["tools_list_count_since_start"] >= 1
    assert runtime["tool_call_count_since_start"] >= 1
    assert runtime["host_model_registry_status"] == "UNOBSERVABLE_FROM_EMH"
    assert shape["synthetic_round_trip"] == "PASS"
    assert shape["same_body_source"] is True
    assert shape["structured_content_preserved"] is True
    assert shapes["write_contract"] == {
        "named_section_text_mirror_enabled": True,
        "same_body_source": True,
        "deterministic_json": True,
        "synthetic_round_trip": "PASS",
        "full_section_text_mode": "COMPACT_SECTION_NAVIGATION",
        "full_navigation_check": "PASS",
        "server_can_prove_host_model_visibility": False,
    }
    assert shapes["recall"] == {
        "bounded_model_visible_view_enabled": True,
        "source_derived": True,
        "max_text_bytes": 16384,
        "silent_truncation": False,
        "structured_content_preserved": True,
        "synthetic_view_check": "PASS",
        "server_can_prove_host_model_visibility": False,
    }
    rendered = json.dumps(health, ensure_ascii=False, sort_keys=True)
    assert WEB_CREDENTIAL not in rendered
    assert "Authorization" not in rendered
    assert "tool_arguments" not in rendered

    restarted, _gateway = _server(gateway_world)
    reset = restarted._emh_runtime_diagnostics.snapshot()
    assert reset["gateway_runtime_id"] != initial["gateway_runtime_id"]
    assert reset["tool_schema_fingerprint"] == initial["tool_schema_fingerprint"]
    assert reset["tools_list_count_since_start"] == 0
    assert reset["tool_call_count_since_start"] == 0
