from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time

import anyio
import asyncio
import httpx
import pytest
from mcp import ClientSession
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
import uvicorn
from mcp.client.stdio import StdioServerParameters, stdio_client


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime.local_connector_profiles import (  # noqa: E402
    LocalConnectorProfile,
)
from console_runtime.stdio_connector import (  # noqa: E402
    CONNECTOR_VERSION, GatewayProxy, LocalConnectorError, _gateway_endpoint,
    _no_redirect_client, build_proxy_server,
)


PROFILE = LocalConnectorProfile(
    version="EMH_LOCAL_CONNECTOR_PROFILE_V1",
    profile_id="synthetic",
    expected_instance_id="EMH_LOCAL_USER_DEFAULT",
    expected_actor_id="SYNTHETIC_ACTOR",
    expected_project_id="project:synthetic",
)



def _confirmation_contract():
    return CallToolResult(content=[],structuredContent={"status":"OK","result":{"receipt_producer":{
        "result_confirmation":{"version":"EMH_RECEIPT_RESULT_QUERY_V1","read_only":True,"resubmit":False}}}})


@pytest.mark.parametrize("available",[False,True])
def test_receipt_confirmation_negotiates_and_never_replays(available):
    calls=[]
    original={"receipt":{"producer_input_version":"EMH_RECEIPT_PRODUCER_INPUT_V1","submission_key":"fixture-key-0001"}}
    final=CallToolResult(content=[TextContent(type="text",text="actual rejection")],
        structuredContent={"ingestion_status":"REJECTED","reason_code":"FIXTURE_REJECTION"},isError=True)
    class Session:
        async def call_tool(self,name,args):
            calls.append((name,args))
            if name=="emh_write_contract":
                return _confirmation_contract() if available else CallToolResult(content=[],structuredContent={"status":"OK","result":{}})
            if args.get("status_only") is True:
                return CallToolResult(content=[], structuredContent={"receipt_result_query_version":"EMH_RECEIPT_RESULT_QUERY_V1",
                    "query_status":"RESOLVED","result":final.structuredContent})
            raise RuntimeError("lost reply")
    proxy=SessionProxy(Session())
    result=anyio.run(lambda:proxy.call_tool("emh_submit_engineering_receipt",original))
    assert sum(name=="emh_submit_engineering_receipt" and args.get("status_only") is not True for name,args in calls)==1
    if available:
        assert result.structuredContent == final.structuredContent
        assert calls[-1][1]=={"receipt":original["receipt"],"status_only":True}
    else:
        assert result.structuredContent["result_state"]=="UNKNOWN"
        assert len(calls)==2


def test_processing_confirmation_is_bounded_and_not_labeled_success():
    calls=[]
    class Session:
        async def call_tool(self,name,args):
            calls.append((name,args))
            if name=="emh_write_contract":return _confirmation_contract()
            if args.get("status_only") is True:
                return CallToolResult(content=[],structuredContent={"receipt_result_query_version":"EMH_RECEIPT_RESULT_QUERY_V1",
                    "query_status":"PENDING","result":{"result_state":"PROCESSING","reason_code":"RECEIPT_PROCESSING"}})
            raise RuntimeError("lost")
    proxy=SessionProxy(Session())
    proxy.confirmation_seconds=.04
    proxy.confirmation_interval=.01
    start=time.monotonic()
    result=anyio.run(lambda:proxy.call_tool("emh_submit_engineering_receipt",
        {"receipt":{"submission_key":"bounded-fixture-key"}}))
    assert time.monotonic()-start<1
    assert result.structuredContent["result_state"]=="PROCESSING"
    assert result.structuredContent["confirmation"]["status"]=="DEADLINE_REACHED"
    assert sum(name=="emh_submit_engineering_receipt" and args.get("status_only") is not True for name,args in calls)==1



@pytest.mark.parametrize("query_reply", [
    {"status":"ACTOR_DISABLED","result":{"reason_code":"ACTOR_DISABLED"}},
    {"result_state":"NOT_SENT","reason_code":"UPSTREAM_UNAVAILABLE"},
])
def test_failed_query_cannot_be_reported_as_the_original_write_outcome(query_reply):
    class Session:
        async def call_tool(self,name,args):
            if name=="emh_write_contract":return _confirmation_contract()
            if args.get("status_only") is True:
                return CallToolResult(content=[],structuredContent=query_reply)
            raise RuntimeError("original reply lost")
    proxy=SessionProxy(Session())
    result=anyio.run(lambda:proxy.call_tool("emh_submit_engineering_receipt",
        {"receipt":{"submission_key":"synthetic-sensitive-key-do-not-echo"}}))
    assert result.structuredContent["result_state"]=="UNKNOWN"
    assert result.structuredContent["reason_code"]=="UPSTREAM_RESULT_UNKNOWN"
    assert result.structuredContent["confirmation"]["status"]=="QUERY_UNAVAILABLE"
    assert "synthetic-sensitive-key-do-not-echo" not in result.model_dump_json()
    assert len(result.structuredContent["confirmation"]["request_digest"])==64


def _tool(name):
    return Tool(name=name, description=name, inputSchema={
        "type": "object", "additionalProperties": True})


class FakeProxy:
    def __init__(self):
        self.tools = [_tool("dynamic_alpha"), _tool("dynamic_beta")]
        self.calls = []

    async def list_tools(self, cursor=None):
        assert cursor is None
        return ListToolsResult(tools=self.tools)

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        body = {
            "semantic": "preserved",
            "authenticated_actor": "SYNTHETIC_ACTOR",
            "received": arguments,
        }
        return CallToolResult(
            content=[TextContent(type="text", text="original-content")],
            structuredContent=body, isError=name == "dynamic_beta")


def _options(server):
    return InitializationOptions(
        server_name="EMH Generic Local STDIO Connector",
        server_version=CONNECTOR_VERSION,
        capabilities=server.get_capabilities(
            NotificationOptions(tools_changed=True), {}),
        instructions=server.instructions)


def test_protocol_initializes_lists_dynamic_tools_and_preserves_result():
    async def scenario():
        proxy = FakeProxy()
        initialized = anyio.Event()
        server = build_proxy_server(proxy, initialized_event=initialized)
        client_send, server_receive = anyio.create_memory_object_stream(20)
        server_send, client_receive = anyio.create_memory_object_stream(20)
        async with client_send, server_receive, server_send, client_receive:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(
                    server.run, server_receive, server_send, _options(server))
                async with ClientSession(client_receive, client_send) as session:
                    initialized_result = await session.initialize()
                    with anyio.fail_after(2):
                        await initialized.wait()
                    listed = await session.list_tools()
                    called = await session.call_tool(
                        "dynamic_beta", {
                            "actor": "CALLER_OVERRIDE",
                            "model": "CALLER_MODEL",
                            "client": "CALLER_CLIENT",
                        })
                tasks.cancel_scope.cancel()
        assert initialized_result.protocolVersion
        assert [item.name for item in listed.tools] == [
            "dynamic_alpha", "dynamic_beta"]
        assert called.content == [
            TextContent(type="text", text="original-content")]
        assert called.structuredContent == {
            "semantic": "preserved",
            "authenticated_actor": "SYNTHETIC_ACTOR",
            "received": {
                "actor": "CALLER_OVERRIDE", "model": "CALLER_MODEL",
                "client": "CALLER_CLIENT",
            },
        }
        assert called.isError is True
        assert proxy.calls == [("dynamic_beta", called.structuredContent[
            "received"])]

    anyio.run(scenario)


def test_real_http_leg_forwards_exact_twelve_tool_surface_and_protected_call():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    upstream = FastMCP(
        "Synthetic EMH Gateway", host="127.0.0.1", port=port,
        streamable_http_path="/mcp", json_response=True, stateless_http=True)
    names = ["emh_actor_context", "synthetic_protected"] + [
        "dynamic_%02d" % index for index in range(10)]
    attestation = {"status": "ATTESTED",
        "protocol": "EMH_EXTERNAL_INGRESS_ATTESTATION_V1",
        "carrier_generation": "1" * 64,
        "runtime_manifest_sha256": "2" * 64,
        "source_commit": "3" * 64, "source_tree": "4" * 64,
        "application_identity_sha256": "5" * 64}
    received_attestations = []

    def register(name):
        async def handler(
                ctx: Context, actor: str | None = None,
                model: str | None = None,
                client: str | None = None) -> dict[str, object]:
            authorization = ctx.request_context.request.headers.get(
                "authorization")
            received_attestations.append({name: ctx.request_context.request.headers.get(name)
                for name in (
                    "x-emh-carrier-generation", "x-emh-ingress-contract",
                    "x-emh-runtime-manifest-sha256", "x-emh-source-commit",
                    "x-emh-source-tree", "x-emh-application-identity-sha256")})
            if authorization != "Bearer SYNTHETIC_OPAQUE_VALUE":
                return {"status": "ACTOR_CREDENTIAL_INVALID", "result": {}}
            if name == "emh_actor_context":
                return {
                    "status": "OK",
                    "result": {
                        "actor": {
                            "actor_id": "SYNTHETIC_ACTOR",
                            "registered": True,
                            "onboarding_status": "ENABLED",
                        },
                        "project_bindings": [{
                            "actor_id": "SYNTHETIC_ACTOR",
                            "project_id": "project:synthetic",
                        }],
                    },
                }
            return {
                "status": "OK",
                "authenticated_actor": "SYNTHETIC_ACTOR",
                "caller_fields_non_authoritative": {
                    "actor": actor, "model": model, "client": client},
            }

        upstream.tool(name=name, structured_output=True)(handler)

    for tool_name in names:
        register(tool_name)
    server = uvicorn.Server(uvicorn.Config(
        upstream.streamable_http_app(), host="127.0.0.1", port=port,
        log_config=None, log_level="critical", access_log=False))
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
        pytest.fail("synthetic Gateway did not become ready")

    async def scenario():
        proxy = GatewayProxy(
            endpoint="http://127.0.0.1:%d/mcp" % port,
            credential="SYNTHETIC_OPAQUE_VALUE", profile=PROFILE,
            carrier_attestation=attestation)
        identity = await proxy.validate_identity()
        listed = await proxy.list_tools()
        called = await proxy.call_tool("synthetic_protected", {
            "actor": "CALLER_OVERRIDE",
            "model": "CALLER_MODEL",
            "client": "CALLER_CLIENT",
        })
        return identity, listed, called

    try:
        identity, listed, called = anyio.run(scenario)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert identity == {
        "status": "READY", "actor_id": "SYNTHETIC_ACTOR",
        "project_id": "project:synthetic"}
    assert len(listed.tools) == 12
    assert received_attestations
    assert all(row["x-emh-runtime-manifest-sha256"] == "2" * 64
               and row["x-emh-carrier-generation"] == "1" * 64
               for row in received_attestations)
    assert {item.name for item in listed.tools} == set(names)
    assert called.isError is False
    assert called.structuredContent["authenticated_actor"] == (
        "SYNTHETIC_ACTOR")
    assert called.structuredContent["caller_fields_non_authoritative"] == {
        "actor": "CALLER_OVERRIDE", "model": "CALLER_MODEL",
        "client": "CALLER_CLIENT"}
    assert called.content


@pytest.mark.parametrize("value", [
    "https://127.0.0.1:8790/mcp",
    "http://localhost:8790/mcp",
    "http://127.0.0.1:8790/other",
    "http://127.0.0.1:8790/mcp?target=other",
    "http://127.0.0.1:8790/mcp#fragment",
    "http://user@127.0.0.1:8790/mcp",
])
def test_gateway_target_is_exact_loopback_locator_only(value):
    with pytest.raises(LocalConnectorError, match="GATEWAY_TARGET_INVALID"):
        _gateway_endpoint({"installed": True, "gateway": value})
    assert _gateway_endpoint({
        "installed": True,
        "gateway": "http://127.0.0.1:8790/mcp",
    }) == "http://127.0.0.1:8790/mcp"


def test_http_client_never_follows_redirects():
    client = _no_redirect_client()
    try:
        assert client.follow_redirects is False
    finally:
        anyio.run(client.aclose)


def test_redirect_does_not_forward_authorization():
    async def scenario():
        seen = []

        async def handler(request):
            seen.append((str(request.url), request.headers.get("authorization")))
            if request.url.host == "127.0.0.1":
                return httpx.Response(
                    307, headers={"Location": "http://localhost:18791/mcp"})
            return httpx.Response(500)

        def factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(
                headers=headers, timeout=timeout, auth=auth,
                follow_redirects=False,
                transport=httpx.MockTransport(handler))

        proxy = GatewayProxy(
            endpoint="http://127.0.0.1:18790/mcp",
            credential="SYNTHETIC_OPAQUE_VALUE", profile=PROFILE,
            http_client_factory=factory)
        with pytest.raises(LocalConnectorError, match="UPSTREAM_UNAVAILABLE"):
            await proxy.list_tools()
        assert len(seen) == 1
        assert seen[0][0] == "http://127.0.0.1:18790/mcp"
        assert seen[0][1] == "Bearer SYNTHETIC_OPAQUE_VALUE"

    anyio.run(scenario)


class SessionProxy(GatewayProxy):
    def __init__(self, session):
        super().__init__(
            endpoint="http://127.0.0.1:18790/mcp",
            credential="SYNTHETIC_OPAQUE_VALUE", profile=PROFILE)
        self.session = session
        self.opened = 0
        self.closed = 0

    @asynccontextmanager
    async def _session(self):
        self.opened += 1
        try:
            yield self.session
        finally:
            self.closed += 1


@pytest.mark.parametrize(("actor_status", "actor", "bindings", "expected"), [
    ("OK", "OTHER_ACTOR", ["project:synthetic"], "PROFILE_ACTOR_MISMATCH"),
    ("OK", "SYNTHETIC_ACTOR", [], "PROJECT_ACCESS_DENIED"),
    ("ACTOR_DISABLED", "SYNTHETIC_ACTOR", [], "ACTOR_DISABLED"),
    ("ACTOR_CREDENTIAL_INVALID", None, [], "ACTOR_CREDENTIAL_INVALID"),
])
def test_identity_and_existing_project_unbound_fail_closed(
        actor_status, actor, bindings, expected):
    class Session:
        async def call_tool(self, _name, _arguments):
            body = {
                "status": actor_status,
                "result": {
                    "actor": {
                        "actor_id": actor,
                        "registered": actor is not None,
                        "onboarding_status": "ENABLED",
                    },
                    "project_bindings": [
                        {"actor_id": actor, "project_id": project_id}
                        for project_id in bindings
                    ],
                },
            }
            return CallToolResult(
                content=[TextContent(
                    type="text", text=json.dumps(body))],
                structuredContent=body, isError=actor_status != "OK")

    proxy = SessionProxy(Session())
    with pytest.raises(LocalConnectorError, match=expected):
        anyio.run(proxy.validate_identity)
    assert proxy.opened == proxy.closed == 1


def test_ambiguous_call_is_sent_once_and_returns_unknown():
    class Session:
        def __init__(self):
            self.calls = 0

        async def call_tool(self, _name, _arguments):
            self.calls += 1
            raise RuntimeError("synthetic interrupted response")

    session = Session()
    proxy = SessionProxy(session)
    result = anyio.run(lambda: proxy.call_tool("receipt.submit", {"id": 1}))

    assert session.calls == 1
    assert proxy.opened == proxy.closed == 1
    assert result.isError is True
    assert result.structuredContent == {
        "result_state": "UNKNOWN",
        "automatic_retry": False,
        "reason_code": "UPSTREAM_RESULT_UNKNOWN",
    }


def test_pre_send_upstream_failure_is_not_mislabeled_as_unknown():
    class UnavailableProxy(GatewayProxy):
        @asynccontextmanager
        async def _session(self):
            raise LocalConnectorError("UPSTREAM_UNAVAILABLE")
            yield

    proxy = UnavailableProxy(
        endpoint="http://127.0.0.1:18790/mcp",
        credential="SYNTHETIC_OPAQUE_VALUE", profile=PROFILE)
    result = anyio.run(lambda: proxy.call_tool("dynamic_alpha", {}))
    assert result.structuredContent == {
        "result_state": "NOT_SENT",
        "automatic_retry": False,
        "reason_code": "UPSTREAM_UNAVAILABLE",
    }


@pytest.mark.parametrize("cleanup_layer", ["http", "session"])
@pytest.mark.parametrize("call_outcome", ["success", "rejection", "lost", "invalid"])
@pytest.mark.parametrize("grouped", [False, True])
def test_cleanup_failure_never_reclassifies_dispatched_call_as_not_sent(
        monkeypatch, cleanup_layer, call_outcome, grouped):
    """Exercise the real _session exception boundary, including task groups."""
    from console_runtime import stdio_connector as connector

    calls = []
    body = {"status": "ACCEPTED" if call_outcome == "success" else "REJECTED"}
    upstream = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body))],
        structuredContent=body, isError=call_outcome == "rejection")

    def fail_cleanup():
        error = RuntimeError("synthetic cleanup failure")
        if grouped:
            raise ExceptionGroup("synthetic transport task group", [error])
        raise error

    @asynccontextmanager
    async def http_session(*_args, **_kwargs):
        try:
            yield (None, None, None)
        finally:
            if cleanup_layer == "http":
                fail_cleanup()

    class Session:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            if cleanup_layer == "session":
                fail_cleanup()

        async def initialize(self):
            pass

        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            if call_outcome == "lost":
                raise RuntimeError("synthetic lost response")
            if call_outcome == "invalid":
                return {"not": "a typed tool result"}
            return upstream

    monkeypatch.setattr(connector, "streamablehttp_client", http_session)
    monkeypatch.setattr(connector, "ClientSession", Session)
    proxy = GatewayProxy(
        endpoint="http://127.0.0.1:1/mcp", credential="SYNTHETIC",
        profile=PROFILE, carrier_attestation={})
    arguments = {"submission_key": "synthetic-stable-identity"}
    result = anyio.run(lambda: proxy.call_tool("receipt.submit", arguments))
    assert calls == [("receipt.submit", arguments)]
    if call_outcome in ("success", "rejection"):
        assert result is upstream
    else:
        assert result.structuredContent == {
            "result_state": "UNKNOWN", "automatic_retry": False,
            "reason_code": "UPSTREAM_RESULT_UNKNOWN",
        }


def test_cancelled_dispatched_call_is_not_swallowed_or_retried():
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            raise asyncio.CancelledError()

    proxy = SessionProxy(Session())
    with pytest.raises(asyncio.CancelledError):
        anyio.run(lambda: proxy.call_tool("receipt.submit", {}))
    assert calls == [("receipt.submit", {})]
    assert proxy.opened == proxy.closed == 1


def test_invalid_call_result_without_cleanup_error_is_unknown():
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return None

    proxy = SessionProxy(Session())
    result = anyio.run(lambda: proxy.call_tool("receipt.submit", {}))
    assert calls == [("receipt.submit", {})]
    assert proxy.opened == proxy.closed == 1
    assert result.structuredContent == {
        "result_state": "UNKNOWN", "automatic_retry": False,
        "reason_code": "UPSTREAM_PROTOCOL_INVALID",
    }


def test_invalid_dispatched_result_is_unknown_over_mcp():
    class InvalidProxy(FakeProxy):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            return {"not": "a typed tool result"}

    async def scenario():
        proxy = InvalidProxy()
        server = build_proxy_server(proxy)
        client_send, server_receive = anyio.create_memory_object_stream(20)
        server_send, client_receive = anyio.create_memory_object_stream(20)
        async with client_send, server_receive, server_send, client_receive:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(
                    server.run, server_receive, server_send, _options(server))
                async with ClientSession(client_receive, client_send) as session:
                    await session.initialize()
                    result = await session.call_tool("dynamic_alpha", {})
                tasks.cancel_scope.cancel()
        assert proxy.calls == [("dynamic_alpha", {})]
        assert result.isError is True
        assert result.structuredContent == {
            "result_state": "UNKNOWN", "automatic_retry": False,
            "reason_code": "UPSTREAM_PROTOCOL_INVALID",
        }

    anyio.run(scenario)


def _composed_child_target():
    artifact_python = os.environ.get("EMH_TEST_ARTIFACT_PYTHON")
    artifact_root = os.environ.get("EMH_TEST_ARTIFACT_ROOT")
    source_override = os.environ.get("EMH_TEST_SOURCE_ROOT")
    if artifact_python:
        assert artifact_root, (
            "EMH_TEST_ARTIFACT_ROOT is required with "
            "EMH_TEST_ARTIFACT_PYTHON")
        assert source_override is None, (
            "EMH_TEST_SOURCE_ROOT cannot be combined with the packaged leg")
        root = Path(artifact_root).resolve(strict=True)
        executable_path = Path(artifact_python).resolve(strict=True)
        try:
            executable_path.relative_to(root)
        except ValueError:
            raise AssertionError(
                "artifact interpreter must be inside EMH_TEST_ARTIFACT_ROOT")
        executable = str(executable_path)
        expected_module = (
            root / "console" / "console_runtime" / "stdio_connector.py")
        source_prefix = ""
    else:
        assert artifact_root is None, (
            "EMH_TEST_ARTIFACT_ROOT requires EMH_TEST_ARTIFACT_PYTHON")
        # This documented default is the candidate checkout containing the test.
        # Callers can bind the same harness to another checkout without copying it.
        root = Path(source_override or WORKSPACE).resolve(strict=True)
        executable = sys.executable
        expected_module = (
            root / "console" / "console_runtime" / "stdio_connector.py")
        source_prefix = "import sys; sys.path[:0] = %r\n" % [
            str(root / "console"), str(root)]
    expected_module = expected_module.resolve(strict=True)
    try:
        expected_module.relative_to(root)
    except ValueError:
        raise AssertionError(
            "expected stdio_connector module must be inside selected root")
    return executable, root, expected_module, source_prefix


_COMPOSED_CHILD_EVIDENCE_PREFIX = "EMH_TEST_CONNECTOR_RUNTIME="


def _assert_composed_child_origin(
        child_stderr_text, expected_module, executable, child_root,
        host_environment, call_before_list):
    evidence_lines = [line for line in child_stderr_text.splitlines()
                      if line.startswith(_COMPOSED_CHILD_EVIDENCE_PREFIX)]
    reports = [json.loads(line.removeprefix(
        _COMPOSED_CHILD_EVIDENCE_PREFIX)) for line in evidence_lines]
    assert len(reports) == 1, (
        "child must expose exactly one stdio_connector runtime report; got %d"
        % len(reports))
    report = reports[0]
    assert report["host_environment"] == host_environment
    assert report["call_before_list"] is call_before_list
    assert Path(report["root"]).resolve(strict=True) == child_root
    assert Path(report["executable"]).resolve(strict=True) == Path(
        executable).resolve(strict=True)
    actual_module = Path(report["origin"]).resolve(strict=True)
    assert actual_module == expected_module, (
        "child stdio_connector origin mismatch: expected %s, got %s"
        % (expected_module, actual_module))


@pytest.mark.parametrize("host_environment", [
    "minimal", "inherited_without_proxy", "poisoned_proxy", "poisoned_tls",
])
@pytest.mark.parametrize("call_before_list", [False, True])
def test_composed_stdio_subprocess_loopback_contract(
        host_environment, call_before_list, tmp_path):
    """Real host pipes, connector identity gate, HTTP and protected result.

    The child uses only synthetic identity material and exposes its imported
    connector path on stderr plus a test-only sidecar before serving MCP. The
    parent requires that path to equal the selected source/artifact module
    before this test can pass. Run these in PowerShell from
    D:\\Engineering-Memory-wt-r4-trae-upstream-recovery.

    TARGETED_4_FILES (candidate source default; expected 111 passed):
      Remove-Item Env:EMH_TEST_SOURCE_ROOT -ErrorAction SilentlyContinue
      Remove-Item Env:EMH_TEST_ARTIFACT_PYTHON -ErrorAction SilentlyContinue
      Remove-Item Env:EMH_TEST_ARTIFACT_ROOT -ErrorAction SilentlyContinue
      & 'D:\\Engineering-Memory\\.venv\\Scripts\\python.exe' -m pytest -q -s `
        tests/mcp/test_stdio_connector.py `
        tests/console/test_local_connector_profiles.py `
        tests/console/test_private_runtime_distribution.py `
        tests/console/test_background_process_windowing.py

    COMPOSED_SOURCE (candidate; emits eight bounded runtime JSON records):
      $env:EMH_TEST_SOURCE_ROOT = 'D:\\Engineering-Memory-wt-r4-trae-upstream-recovery'
      Remove-Item Env:EMH_TEST_ARTIFACT_PYTHON -ErrorAction SilentlyContinue
      Remove-Item Env:EMH_TEST_ARTIFACT_ROOT -ErrorAction SilentlyContinue
      & 'D:\\Engineering-Memory\\.venv\\Scripts\\python.exe' -m pytest -q -s `
        tests/mcp/test_stdio_connector.py::test_composed_stdio_subprocess_loopback_contract

    Set EMH_TEST_SOURCE_ROOT to D:\\Engineering-Memory and rerun the same
    command against original 2590878; poisoned proxy and call-before-list
    cases must produce material failures while retaining the runtime records.

    PACKAGED_COMPOSED (existing candidate artifact; no source injection):
      Remove-Item Env:EMH_TEST_SOURCE_ROOT -ErrorAction SilentlyContinue
      $env:EMH_TEST_ARTIFACT_ROOT = 'C:\\Users\\Administrator\\AppData\\Local\\Temp\\emh-r4-correction-7lpy73mn\\probe-a\\artifact'
      $env:EMH_TEST_ARTIFACT_PYTHON = "$env:EMH_TEST_ARTIFACT_ROOT\\python.exe"
      & 'D:\\Engineering-Memory\\.venv\\Scripts\\python.exe' -m pytest -q -s `
        tests/mcp/test_stdio_connector.py::test_composed_stdio_subprocess_loopback_contract

    Repeat PACKAGED_COMPOSED with EMH_TEST_ARTIFACT_PYTHON set to
    "$env:EMH_TEST_ARTIFACT_ROOT\\pythonw.exe" for the second packaged carrier.
    """
    executable, child_root, expected_module, source_prefix = (
        _composed_child_target())
    upstream = FastMCP(
        "Synthetic composed Gateway", host="127.0.0.1",
        streamable_http_path="/mcp", json_response=True, stateless_http=True)
    observed = []

    def register(name):
        async def handler(ctx: Context) -> dict[str, object]:
            authorized = ctx.request_context.request.headers.get(
                "authorization") == "Bearer SYNTHETIC_COMPOSED_ONLY"
            observed.append((name, authorized))
            if not authorized:
                return {"status": "ACTOR_CREDENTIAL_INVALID"}
            if name == "emh_actor_context":
                return {"status": "OK", "result": {
                    "actor": {"actor_id": "SYNTHETIC_ACTOR",
                              "registered": True,
                              "onboarding_status": "ENABLED"},
                    "project_bindings": [{
                        "actor_id": "SYNTHETIC_ACTOR",
                        "project_id": "project:synthetic"}]}}
            return {"status": "OK", "authenticated_actor": "SYNTHETIC_ACTOR",
                    "sentinel": "composed-result"}
        upstream.tool(name=name, structured_output=True)(handler)

    names = ["emh_actor_context", "synthetic_protected"] + [
        "composed_%02d" % i for i in range(10)]
    for name in names:
        register(name)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        upstream.streamable_http_app(), log_config=None,
        log_level="critical", access_log=False))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    # Bound, non-listening socket guarantees the synthetic proxy is unreachable.
    poison = socket.socket()
    poison.bind(("127.0.0.1", 0))
    code = source_prefix + """
import logging, os, sys
import json
logging.disable(logging.CRITICAL)
if os.environ.get('R4_SYNTHETIC_NO_PROXY_ABSENT') == '1':
    os.environ.pop('NO_PROXY', None)
    os.environ.pop('no_proxy', None)
from console_runtime import stdio_connector as connector
from console_runtime.local_connector_profiles import LocalConnectorProfile
runtime_report = {
    'call_before_list': %r,
    'executable': os.path.realpath(sys.executable),
    'host_environment': %r,
    'origin': os.path.realpath(connector.__file__),
    'root': os.path.realpath(%r),
}
print('EMH_TEST_CONNECTOR_RUNTIME=' + json.dumps(
    runtime_report, sort_keys=True), file=sys.stderr, flush=True)
evidence_path = os.environ.pop('EMH_TEST_CONNECTOR_EVIDENCE_FILE')
with open(evidence_path, 'x', encoding='utf-8') as evidence_file:
    evidence_file.write('EMH_TEST_CONNECTOR_RUNTIME=' + json.dumps(
        runtime_report, sort_keys=True) + '\\n')
profile = LocalConnectorProfile(
    'EMH_LOCAL_CONNECTOR_PROFILE_V1', 'synthetic',
    'EMH_LOCAL_USER_DEFAULT', 'SYNTHETIC_ACTOR', 'project:synthetic')
proxy = connector.GatewayProxy(
    endpoint='http://127.0.0.1:%d/mcp',
    credential='SYNTHETIC_COMPOSED_ONLY', profile=profile)
connector.load_gateway_proxy = lambda profile_id: proxy
raise SystemExit(connector.main(['--profile-id', 'synthetic']))
""" % (call_before_list, host_environment, str(child_root), port)
    relevant = {
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"}
    # Empty overrides also suppress platform proxy discovery in the clean case.
    environment = {key: "" for key in relevant}
    child_evidence_path = tmp_path / "composed-child-evidence.jsonl"
    environment["EMH_TEST_CONNECTOR_EVIDENCE_FILE"] = str(
        child_evidence_path)
    if host_environment == "inherited_without_proxy":
        environment.update({
            key: value for key, value in os.environ.items()
            if key.upper() in {
                "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "TEMP", "TMP",
                "PATH", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}})
    if host_environment == "poisoned_proxy":
        endpoint = "http://127.0.0.1:%d" % poison.getsockname()[1]
        environment.update(HTTP_PROXY=endpoint, HTTPS_PROXY=endpoint,
                           ALL_PROXY=endpoint, NO_PROXY="",
                           R4_SYNTHETIC_NO_PROXY_ABSENT="1")
    if host_environment == "poisoned_tls":
        environment.update(SSL_CERT_FILE="synthetic-missing-ca-file.pem",
                           SSL_CERT_DIR="synthetic-missing-ca-directory",
                           REQUESTS_CA_BUNDLE="synthetic-missing-ca-bundle.pem")

    async def assert_child_origin_before_protocol():
        with anyio.fail_after(5):
            while True:
                try:
                    evidence_text = child_evidence_path.read_text(
                        encoding="utf-8")
                except OSError:
                    evidence_text = ""
                if evidence_text.endswith("\n"):
                    break
                await anyio.sleep(.01)
        _assert_composed_child_origin(
            evidence_text, expected_module, executable, child_root,
            host_environment, call_before_list)

    async def scenario():
        parameters = StdioServerParameters(
            command=executable, args=["-I", "-B", "-c", code],
            env=environment, cwd=child_root)
        with anyio.fail_after(15):
            async with stdio_client(parameters) as (read, write):
                await assert_child_origin_before_protocol()
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    if call_before_list:
                        identity = await session.call_tool(
                            "emh_actor_context", {})
                        assert not identity.isError
                        assert identity.structuredContent["result"][
                            "actor"]["actor_id"] == "SYNTHETIC_ACTOR"
                    listed = await session.list_tools()
                    assert {tool.name for tool in listed.tools} == set(names)
                    called = await session.call_tool("synthetic_protected", {})
                    assert not called.isError
                    assert called.structuredContent == {
                        "status": "OK", "authenticated_actor": "SYNTHETIC_ACTOR",
                        "sentinel": "composed-result"}
                    assert any(json.loads(item.text) == called.structuredContent
                               for item in called.content
                               if isinstance(item, TextContent))
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.started
        anyio.run(scenario)
        assert observed[0] == ("emh_actor_context", True)
        assert observed[-1] == ("synthetic_protected", True)
        assert all(authorized for _, authorized in observed)
    finally:
        poison.close()
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
    assert not thread.is_alive()
