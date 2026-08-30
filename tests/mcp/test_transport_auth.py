from contextlib import asynccontextmanager
import inspect
import json
import logging
import time

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.middleware.auth_context import get_access_token

from console_runtime.mcp_server import (
    RequestSizeLimitMiddleware, build_mcp_server,
)
import console_runtime.mcp_server as mcp_server_module
from console_runtime.transport_auth import (
    DUAL, LEGACY_FIXED, OAUTH_ONLY, REMOTE_OAUTH,
    LegacyActorAccessToken, VerifiedPrincipalAccessToken,
    TransportAuthError, TransportProfileMiddleware,
    VerifiedTransportPrincipal, normalize_external_issuer,
    normalize_resource,
)
from console_runtime.transport_principal_bindings import (
    TransportPrincipalBindings,
)


ISSUER = "https://issuer.example.test/tenant"
RESOURCE = "https://emh.example.test/mcp"
SCOPE = "emh:mcp"
LEGACY_MATERIAL = "legacy-actor-material-0001"
EXTERNAL_A = "external-material-a-0001"
EXTERNAL_B = "external-material-b-0001"
CANARY = "external-material-never-log-928374"
EXPECTED_TOOLS = {
    "emh_actor_context", "emh_bootstrap", "emh_project_discover",
    "emh_project_context", "emh_recall", "emh_explain",
    "emh_write_contract", "emh_memory_work",
    "emh_submit_engineering_receipt", "emh_relation_work",
    "emh_inspect", "emh_health",
}


class DeterministicVerifier:
    """Test-only external boundary; performs no parsing or network access."""

    def __init__(self, principals):
        self.principals = dict(principals)
        self.calls = []

    async def verify(self, material):
        self.calls.append(material)
        return self.principals.get(material)


def principal(subject, client="client-001", *, issuer=ISSUER,
              resource=RESOURCE, scopes=(SCOPE,), expires_at=None):
    return VerifiedTransportPrincipal(
        transport_profile_id=REMOTE_OAUTH,
        issuer=issuer,
        subject=subject,
        client_id_or_azp=client,
        scopes=scopes,
        expires_at=expires_at or int(time.time()) + 3600,
        resource=resource,
    )


def sdk_world(gateway_world, mode, verifier, *, issuer=ISSUER,
              resource=RESOURCE):
    mcp, gateway = build_mcp_server(
        canonical_root_dir=str(gateway_world["canonical"]),
        run_dir_path=str(gateway_world["run_dir"]),
        readmodel_dir_path=str(gateway_world["readmodel_dir"]),
        delegation_mode="CONFIRM_ON_HIGH_IMPACT",
        host="127.0.0.1", port=8790,
        auth_mode=mode, external_verifier=verifier,
        auth_issuer=issuer, auth_resource=resource,
        auth_required_scope=SCOPE,
    )
    base_app = mcp.streamable_http_app()
    app = RequestSizeLimitMiddleware(
        TransportProfileMiddleware(base_app, mode))
    return mcp, gateway, base_app, app


def register(gateway, actor_id, material=None, *, project=True):
    gateway.actors.register(
        actor_id, credential=material or (actor_id.lower() + "-material-0001"))
    if project:
        gateway.bind_actor_project(actor_id, "project:sandbox-alpha")


def bind(gateway_world, gateway, actor_id, verified):
    store = TransportPrincipalBindings(
        gateway_world["run_dir"], actor_registry=gateway.actors)
    result = store.bind(
        transport_profile_id=verified.transport_profile_id,
        issuer=verified.issuer,
        subject=verified.subject,
        client_id_or_azp=verified.client_id_or_azp,
        actor_id=actor_id)
    return store, result["binding"]


def headers(material, *, external):
    result = {"Authorization": "Bearer " + material}
    if external:
        result["X-EMH-Transport-Profile"] = REMOTE_OAUTH
    return result


@asynccontextmanager
async def session_for(app, material, *, external):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8790",
            headers=headers(material, external=external)) as http:
        async with streamable_http_client(
                "http://127.0.0.1:8790/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


def test_admission_gate_requires_complete_external_boundary_and_safe_defaults(
        gateway_world):
    signature = inspect.signature(build_mcp_server)
    assert signature.parameters["auth_mode"].default == LEGACY_FIXED
    for mode in (DUAL, OAUTH_ONLY):
        with pytest.raises(TransportAuthError) as missing:
            build_mcp_server(
                canonical_root_dir=str(gateway_world["canonical"]),
                run_dir_path=str(gateway_world["run_dir"]),
                readmodel_dir_path=str(gateway_world["readmodel_dir"]),
                auth_mode=mode)
        assert missing.value.code == "EXTERNAL_VERIFIER_REQUIRED"
    with pytest.raises(TransportAuthError) as unknown:
        build_mcp_server(
            canonical_root_dir=str(gateway_world["canonical"]),
            run_dir_path=str(gateway_world["run_dir"]),
            readmodel_dir_path=str(gateway_world["readmodel_dir"]),
            auth_mode="PERMISSIVE")
    assert unknown.value.code == "INVALID_AUTH_MODE"
    verifier = DeterministicVerifier({})
    incomplete = (
        {"auth_issuer": None, "auth_resource": RESOURCE,
         "auth_required_scope": SCOPE},
        {"auth_issuer": ISSUER, "auth_resource": None,
         "auth_required_scope": SCOPE},
        {"auth_issuer": ISSUER, "auth_resource": RESOURCE,
         "auth_required_scope": None},
    )
    for values in incomplete:
        with pytest.raises((TransportAuthError, ValueError, TypeError)):
            build_mcp_server(
                canonical_root_dir=str(gateway_world["canonical"]),
                run_dir_path=str(gateway_world["run_dir"]),
                readmodel_dir_path=str(gateway_world["readmodel_dir"]),
                auth_mode=DUAL, external_verifier=verifier, **values)
    main_source = inspect.getsource(mcp_server_module.main)
    assert "external_verifier" not in main_source
    assert "DeterministicVerifier" not in inspect.getsource(
        mcp_server_module)


def test_sdk_metadata_challenge_scope_and_policy_validation(gateway_world):
    values = {
        EXTERNAL_A: principal("subject-a"),
        "wrong-issuer": principal(
            "subject-a", issuer="https://wrong.example.test"),
        "wrong-resource": principal(
            "subject-a", resource="https://wrong.example.test/mcp"),
        "expired": principal("subject-a", expires_at=int(time.time()) - 1),
        "insufficient": principal("subject-a", scopes=("other:scope",)),
    }
    verifier = DeterministicVerifier(values)
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier)
    register(gateway, "ACTOR_A")
    bind(gateway_world, gateway, "ACTOR_A", values[EXTERNAL_A])

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790") as client:
                metadata = await client.get(
                    "/.well-known/oauth-protected-resource/mcp")
                missing = await client.post("/mcp")
                assert metadata.status_code == 200
                assert metadata.json()["authorization_servers"] == [ISSUER]
                assert metadata.json()["scopes_supported"] == [SCOPE]
                assert missing.status_code == 401
                assert "resource_metadata=" in missing.headers["www-authenticate"]

                for material in ("wrong-issuer", "wrong-resource", "expired"):
                    rejected = await client.post(
                        "/mcp", headers=headers(material, external=True))
                    assert rejected.status_code == 401, material
                insufficient = await client.post(
                    "/mcp", headers=headers("insufficient", external=True))
                assert insufficient.status_code == 403
                assert "insufficient_scope" in insufficient.headers[
                    "www-authenticate"]

    anyio.run(run)


@pytest.mark.parametrize("normalizer", (
    normalize_external_issuer, normalize_resource,
))
@pytest.mark.parametrize("invalid", (
    "http://issuer.example.test/tenant",
    "https://issuer .example.test/tenant",
    "https://issuer.\texample.test/tenant",
    "https://*.example.test/tenant",
    "https://user@example.test/tenant",
    "https://user:password@example.test/tenant",
    "https://issuer.example.test:not-a-port/tenant",
    "https://[::1/tenant",
    "https://issuer.example.test/tenant?query=1",
    "https://issuer.example.test/tenant#fragment",
))
def test_external_urls_reject_malformed_authority(normalizer, invalid):
    with pytest.raises(TransportAuthError):
        normalizer(invalid)


def test_metadata_verifier_and_binding_share_canonical_config(gateway_world):
    configured_issuer = "HTTPS://ISSUER.EXAMPLE.TEST:443/tenant"
    configured_resource = "HTTPS://EMH.EXAMPLE.TEST:443/mcp"
    verified = principal("subject-canonical")
    verifier = DeterministicVerifier({EXTERNAL_A: verified})
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier,
        issuer=configured_issuer, resource=configured_resource)
    register(gateway, "ACTOR_CANONICAL")
    store, _binding = bind(
        gateway_world, gateway, "ACTOR_CANONICAL", verified)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790") as client:
                metadata = await client.get(
                    "/.well-known/oauth-protected-resource/mcp")
                assert metadata.status_code == 200
                assert metadata.json()["authorization_servers"] == [ISSUER]
                assert metadata.json()["resource"] == RESOURCE
            async with session_for(
                    app, EXTERNAL_A, external=True) as session:
                actor = await session.call_tool("emh_actor_context", {})
                assert actor.structuredContent["actor"]["actor_id"] \
                    == "ACTOR_CANONICAL"

    anyio.run(run)
    assert store.list()[0]["normalized_issuer"] == ISSUER
    assert normalize_external_issuer(ISSUER + "/") == ISSUER + "/"


def test_dual_ambiguous_or_unknown_profile_fails_before_any_verifier(
        gateway_world, monkeypatch):
    verifier = DeterministicVerifier({})
    _mcp, gateway, base_app, app = sdk_world(gateway_world, DUAL, verifier)
    legacy_calls = []
    monkeypatch.setattr(
        gateway.actors, "authenticate",
        lambda material: legacy_calls.append(material))

    async def request(raw_headers):
        scope = {
            "type": "http", "asgi": {"version": "3.0"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/mcp", "raw_path": b"/mcp", "query_string": b"",
            "root_path": "", "headers": raw_headers,
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8790),
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["status"]

    async def run():
        async with base_app.router.lifespan_context(base_app):
            unknown = await request([
                (b"x-emh-transport-profile", b"UNKNOWN"),
                (b"authorization", b"Bearer opaque")])
            duplicate = await request([
                (b"x-emh-transport-profile", b"REMOTE_OAUTH"),
                (b"x-emh-transport-profile", b"REMOTE_LEGACY"),
                (b"authorization", b"Bearer opaque")])
        return unknown, duplicate

    assert anyio.run(run) == (400, 400)
    assert legacy_calls == []
    assert verifier.calls == []


def test_dual_routes_material_once_and_preserves_legacy_and_external_actors(
        gateway_world, monkeypatch):
    external = principal("subject-a")
    verifier = DeterministicVerifier({EXTERNAL_A: external})
    mcp, gateway, base_app, app = sdk_world(gateway_world, DUAL, verifier)
    register(gateway, "WEB_CHATGPT", LEGACY_MATERIAL)
    register(gateway, "ACTOR_A")
    bind(gateway_world, gateway, "ACTOR_A", external)
    legacy_calls = []
    original_authenticate = gateway.actors.authenticate

    def tracked(material):
        legacy_calls.append(material)
        return original_authenticate(material)

    monkeypatch.setattr(gateway.actors, "authenticate", tracked)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            async with session_for(
                    app, LEGACY_MATERIAL, external=False) as legacy_session:
                tools = await legacy_session.list_tools()
                assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS
                legacy = await legacy_session.call_tool(
                    "emh_actor_context", {})
            async with session_for(
                    app, EXTERNAL_A, external=True) as external_session:
                external_result = await external_session.call_tool(
                    "emh_actor_context", {})
                bootstrap = await external_session.call_tool(
                    "emh_bootstrap", {"project_id": "project:sandbox-alpha"})
        return (legacy.structuredContent, external_result.structuredContent,
                bootstrap.structuredContent)

    legacy, external_result, bootstrap = anyio.run(run)
    assert legacy["actor"]["actor_id"] == "WEB_CHATGPT"
    assert external_result["actor"]["actor_id"] == "ACTOR_A"
    assert external_result["result"]["actor"]["actor_id"] == "ACTOR_A"
    assert bootstrap["status"] in (
        "ENGINEERING_CONTEXT_READY", "ENGINEERING_CONTEXT_NOT_READY")
    assert bootstrap.get("project", {}).get("project_id") \
        == "project:sandbox-alpha"
    assert legacy_calls and set(legacy_calls) == {LEGACY_MATERIAL}
    assert verifier.calls and set(verifier.calls) == {EXTERNAL_A}
    assert EXTERNAL_A not in legacy_calls
    assert LEGACY_MATERIAL not in verifier.calls
    assert get_access_token() is None
    assert len(anyio.run(mcp.list_tools)) == 12


def test_oauth_binding_and_actor_gates_are_request_current(gateway_world):
    external = principal("subject-a")
    unknown = principal("subject-unknown", client="client-unknown")
    verifier = DeterministicVerifier({EXTERNAL_A: external, EXTERNAL_B: unknown})
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier)
    register(gateway, "ACTOR_A", project=False)
    store, binding = bind(gateway_world, gateway, "ACTOR_A", external)

    async def call(material, tool, arguments):
        async with session_for(app, material, external=True) as session:
            result = await session.call_tool(tool, arguments)
            return result.structuredContent

    async def run():
        async with base_app.router.lifespan_context(base_app):
            actor = await call(EXTERNAL_A, "emh_actor_context", {})
            no_membership = await call(
                EXTERNAL_A, "emh_project_context",
                {"project_id": "project:sandbox-alpha"})
            unknown_binding = await call(
                EXTERNAL_B, "emh_actor_context", {})
            store.set_enabled(binding["binding_id"], False)
            disabled_binding = await call(
                EXTERNAL_A, "emh_actor_context", {})
            store.set_enabled(binding["binding_id"], True)
            gateway.actors.set_enabled("ACTOR_A", False)
            disabled_actor = await call(
                EXTERNAL_A, "emh_actor_context", {})
        return (actor, no_membership, unknown_binding,
                disabled_binding, disabled_actor)

    actor, no_membership, unknown_binding, disabled_binding, disabled_actor = \
        anyio.run(run)
    assert actor["result"]["actor"]["actor_id"] == "ACTOR_A"
    assert no_membership["status"] == "ACTOR_NOT_BOUND"
    assert unknown_binding["status"] == "TRANSPORT_BINDING_NOT_FOUND"
    assert disabled_binding["status"] == "TRANSPORT_BINDING_DISABLED"
    assert disabled_actor["status"] == "ACTOR_DISABLED"
    assert not (gateway_world["run_dir"] / "actor-project-bindings.json").exists()


def test_subject_equal_to_actor_name_never_auto_binds(gateway_world):
    forged = principal("ACTOR_A", client="forged-client")
    verifier = DeterministicVerifier({EXTERNAL_A: forged})
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier)
    register(gateway, "ACTOR_A")

    async def run():
        async with base_app.router.lifespan_context(base_app):
            async with session_for(app, EXTERNAL_A, external=True) as session:
                result = await session.call_tool("emh_actor_context", {})
                return result.structuredContent

    assert anyio.run(run)["status"] == "TRANSPORT_BINDING_NOT_FOUND"


def test_concurrent_principals_do_not_cross_requests_or_leak_material(
        gateway_world, caplog):
    pa = principal("subject-a", client="client-a")
    pb = principal("subject-b", client="client-b")
    verifier = DeterministicVerifier({EXTERNAL_A: pa, EXTERNAL_B: pb,
                                      CANARY: None})
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier)
    register(gateway, "ACTOR_A")
    register(gateway, "ACTOR_B")
    bind(gateway_world, gateway, "ACTOR_A", pa)
    bind(gateway_world, gateway, "ACTOR_B", pb)
    caplog.set_level(logging.INFO)
    results = {}

    async def one(material, expected):
        async with session_for(app, material, external=True) as session:
            await anyio.sleep(0)
            value = await session.call_tool("emh_actor_context", {})
            results[material] = value.structuredContent["actor"]["actor_id"]
            assert results[material] == expected

    async def run():
        async with base_app.router.lifespan_context(base_app):
            async with anyio.create_task_group() as group:
                group.start_soon(one, EXTERNAL_A, "ACTOR_A")
                group.start_soon(one, EXTERNAL_B, "ACTOR_B")

    anyio.run(run)
    assert results == {EXTERNAL_A: "ACTOR_A", EXTERNAL_B: "ACTOR_B"}
    assert get_access_token() is None
    assert EXTERNAL_A not in caplog.text
    assert EXTERNAL_B not in caplog.text
    assert CANARY not in caplog.text
    for path in gateway_world["run_dir"].rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert EXTERNAL_A.encode() not in raw
            assert EXTERNAL_B.encode() not in raw
            assert CANARY.encode() not in raw


def test_oauth_only_never_sends_legacy_material_to_actor_verifier(
        gateway_world, monkeypatch):
    verifier = DeterministicVerifier({})
    _mcp, gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, verifier)
    legacy_calls = []
    monkeypatch.setattr(
        gateway.actors, "authenticate",
        lambda material: legacy_calls.append(material))

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790") as client:
                result = await client.post(
                    "/mcp", headers=headers(LEGACY_MATERIAL, external=False))
                assert result.status_code == 401

    anyio.run(run)
    assert legacy_calls == []
    assert verifier.calls == [LEGACY_MATERIAL]


def test_external_verifier_exception_cannot_expose_material(
        gateway_world, caplog):
    class RejectingVerifier:
        async def verify(self, material):
            raise RuntimeError("verifier rejected " + material)

    _mcp, _gateway, base_app, app = sdk_world(
        gateway_world, OAUTH_ONLY, RejectingVerifier())
    caplog.set_level(logging.DEBUG)

    async def run():
        async with base_app.router.lifespan_context(base_app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8790") as client:
                result = await client.post(
                    "/mcp", headers=headers(CANARY, external=True))
                assert result.status_code == 401
                assert CANARY not in result.text

    anyio.run(run)
    assert CANARY not in caplog.text


def test_sdk_carrier_normal_serialization_omits_raw_material():
    legacy = LegacyActorAccessToken(
        token=CANARY, client_id="EMH_LEGACY_FIXED", scopes=[SCOPE],
        resource=RESOURCE, transport_profile_id="REMOTE_LEGACY",
        actor_id="ACTOR_A")
    external = VerifiedPrincipalAccessToken(
        token=CANARY, client_id="client-a", scopes=[SCOPE],
        expires_at=int(time.time()) + 60, resource=RESOURCE,
        transport_profile_id=REMOTE_OAUTH, issuer=ISSUER,
        subject="subject-a", client_id_or_azp="client-a")
    for carrier in (legacy, external):
        assert carrier.token == CANARY
        assert CANARY not in repr(carrier)
        assert CANARY not in str(carrier)
        assert CANARY not in json.dumps(carrier.model_dump())
        assert CANARY not in carrier.model_dump_json()
