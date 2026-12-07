"""Generic STDIO MCP connector to the authenticated loopback EMH Gateway."""
import argparse
import hashlib
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server import Server
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError
from mcp.types import (CallToolResult, ErrorData, ListToolsRequest,
                       ListToolsResult, TextContent)

from .local_connector_profiles import (
    LocalConnectorProfileError, LocalConnectorProfileStore,
    credential_target,
)
from .generation_convergence import (
    attestation_headers, runtime_manifest_attestation,
)
from .mcp_server import read_discovery_locator
from .windows_credentials import (
    WindowsCredentialError, WindowsCredentialManager,
)


CONNECTOR_VERSION = "1.0"
_KNOWN_AUTH_FAILURES = frozenset({
    "ACTOR_CREDENTIAL_INVALID", "ACTOR_DISABLED",
    "ACTOR_CREDENTIAL_REQUIRED",
})


_DELIVERY_LOG = logging.getLogger("emh.connector.receipt_delivery")


class LocalConnectorError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _gateway_endpoint(locator):
    if not isinstance(locator, dict) or locator.get("installed") is not True:
        raise LocalConnectorError(locator.get(
            "reason_code", "EMH_LOCATOR_NOT_AVAILABLE"))
    value = locator.get("gateway")
    parsed = urlsplit(value) if isinstance(value, str) else None
    if (parsed is None or parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.path != "/mcp" or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None
            or parsed.port is None):
        raise LocalConnectorError("GATEWAY_TARGET_INVALID")
    return value


def _no_redirect_client(headers=None, timeout=None, auth=None):
    # The locator permits only loopback; host proxy/TLS settings must not
    # reroute or prevent this authenticated local transport.
    return httpx.AsyncClient(
        headers=headers, timeout=timeout, auth=auth, follow_redirects=False,
        trust_env=False)


def _semantic_body(result):
    body = result.structuredContent
    if isinstance(body, dict):
        return body
    for item in result.content:
        if isinstance(item, TextContent):
            try:
                value = json.loads(item.text)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                return value
    return None


def _error_result(body):
    text = json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent=body, isError=True)


class GatewayProxy:
    """One fixed credential and locator-bound Gateway; no caller target input."""

    def __init__(self, *, endpoint, credential, profile,
                 http_client_factory=_no_redirect_client,
                 carrier_attestation=None, confirmation_seconds=60,
                 confirmation_interval=0.5):
        self.endpoint = endpoint
        self.credential = credential
        self.profile = profile
        self.http_client_factory = http_client_factory
        self.confirmation_seconds = confirmation_seconds
        self.confirmation_interval = confirmation_interval
        self.carrier_attestation = (runtime_manifest_attestation()
                                    if carrier_attestation is None
                                    else carrier_attestation)

    @asynccontextmanager
    async def _session(self):
        try:
            async with streamablehttp_client(
                    self.endpoint,
                    headers={"Authorization": "Bearer " + self.credential,
                             **attestation_headers(self.carrier_attestation)},
                    timeout=30, sse_read_timeout=30,
                    httpx_client_factory=self.http_client_factory) as streams:
                async with ClientSession(
                        streams[0], streams[1],
                        read_timeout_seconds=timedelta(seconds=30)) as session:
                    await session.initialize()
                    yield session
        except LocalConnectorError:
            raise
        except httpx.HTTPStatusError as exc:
            code = ("ACTOR_CREDENTIAL_INVALID"
                    if exc.response.status_code in (401, 403)
                    else "UPSTREAM_UNAVAILABLE")
            raise LocalConnectorError(code) from exc
        except Exception as exc:
            raise LocalConnectorError("UPSTREAM_UNAVAILABLE") from exc

    async def validate_identity(self):
        async with self._session() as session:
            result = await session.call_tool("emh_actor_context", {})
        body = _semantic_body(result)
        status = body.get("status") if isinstance(body, dict) else None
        if status in _KNOWN_AUTH_FAILURES:
            raise LocalConnectorError(status)
        actor = ((body.get("result") or {}).get("actor")
                 if isinstance(body, dict) else None)
        if (result.isError or status != "OK" or not isinstance(actor, dict)
                or actor.get("registered") is not True):
            raise LocalConnectorError("ACTOR_CREDENTIAL_INVALID")
        if actor.get("onboarding_status") != "ENABLED":
            raise LocalConnectorError("ACTOR_DISABLED")
        if actor.get("actor_id") != self.profile.expected_actor_id:
            raise LocalConnectorError("PROFILE_ACTOR_MISMATCH")
        bindings = (body.get("result") or {}).get("project_bindings") or []
        if not any(
                isinstance(item, dict)
                and item.get("actor_id") == self.profile.expected_actor_id
                and item.get("project_id") == self.profile.expected_project_id
                for item in bindings):
            raise LocalConnectorError("PROJECT_ACCESS_DENIED")
        return {"status": "READY", "actor_id": actor["actor_id"],
                "project_id": self.profile.expected_project_id}

    async def list_tools(self, cursor=None):
        async with self._session() as session:
            return await session.list_tools(cursor=cursor)

    async def _call_once(self, name, arguments):
        call_started = False
        result = None
        try:
            async with self._session() as session:
                # Context exit can fail too, including an ExceptionGroup from
                # the HTTP transport. Track dispatch outside that boundary.
                call_started = True
                try:
                    result = await session.call_tool(name, arguments)
                except Exception as exc:
                    raise LocalConnectorError(
                        "UPSTREAM_RESULT_UNKNOWN") from exc
        except LocalConnectorError as exc:
            # A received tool result remains authoritative if cleanup fails.
            # Preserve rejections and errors just as exactly as successes.
            if isinstance(result, CallToolResult):
                return result
            if call_started:
                return _error_result({
                    "result_state": "UNKNOWN",
                    "automatic_retry": False,
                    "reason_code": "UPSTREAM_RESULT_UNKNOWN",
                })
            return _error_result({
                "result_state": "NOT_SENT",
                "automatic_retry": False,
                "reason_code": exc.code,
            })
        if not isinstance(result, CallToolResult):
            return _error_result({
                "result_state": "UNKNOWN",
                "automatic_retry": False,
                "reason_code": "UPSTREAM_PROTOCOL_INVALID",
            })
        return result

    async def call_tool(self, name, arguments):
        is_submit = (name == "emh_submit_engineering_receipt" and isinstance(arguments, dict)
                     and arguments.get("status_only") is not True)
        timed = is_submit and os.environ.get("EMH_PIPELINE_TELEMETRY") == "1"
        if timed:
            started = time.perf_counter()
        result = await self._call_once(name, arguments)
        if not is_submit:
            return result
        if timed:
            first_ms = round((time.perf_counter() - started) * 1000)
        body = _semantic_body(result)
        state = body.get("result_state") if isinstance(body, dict) else None
        if state == "UNKNOWN":
            result, confirmed = await self._confirm_receipt(name, arguments.get("receipt"), result)
            route = "STATUS_CONFIRMED" if confirmed else "UNRESOLVED"
        else:
            route = "NOT_SENT" if state == "NOT_SENT" else "DIRECT"
        if timed:
            total_ms = round((time.perf_counter() - started) * 1000)
            _DELIVERY_LOG.info("EMH_RECEIPT_DELIVERY route=%s submit_ms=%d confirmation_ms=%d elapsed_ms=%d",
                               route, first_ms, total_ms - first_ms if state == "UNKNOWN" else 0, total_ms)
        return result

    async def _confirm_receipt(self, name, source, result):
        if not isinstance(source, dict) or not (source.get("receipt_version") == "EMH_ENGINEERING_FACT_RECEIPT_V1" or source.get("submission_key")):
            return result, False
        # Never send a status flag to an old server: older input parsers might
        # ignore unknown fields and accidentally execute a second submission.
        deadline = time.monotonic() + self.confirmation_seconds
        try:
            with anyio.move_on_after(max(0, deadline-time.monotonic())) as negotiation:
                contract = await self._call_once("emh_write_contract", {"section": "RECEIPT_PRODUCER"})
                contract_body = _semantic_body(contract) or {}
                capability = ((contract_body.get("result") or {}).get("receipt_producer") or {}).get("result_confirmation") or {}
                supported = (not contract.isError and contract_body.get("status") == "OK"
                             and capability.get("version") == "EMH_RECEIPT_RESULT_QUERY_V1"
                             and capability.get("read_only") is True
                             and capability.get("resubmit") is False)
            if negotiation.cancel_called or not supported:
                return result, False
        except LocalConnectorError:
            return result, False
        last = result
        confirmation_status = "DEADLINE_REACHED"
        while time.monotonic() < deadline:
            with anyio.move_on_after(max(0, deadline-time.monotonic())) as query_scope:
                observed = await self._call_once(name, {"receipt": source, "status_only": True})
            if query_scope.cancel_called:
                break
            confirmation = _semantic_body(observed) or {}
            if (observed.isError or confirmation.get("receipt_result_query_version") != "EMH_RECEIPT_RESULT_QUERY_V1"
                    or not isinstance(confirmation.get("result"), dict)):
                # A rejected/failed query says nothing about the earlier write.
                # Never present a query authentication failure as its outcome.
                confirmation_status = "QUERY_UNAVAILABLE"
                break
            original = confirmation["result"]
            if confirmation.get("query_status") == "RESOLVED":
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(original, ensure_ascii=False))],
                                      structuredContent=original, isError=False), True
            state = original.get("result_state")
            if state in ("PROCESSING", "CONFIRMING", "UNRESOLVED"):
                last = _error_result(original)
            await anyio.sleep(min(self.confirmation_interval, max(0, deadline-time.monotonic())))
        last_body = _semantic_body(last) or {}
        return _error_result({
            "result_state": last_body.get("result_state", "UNKNOWN"),
            "reason_code": last_body.get("reason_code", "UPSTREAM_RESULT_UNKNOWN"),
            "automatic_retry": False,
            "confirmation": {"status": confirmation_status, "read_only": True,
                             "request_digest": hashlib.sha256(json.dumps(
                                 source, sort_keys=True, ensure_ascii=False,
                                 separators=(",", ":")).encode("utf8")).hexdigest()},
        }), False


def build_proxy_server(proxy, *, initialized_event=None):
    server = Server(
        "EMH Generic Local STDIO Connector", version=CONNECTOR_VERSION,
        instructions=(
            "Transport-only proxy to the authenticated loopback EMH Gateway."
        ))

    @server.list_tools()
    async def list_tools(request: ListToolsRequest):
        try:
            cursor = (None if request is None or request.params is None
                      else request.params.cursor)
            result = await proxy.list_tools(cursor)
        except LocalConnectorError as exc:
            raise McpError(ErrorData(code=-32001, message=exc.code)) from exc
        if not isinstance(result, ListToolsResult):
            raise McpError(ErrorData(
                code=-32001, message="UPSTREAM_PROTOCOL_INVALID"))
        return result

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        result = await proxy.call_tool(name, arguments)
        if not isinstance(result, CallToolResult):
            return _error_result({
                "result_state": "UNKNOWN",
                "automatic_retry": False,
                "reason_code": "UPSTREAM_PROTOCOL_INVALID",
            })
        return result

    if initialized_event is not None:
        from mcp.types import InitializedNotification

        async def initialized(_notification):
            initialized_event.set()

        server.notification_handlers[InitializedNotification] = initialized

    return server


def load_gateway_proxy(profile_id, *, profile_store=None,
                       credential_manager=None, locator_path=None,
                       http_client_factory=_no_redirect_client):
    store = profile_store or LocalConnectorProfileStore()
    manager = credential_manager or WindowsCredentialManager()
    try:
        profile = store.load(profile_id)
        locator = read_discovery_locator(locator_path=locator_path)
        if locator.get("instance_id") != profile.expected_instance_id:
            raise LocalConnectorError("INSTANCE_MISMATCH")
        endpoint = _gateway_endpoint(locator)
        credential = manager.read(credential_target(profile))
    except (LocalConnectorProfileError, WindowsCredentialError) as exc:
        raise LocalConnectorError(exc.code) from exc
    return GatewayProxy(
        endpoint=endpoint, credential=credential, profile=profile,
        http_client_factory=http_client_factory)


async def validate_and_store_credential(
        profile_id, credential, *, replace=False, profile_store=None,
        credential_manager=None, locator_path=None,
        http_client_factory=_no_redirect_client):
    store = profile_store or LocalConnectorProfileStore()
    manager = credential_manager or WindowsCredentialManager()
    try:
        profile = store.load(profile_id)
    except LocalConnectorProfileError as exc:
        raise LocalConnectorError(exc.code) from exc
    locator = read_discovery_locator(locator_path=locator_path)
    if locator.get("instance_id") != profile.expected_instance_id:
        raise LocalConnectorError("INSTANCE_MISMATCH")
    proxy = GatewayProxy(
        endpoint=_gateway_endpoint(locator), credential=credential,
        profile=profile, http_client_factory=http_client_factory)
    await proxy.validate_identity()
    try:
        return manager.write(
            credential_target(profile), credential, replace=replace)
    except WindowsCredentialError as exc:
        raise LocalConnectorError(exc.code) from exc


async def _serve(profile_id):
    proxy = load_gateway_proxy(profile_id)
    await proxy.validate_identity()
    server = build_proxy_server(proxy)
    options = InitializationOptions(
        server_name="EMH Generic Local STDIO Connector",
        server_version=CONNECTOR_VERSION,
        capabilities=server.get_capabilities(
            NotificationOptions(tools_changed=True), {}),
        instructions=server.instructions,
    )
    async with stdio_server() as streams:
        await server.run(streams[0], streams[1], options)


def main(argv=None):
    if os.environ.get("EMH_PIPELINE_TELEMETRY") == "1":
        _DELIVERY_LOG.setLevel(logging.INFO)
        if not _DELIVERY_LOG.hasHandlers():
            _DELIVERY_LOG.addHandler(logging.StreamHandler(sys.stderr))
    parser = argparse.ArgumentParser(prog="emh-stdio-connector")
    parser.add_argument("--profile-id", required=True)
    args = parser.parse_args(argv)
    try:
        anyio.run(_serve, args.profile_id)
    except LocalConnectorError as exc:
        print(json.dumps({"status": "BLOCKED", "reason_code": exc.code},
                         sort_keys=True), file=sys.stderr)
        return 2
    finally:
        args.profile_id = None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
