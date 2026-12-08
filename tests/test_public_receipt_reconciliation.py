"""Public MCP receipt-status queries over a real disposable Candidate store."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import test_public_journey as journey

root = Path(__file__).resolve().parents[1]
if (root / "console" / "emh.py").is_file() and "--installed" not in sys.argv:
    sys.path[:0] = [str(root / "console"), str(root)]

from console_runtime.mcp_server import build_mcp_application
from console_runtime.actor_project_bindings import ActorProjectBindings
from console_runtime.candidate_store import CandidateStore
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.receipt_delivery import ReceiptDelivery
from console_runtime.receipt_gateway import uncertain_candidate_event
from runtime.journal import JournalStore


@asynccontextmanager
async def client_for(app, token):
    inner = app
    while not hasattr(inner, "router"):
        inner = inner.app
    async with inner.router.lifespan_context(inner):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False,
                                     headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client("http://127.0.0.1:8790/mcp", http_client=http) as (r, w, _):
                async with ClientSession(r, w) as client:
                    await client.initialize()
                    yield client


class ReceiptReconciliationTests(unittest.TestCase):
    def setUp(self):
        workspace = journey.PublicJourney()
        workspace.setUp()
        self.addCleanup(workspace.doCleanups)
        self.enterContext(patch.dict(os.environ, workspace.env, clear=True))
        self.token = workspace.token
        workspace.cli_run("setup", "init", *workspace.roots, "--project-id", journey.PROJECT,
                          "--actor-id", journey.ACTOR, "--actor-role", "OWNER",
                          "--enable-standalone-local-writes", "--credential-stdin",
                          stdin=self.token + "\n")
        self.roots = ResolvedEmhRoots.resolve(state_root=workspace.root / "state",
                                             install_root=workspace.root / "install",
                                             resource_root=workspace.root / "resource")
        self.receipt = {
            "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1", "project_id": journey.PROJECT,
            "goal_id": "GOAL-RECONCILE", "task_id": "TASK-ONE", "submission_key": "test-unknown",
            "executor": {"actor": journey.ACTOR, "actor_role": "ORCHESTRATOR"},
            "receipt_type": "CONSTRUCTION", "git_evidence_mode": "NOT_APPLICABLE",
            "outcome": {"result": "PASS", "resulting_state": {"fixture": True}},
            "facts": [{"fact": "A disposable workspace was initialized."}], "decisions": [],
            "friction": [], "verification": [], "evidence": [], "unresolved": [],
            "next_actions": [], "constraints": [],
        }

    def app(self):
        app, _, _ = build_mcp_application(root_routes=self.roots, host="127.0.0.1", port=8790,
                                          delegation_mode="DELEGATED", standalone_local_writes=True)
        return app

    def test_original_event_survives_new_gateway_and_identity_is_checked(self):
        asyncio.run(self.check_original_event())

    def test_status_reads_original_ingestion_receipt_when_candidate_finalization_fails(self):
        update = CandidateStore.update
        attempted = []

        def interrupt_candidate(store, candidate_id, **changes):
            if (changes.get("commit_report") or {}).get("status") == "UNKNOWN_REQUIRES_RECONCILIATION":
                raise OSError("candidate finalization interrupted")
            return update(store, candidate_id, **changes)

        def uncertain_append(store, event):
            attempted.append(event["event_id"])
            exc = OSError("simulated journal I/O error")
            exc.uncertain_journal_event_id = event["event_id"]
            raise exc

        async def exercise():
            async with client_for(self.app(), self.token) as client:
                with patch.object(CandidateStore, "update", interrupt_candidate), \
                        patch.object(JournalStore, "append", uncertain_append):
                    write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
                self.assertEqual(write["canonical_effect"], "UNKNOWN_REQUIRES_RECONCILIATION")
            self.assertEqual(len(attempted), 1)
            async with client_for(self.app(), self.token) as client:
                await self.check_pending(client, {**write, "uncertain_event_id": attempted[0]})

        asyncio.run(exercise())

    async def check_original_event(self):
        attempted = []

        def uncertain_append(store, event):
            attempted.append(event["event_id"])
            exc = OSError("simulated journal I/O error after write started")
            exc.uncertain_journal_event_id = event["event_id"]
            raise exc

        async with client_for(self.app(), self.token) as client:
            with patch.object(JournalStore, "append", uncertain_append):
                write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
            self.assertEqual(write["canonical_effect"], "UNKNOWN_REQUIRES_RECONCILIATION")
            self.assertEqual(attempted, [write["uncertain_event_id"]])
            await self.check_pending(client, write)
        async with client_for(self.app(), self.token) as client:
            await self.check_pending(client, write)
            changed = dict(self.receipt, task_id="OTHER")
            mismatch = await journey.call(client, journey.SUBMIT, receipt=changed, status_only=True)
            self.assertEqual(mismatch["query_status"], "PENDING")
            self.assertNotIn("uncertain_event_id", mismatch["result"])
        async with client_for(self.app(), "not-the-credential") as client:
            denial = await journey.call(client, journey.SUBMIT, receipt=self.receipt, status_only=True)
            self.assertEqual(denial["status"], "ACTOR_CREDENTIAL_INVALID")
            self.assertNotIn("uncertain_event_id", denial["result"])
        ActorProjectBindings(config_root=self.roots.config_root,
                             lock_root=self.roots.lock_path("actor-project-bindings")).unbind(
                                 journey.ACTOR, journey.PROJECT)
        async with client_for(self.app(), self.token) as client:
            denial = await journey.call(client, journey.SUBMIT, receipt=self.receipt, status_only=True)
            self.assertEqual(denial["status"], "ACTOR_NOT_BOUND")
            self.assertNotIn("uncertain_event_id", denial["result"])

    async def check_pending(self, client, write):
        query = await journey.call(client, journey.SUBMIT, receipt=self.receipt, status_only=True)
        self.assertEqual(query["query_status"], "PENDING")
        self.assertFalse(query["effect_classification"]["safe_to_blindly_retry"])
        for field in ("receipt_id", "candidate_id", "uncertain_event_id"):
            self.assertEqual(query["result"][field], write[field])
        inspected = await journey.call(client, "emh_inspect", kind="receipt_candidate",
                                       project_id=journey.PROJECT, identifier=write["receipt_id"])
        self.assertEqual(inspected["result"]["uncertain_event_id"], write["uncertain_event_id"])

    def test_unknown_without_result_state_still_pending(self):
        async def exercise():
            async with client_for(self.app(), self.token) as client:
                with patch.object(ReceiptDelivery, "query",
                                  return_value={"canonical_effect": "UNKNOWN_REQUIRES_RECONCILIATION"}):
                    answer = await journey.call(client, journey.SUBMIT, receipt=self.receipt, status_only=True)
                self.assertEqual(answer["query_status"], "PENDING")
        asyncio.run(exercise())

    def test_uncheckpointed_event_keeps_status_pending_when_project_check_is_unavailable(self):
        append = JournalStore.append

        def fail_fsync(store, event):
            with patch("runtime.journal.os.fsync", side_effect=OSError("segment sync failed")):
                return append(store, event)

        async def exercise():
            async with client_for(self.app(), self.token) as client:
                with patch.object(JournalStore, "append", fail_fsync):
                    write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
                self.assertEqual(write["canonical_effect"], "UNKNOWN_REQUIRES_RECONCILIATION")
                self.assertTrue(write["uncertain_event_id"].startswith("EVT-"))
            async with client_for(self.app(), self.token) as client:
                query = await journey.call(client, journey.SUBMIT, receipt=self.receipt, status_only=True)
                self.assertEqual(query["query_status"], "PENDING")
                self.assertEqual(query["result"]["reason_code"], "RECEIPT_RESULT_EVIDENCE_UNAVAILABLE")
                self.assertNotIn("uncertain_event_id", query["result"])

        asyncio.run(exercise())

    def test_foreign_ingestion_event_is_not_disclosed(self):
        ing = "ING-" + "0" * 26
        candidate = {"intake_source": {"fetch": {"ingestion_id": ing}}, "commit_report": {
            "ingestion_id": ing, "status": "UNKNOWN_REQUIRES_RECONCILIATION",
            "journal_effects": {"uncertain_event_id": "EVT-" + "0" * 26},
            "unresolved_ingestion_id": "ING-" + "1" * 26,
        }}
        self.assertIsNone(uncertain_candidate_event(candidate))


if __name__ == "__main__":
    if "--installed" in sys.argv:
        journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
