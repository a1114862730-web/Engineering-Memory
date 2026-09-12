from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
import sys
import threading
import time

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
import uvicorn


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

    def register(name):
        async def handler(
                ctx: Context, actor: str | None = None,
                model: str | None = None,
                client: str | None = None) -> dict[str, object]:
            authorization = ctx.request_context.request.headers.get(
                "authorization")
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
            credential="SYNTHETIC_OPAQUE_VALUE", profile=PROFILE)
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
