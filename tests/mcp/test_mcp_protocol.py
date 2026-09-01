import anyio
from contextlib import asynccontextmanager
import httpx
import json
import logging
import pytest
import re
import socket
import threading
import time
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
)
from console_runtime.canonical import CanonicalSession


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
    async with httpx.AsyncClient(headers=_auth_headers(credential)) as http:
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

    def fail():
        raise ValueError(sentinel)

    monkeypatch.setattr(_gateway, "write_contract", fail)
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
                                assert body["canonical_effect"] \
                                    == "CANONICAL_COMMITTED"
                                assert body["approved_by"] \
                                    == "EMH_MACHINE_CONTRACT"
                                continue
                            if name == "emh_write_contract":
                                onboarding = body["result"][
                                    "generic_ai_onboarding"]
                                assert onboarding["lifecycle"][0] == "EMH_LOCATE"
                                assert onboarding["lifecycle"].index(
                                    "AUTH_PROBE") < onboarding["lifecycle"].index(
                                        "BOOTSTRAP")
                                assert onboarding["auth_probe"][
                                    "tools_list_establishes_authentication"] is False
                                assert onboarding["receipt_producer_preflight"][
                                    "machine_local_absolute_paths_allowed"] is False
                                assert set(onboarding["secret_injection"]) == {
                                    "LOCAL_ENV_CARRIER", "HOST_UI_SECRET"}
                                assert onboarding["reload"]["vocabulary"] == [
                                    "RELOAD_NOT_REQUIRED", "RELOAD_REQUIRED"]
                                descriptor = onboarding[
                                    "client_adapter_descriptor"]
                                assert "emh_discovery_method" in descriptor["fields"]
                                assert descriptor["form"] == \
                                    "DOCUMENTED_DESCRIPTOR_NOT_CODE_REGISTRY"
                            assert body["status"] in ("OK", "EVIDENCE_GAP"), name
                            assert {
                                "status", "actor", "project", "scope",
                                "canonical_revision", "evidence", "result", "warnings",
                            }.issubset(body), name
                            expected_actor = (
                                {"actor_id": None, "role": "UNAUTHENTICATED"}
                                if name == "emh_write_contract" else
                                {"actor_id": "WEB_CHATGPT", "role": "MCP_CLIENT"})
                            assert body["actor"] == expected_actor

    anyio.run(run)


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
                    expected_actor = (None if name == "emh_write_contract"
                                      else "WEB_CHATGPT")
                    assert body["actor"]["actor_id"] == expected_actor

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
