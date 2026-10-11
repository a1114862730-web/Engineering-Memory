"""Owned fixture acceptance of read-only receipt result confirmation."""
from copy import deepcopy
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import anyio
import pytest
from mcp.types import CallToolResult, TextContent

from console_runtime.receipt_delivery import ReceiptDelivery, request_identity
from console_runtime.stdio_connector import GatewayProxy
from console_runtime.local_connector_profiles import LocalConnectorProfile
from console_runtime.receipt_schema import normalize_receipt
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_producer import ReceiptInputCompiler
from test_gateway_responsiveness import gateway_server, call, CREDENTIAL, PROJECT
from test_timeout_replay_convergence import source
from tools.sqlite_restore_lab import receipt_for


@pytest.fixture(autouse=True)
def isolated_locator(tmp_path, monkeypatch):
    from console_runtime import installation
    monkeypatch.setattr(installation, "default_control_root", lambda: tmp_path/"uninstalled")


def tree_bytes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and p.name not in ("writer.lock", "writer.pid")}


def test_live_reply_is_exact_and_fingerprint_actor_project_bound():
    delivery=ReceiptDelivery()
    request=source()
    calls=[]
    gateway=SimpleNamespace(require_project_access=lambda actor,project,**kw: calls.append((actor,project)))
    result={"ingestion_status":"REJECTED","reason_code":"REAL_GATE_REJECTION","canonical_effect":"NONE"}
    delivery.begin(request,"WEB_CHATGPT")
    assert delivery.query(gateway,request,"WEB_CHATGPT")["result_state"]=="PROCESSING"
    delivery.remember(request,"WEB_CHATGPT",result)
    observed=delivery.query(gateway,request,"WEB_CHATGPT")
    assert observed==result
    observed["reason_code"]="MUTATED"
    assert delivery.query(gateway,request,"WEB_CHATGPT")==result
    changed=deepcopy(request);changed["facts"]=[{"fact":"different input"}]
    assert delivery.query(gateway,changed,"WEB_CHATGPT")["reason_code"]=="IDEMPOTENCY_KEY_PAYLOAD_MISMATCH"
    assert request_identity(request,"OTHER")[0]!=request_identity(request,"WEB_CHATGPT")[0]
    changed=deepcopy(request);changed["project_id"]="project:other"
    assert request_identity(changed,"WEB_CHATGPT")[0]!=request_identity(request,"WEB_CHATGPT")[0]
    assert len(calls)==4


def test_expired_or_oversize_reply_does_not_become_commit_authority(monkeypatch):
    now=[0]
    delivery=ReceiptDelivery(ttl=2,clock=lambda:now[0],max_entries=2)
    request=source()
    gateway=SimpleNamespace(require_project_access=lambda *a,**k:None)
    recover=[]
    monkeypatch.setattr(delivery,"_recover",lambda *a:recover.append(True) or {"result_state":"UNRESOLVED"})
    delivery.remember(request,"WEB_CHATGPT",{"status":"original"})
    now[0]=3
    assert delivery.query(gateway,request,"WEB_CHATGPT")["result_state"]=="UNRESOLVED"
    assert recover==[True]
    # Evidence can become available after the first read; don't cache a gap as final.
    monkeypatch.setattr(delivery,"_recover",lambda *a:{"canonical_effect":"EXISTING_CANONICAL"})
    assert delivery.query(gateway,request,"WEB_CHATGPT")["canonical_effect"]=="EXISTING_CANONICAL"


@pytest.mark.parametrize("keyed",[False,True])
def test_cold_query_proves_existing_commit_without_compile_submit_or_write(tmp_path,monkeypatch,keyed):
    with gateway_server(tmp_path) as (endpoint,gateway,_mcp,root):
        request=source() if keyed else receipt_for("QUERY-COLD")
        original=anyio.run(lambda:call(endpoint,"emh_submit_engineering_receipt",{"receipt":request})).structuredContent
        assert original["canonical_effect"]=="CANONICAL_COMMITTED", original
        cold=ReceiptDelivery()
        readonly=OrchestratorGateway(canonical_root_dir=str(root/"canonical"),
            run_dir_path=str(root/"run"),readmodel_dir_path=str(root/"readmodel"),read_only=True)
        def forbidden(*a,**k):raise RuntimeError("QUERY_ATTEMPTED_WRITE")
        monkeypatch.setattr(ReceiptInputCompiler,"compile_for_submit",forbidden)
        monkeypatch.setattr(OrchestratorGateway,"submit_engineering_receipt",forbidden)
        before=tree_bytes(root)
        result=cold.query(readonly,request,"WEB_CHATGPT")
        assert result["reason_code"]=="COMMITTED_RESULT_CONFIRMED",result
        assert result["receipt_id"]==original["receipt_id"]
        assert result["candidate_id"]==original["candidate_id"]
        assert result["canonical_revision"]==original["canonical_revision"]
        assert result["idempotent_replay"] is False
        assert tree_bytes(root)==before


def test_missing_query_does_not_initialize_ledger_or_claim_not_sent(tmp_path):
    with gateway_server(tmp_path) as (endpoint,_gateway,_mcp,root):
        before=tree_bytes(root)
        result=anyio.run(lambda:call(endpoint,"emh_submit_engineering_receipt",
            {"receipt":source(),"status_only":True})).structuredContent
        assert result["query_status"]=="PENDING",result
        assert result["result"]["reason_code"]=="RECEIPT_RESULT_NOT_FOUND"
        assert tree_bytes(root)==before


@pytest.mark.parametrize("reject",[False,True])
@pytest.mark.parametrize("drop_mode",["after_reply","during_write"])
def test_real_http_lost_reply_returns_actual_result_and_submits_once(tmp_path,monkeypatch,reject,drop_mode):
    from console_runtime import mcp_server
    original=mcp_server.submit_receipt_input
    submitted=[]
    def counted(*a,**k):
        submitted.append(1)
        if drop_mode=="during_write":time.sleep(.25)
        if reject:
            return {"ingestion_status":"REJECTED","reason_code":"SYNTHETIC_EXPLICIT_REJECTION","canonical_effect":"NONE"}
        return original(*a,**k)
    monkeypatch.setattr(mcp_server,"submit_receipt_input",counted)
    with gateway_server(tmp_path) as (endpoint,_gateway,_mcp,root):
        profile=LocalConnectorProfile(version="EMH_LOCAL_CONNECTOR_PROFILE_V1",profile_id="synthetic",
            expected_instance_id="EMH_LOCAL_USER_DEFAULT",expected_actor_id="WEB_CHATGPT",expected_project_id=PROJECT)
        proxy=GatewayProxy(endpoint=endpoint,credential=CREDENTIAL,profile=profile,
                           carrier_attestation={},confirmation_seconds=10,confirmation_interval=.01)
        actual_session=proxy._session
        real_results=[]
        @asynccontextmanager
        async def lost_reply():
            async with actual_session() as session:
                class Drop:
                    async def call_tool(self,name,args):
                        if drop_mode=="during_write" and name=="emh_submit_engineering_receipt" and args.get("status_only") is not True:
                            with anyio.fail_after(.05):
                                return await session.call_tool(name,args)
                        result=await session.call_tool(name,args)
                        if name=="emh_submit_engineering_receipt" and args.get("status_only") is not True:
                            real_results.append(result.structuredContent)
                            raise RuntimeError("synthetic response lost after server completed")
                        return result
                yield Drop()
        monkeypatch.setattr(proxy,"_session",lost_reply)
        result=anyio.run(lambda:proxy.call_tool("emh_submit_engineering_receipt",{"receipt":source()}))
        if drop_mode=="after_reply":assert result.structuredContent==real_results[0]
        assert len(submitted)==1
        assert result.structuredContent["ingestion_status"]==("REJECTED" if reject else "ACCEPTED")



def test_result_query_rechecks_membership_and_cannot_cross_actor(tmp_path):
    with gateway_server(tmp_path) as (endpoint,gateway,_mcp,_root):
        request=source("auth-bound-key-0001")
        original=anyio.run(lambda:call(endpoint,"emh_submit_engineering_receipt",{"receipt":request})).structuredContent
        assert original["canonical_effect"]=="CANONICAL_COMMITTED"
        gateway.actors.register("OTHER_ACTOR",credential="synthetic-other-actor-credential")
        gateway.bind_actor_project("OTHER_ACTOR",PROJECT)
        other=anyio.run(lambda:call(endpoint,"emh_submit_engineering_receipt",
            {"receipt":request,"status_only":True},credential="synthetic-other-actor-credential")).structuredContent
        assert other["query_status"]=="PENDING"
        assert "candidate_id" not in other["result"]
        gateway.actor_project_bindings.unbind("WEB_CHATGPT",PROJECT)
        denied=anyio.run(lambda:call(endpoint,"emh_submit_engineering_receipt",
            {"receipt":request,"status_only":True})).structuredContent
        assert denied.get("query_status")!="RESOLVED"
        assert "candidate_id" not in denied
        assert denied["status"]!="OK"


def test_read_query_returns_processing_while_real_writer_is_held(tmp_path,monkeypatch):
    from console_runtime import mcp_server
    original=mcp_server.submit_receipt_input
    entered,release=threading.Event(),threading.Event()
    def held(*a,**k):
        entered.set()
        if not release.wait(10):raise RuntimeError("TEST_RELEASE_TIMEOUT")
        return original(*a,**k)
    monkeypatch.setattr(mcp_server,"submit_receipt_input",held)
    with gateway_server(tmp_path) as (endpoint,_gateway,_mcp,_root):
        async def scenario():
            async with anyio.create_task_group() as tasks:
                async def write():
                    result=await call(endpoint,"emh_submit_engineering_receipt",{"receipt":source()})
                    assert result.structuredContent["ingestion_status"]=="ACCEPTED"
                tasks.start_soon(write)
                try:
                    with anyio.fail_after(5):
                        while not entered.is_set():await anyio.sleep(.01)
                        contract=await call(endpoint,"emh_write_contract",{"section":"RECEIPT_PRODUCER"})
                        assert contract.structuredContent["result"]["receipt_producer"]["result_confirmation"]["read_only"] is True
                        response=await call(endpoint,"emh_submit_engineering_receipt",{"receipt":source(),"status_only":True})
                        assert response.structuredContent["result"]["result_state"]=="PROCESSING"
                finally:
                    release.set()
        anyio.run(scenario)

