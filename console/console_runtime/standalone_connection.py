"""Read-only access checks for the default run directory of a standalone workspace."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re

from .distribution import validate_discovery_locator
from .paths import ResolvedEmhRoots
from .setup import StateGenesisError, _read_verified_single_object, require_private_posix_workspace


def _blocked(reason, **details):
    hints = {
        "EMH_LOCATOR_NOT_AVAILABLE": "核对工作区路径，启动本地网关后重试。",
        "GATEWAY_UNAVAILABLE": "检查网关是否运行，核对当前工作区和端口。",
        "ACTOR_CREDENTIAL_INVALID": "请使用此工作区对应的身份凭据。",
        "PROJECT_ACCESS_DENIED": "核对项目编号和当前身份的项目授权。",
        "READ_ONLY": "当前连接只读。请让工作区所有者核对写入授权和启动参数。",
        "CLI_ENTRY_MISSING": "原程序路径已失效。请在当前安装环境重新启动网关并更新客户端配置。",
    }
    if reason in hints:
        details["next_step"] = hints[reason]
    return {"status": "BLOCKED", "reason_code": reason, **details}


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError
    return record


def _endpoint(state_root):
    # Only check cli_entry metadata. Never run the declared path or consult the
    # machine-level locator, an environment override or a caller-provided URL.
    if state_root is None:
        return None, _blocked("STATE_ROOT_REQUIRED")
    try:
        root = Path(state_root).absolute()
        if root.as_posix().startswith("//") or ".." in root.parts:
            raise ValueError
        path = root / "run" / "discovery.json"
        with ExitStack() as guards:
            if os.name == "nt":
                from .windows_installation import path_guard
                guards.enter_context(path_guard(path.parent))
            else:
                routes = ResolvedEmhRoots.resolve(
                    state_root=root, install_root=root / "install", resource_root=root / "resource")
                require_private_posix_workspace(routes)
                if root.is_symlink() or path.parent.is_symlink():
                    raise ValueError
            raw, _ = _read_verified_single_object(
                path, max_bytes=32768, code="EMH_LOCATOR_INVALID")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        state, record, _ = validate_discovery_locator(value)
        if state != "VALID" or not record["gateway"].isascii():
            raise ValueError
        entry = Path(record["cli_entry"])
        if (not entry.is_absolute() or entry.as_posix().startswith("//")
                or ".." in entry.parts or "\x00" in record["cli_entry"]):
            raise ValueError
        if not entry.is_file():
            return None, _blocked("CLI_ENTRY_MISSING")
        # Never resolve 'localhost' via DNS for a request bearing a credential.
        return record["gateway"].replace("localhost", "127.0.0.1"), None
    except FileNotFoundError:
        return None, _blocked("EMH_LOCATOR_NOT_AVAILABLE")
    except StateGenesisError as exc:
        return None, _blocked(exc.code)
    except Exception as exc:
        # Includes native ACL and reparse-point errors. Do not echo file content.
        if getattr(exc, "winerror", None) in (2, 3):
            return None, _blocked("EMH_LOCATOR_NOT_AVAILABLE")
        return None, _blocked("EMH_LOCATOR_INVALID")


def vscode_config(state_root):
    url, error = _endpoint(state_root)
    if error:
        return error
    return {
        "inputs": [{"id": "emhToken", "type": "promptString",
                    "description": "EMH actor credential", "password": True}],
        "servers": {"engineering-memory": {
            "type": "http", "url": url,
            "headers": {"Authorization": "Bearer ${input:emhToken}"},
        }},
    }


async def _check(client, project_id):
    context = await client.call_tool("emh_actor_context", {})
    body = context.structuredContent or {}
    if body.get("status") in ("ACTOR_CREDENTIAL_REQUIRED", "ACTOR_CREDENTIAL_INVALID",
                              "ACTOR_NOT_REGISTERED", "ACTOR_DISABLED"):
        return _blocked(body["status"])
    if context.isError or body.get("status") != "OK":
        return _blocked("ACTOR_CONTEXT_UNAVAILABLE")
    result = body["result"]
    actor = result["actor"]
    actor_id = actor["actor_id"]
    if (actor.get("registered") is not True or actor.get("onboarding_status") != "ENABLED"
            or not isinstance(actor_id, str) or not re.fullmatch("[A-Z][A-Z0-9_]{1,63}", actor_id)
            or actor_id != body["actor"]["actor_id"]):
        return _blocked("ACTOR_CONTEXT_INVALID")
    projects = {item["project_id"] for item in result["project_bindings"]
                if item.get("actor_id") == actor_id and isinstance(item.get("project_id"), str)
                and item["project_id"].startswith("project:") and item["project_id"].isprintable()
                and len(item["project_id"]) <= 128}
    if project_id is None and len(projects) > 1:
        return _blocked("PROJECT_CONTEXT_REQUIRED", actor_id=actor_id)
    if project_id is None and projects:
        project_id = next(iter(projects))
    if project_id not in projects:
        return _blocked("PROJECT_ACCESS_DENIED", actor_id=actor_id)

    contract = await client.call_tool("emh_write_contract", {})
    body = contract.structuredContent or {}
    if (contract.isError or body.get("status") != "OK"
            or body["actor"]["actor_id"] != actor_id):
        return _blocked("WRITE_CONTRACT_UNAVAILABLE")
    admission = body["result"]["write_admission"]
    details = {"actor_id": actor_id, "project_id": project_id, "advisory_only": True}
    if admission.get("writable") is False:
        denial = admission.get("denial_reason_code")
        if isinstance(denial, str) and re.fullmatch("[A-Z0-9_]{1,128}", denial):
            details["denial_reason_code"] = denial
        return _blocked("READ_ONLY", writable=False, **details)
    tools = admission.get("admitted_write_tools")
    if (admission.get("writable") is not True or admission.get("advisory_only") is not True
            or admission.get("write_authority_source") != "STANDALONE_LOCAL_WORKSPACE"
            or not isinstance(tools, list) or "emh_submit_engineering_receipt" not in tools
            or admission.get("denial_reason_code") is not None):
        return _blocked("WRITE_CONTRACT_INVALID")
    return {"status": "OK", "writable": True, **details}


async def _probe(url, project_id, credential):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    failure = "GATEWAY_UNAVAILABLE"

    async def require_direct_response(response):
        nonlocal failure
        # The MCP SDK may implement its own same-origin redirects. Reject them
        # before the SDK can follow a Location header, including on this port.
        if response.is_redirect:
            failure = "GATEWAY_REDIRECT_BLOCKED"
            raise ValueError
        if response.status_code in (401, 403):
            failure = "ACTOR_CREDENTIAL_INVALID"
            raise ValueError

    try:
        async with asyncio.timeout(15), httpx.AsyncClient(
                timeout=5, trust_env=False, follow_redirects=False,
                event_hooks={"response": [require_direct_response]}) as http:
            async with streamable_http_client(url, http_client=http) as (reader, writer, _):
                async with ClientSession(reader, writer) as client:
                    hello = await client.initialize()
                    if hello.serverInfo.name != "EMH Engineering Orchestrator Gateway":
                        return _blocked("GATEWAY_MISMATCH")
                    http.headers["Authorization"] = "Bearer " + credential
                    try:
                        return await _check(client, project_id)
                    except (KeyError, TypeError, AttributeError):
                        return _blocked("GATEWAY_RESPONSE_INVALID")
    except Exception:
        # SDK task groups can wrap transport errors and include server payloads.
        return _blocked(failure)


def live_report(state_root, project_id, read_credential):
    url, error = _endpoint(state_root)
    if error:
        return error
    try:
        credential = read_credential()
    except StateGenesisError as exc:
        return _blocked(exc.code)
    except (EOFError, OSError, UnicodeError):
        return _blocked("CREDENTIAL_INPUT_UNAVAILABLE")
    if (len(credential) < 16 or not credential.isascii() or not credential.isprintable()
            or credential.strip() != credential):
        return _blocked("ACTOR_CREDENTIAL_INVALID")
    report = asyncio.run(_probe(url, project_id, credential))
    if any(credential in value for value in report.values() if isinstance(value, str)):
        return _blocked("GATEWAY_RESPONSE_INVALID")
    return report
