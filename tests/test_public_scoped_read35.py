"""Synthetic receipts, fresh gateway sessions and scoped memory references."""
import asyncio
import json
import unittest
from unittest.mock import Mock, patch

import test_public_journey as journey
import test_public_receipt_reconciliation as fixture
from console_runtime.gateway_contracts import ScopedMemoryReferences, sanitize_remote


TASK = "TASK-GARDEN-SOIL-SURVEY-07"
UNRESOLVED = "MEM-" + "0" * 26


class ScopedReads(unittest.TestCase):
    setUp = fixture.ReceiptReconciliationTests.setUp
    app = fixture.ReceiptReconciliationTests.app

    def test_diagnostic_ids_are_never_copied_into_either_client(self):
        from console_runtime import api
        from console_runtime.recall import RecallEngine

        canon = Mock()
        canon.get_entity.return_value = None
        pack = {"excluded": {"wrong_project": {"items": [
                    {"entity_id": UNRESOLVED, "locator": "memory:" + UNRESOLVED}]}},
                "included": {"memories": [{"entity_id": UNRESOLVED, "claim": "see " + UNRESOLVED}]}}
        def render(engine, request):
            return engine._scoped_pack(canon, ["A"], pack)

        local = render(RecallEngine("fixture"), {})
        self.assertEqual(local["excluded"], pack["excluded"])
        self.assertEqual(local["included"]["memories"][0]["entity_id"], UNRESOLVED)
        self.assertEqual(local["included"]["memories"][0]["claim"], "[WITHHELD]")
        gateway = fixture.OrchestratorGateway(root_routes=self.roots)
        self.assertNotIn(UNRESOLVED, json.dumps(render(gateway.recall_engine, {})))
        app = api.create_app(self.roots.canonical_root, self.roots.run_root, self.roots.readmodel_root)
        preview = next(r.endpoint for r in app.routes if r.path == "/api/recall/preview")
        with patch.object(RecallEngine, "recall", render):
            self.assertNotIn(UNRESOLVED, json.dumps(preview(api.RecallPreview(query="fixture"))))

    def test_body_task_reference(self):
        asyncio.run(self.exercise(False))

    def test_unavailable_references_keep_independent_facts(self):
        asyncio.run(self.exercise(True))

    async def exercise(self, hidden):
        marker = "greenhouse35"
        self.receipt.update(task_id="TASK-PLANT-LEAF-REVIEW-03",
                            facts=[{"fact": marker + " 温室需要保持通风"}],
                            next_actions=["复查 " + TASK + "。"])
        if hidden:
            self.receipt["next_actions"] = [
                "See " + UNRESOLVED + " undisclosed35",
                "引用MEM-" + "1" * 26 + "。",
            ]
        async with fixture.client_for(self.app(), self.token) as client:
            write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
            self.assertEqual(write["canonical_effect"], "CANONICAL_COMMITTED")
        async with fixture.client_for(self.app(), self.token) as client:
            recall = await journey.call(client, "emh_recall", query=marker, intent="HISTORY",
                                        include_history=True, include_provenance=True)
            why = await journey.call(client, "emh_recall", query=marker, intent="WHY",
                                     include_history=True, include_provenance=True)
            inspect = await journey.call(client, "emh_inspect", kind="epistemic",
                                         project_id=journey.PROJECT, history_query=marker)
            denied = await journey.call(client, "emh_recall", query=marker,
                                        project_id="project:unrelated", intent="HISTORY")
            self.assertNotIn(marker, json.dumps(denied.get("result", {})))
            self.assertNotEqual(denied["status"], "OK")
            self.assertEqual(recall["canonical_revision"], inspect["canonical_revision"])
            history = inspect["result"]["decision_history"]
            note, = history["notes"]
            row, = recall["result"]["included"]["memories"]
            if hidden:
                for result in (recall, why, inspect):
                    wire = json.dumps(result, ensure_ascii=False)
                    self.assertNotIn(UNRESOLVED, wire)
                    self.assertNotIn("MEM-" + "1" * 26, wire)
                    self.assertNotIn("undisclosed35", wire)
                self.assertIn("INCOMPLETE_TEXT", history["gaps"])
                self.assertIs(row["text_complete"], False)
                self.assertEqual(inspect["status"], "EVIDENCE_GAP")
            else:
                self.assertIn(TASK, row["claim"])
                self.assertNotIn("INCOMPLETE_TEXT", history["gaps"])
            self.assertIn(marker, row["claim"])
            self.assertEqual(note["claim"], row["claim"])
            self.assertIs(note["text_complete"], not hidden)
            original = await journey.call(client, "emh_inspect", kind="receipt_content",
                                          identifier=write["receipt_id"], section="next_actions",
                                          project_id=journey.PROJECT)
            if hidden:
                self.assertNotEqual(original["status"], "OK")
                self.assertNotIn(UNRESOLVED, json.dumps(original))
            else:
                self.assertEqual(original["status"], "OK")
                self.assertEqual(json.loads(original["result"]["text"]), self.receipt["next_actions"])


class ReceiptScan(unittest.TestCase):
    def test_derived_values_use_same_revision_and_hide_unknown_dictionary_keys(self):
        from console_runtime.gateway_contracts import GatewayError, scoped_projection
        payload = {"next_action": {"context-" + UNRESOLVED: "private detail",
                                   "note": "attached " + UNRESOLVED, "fact": "retained"}}
        with patch("console_runtime.canonical.CanonicalSession") as session:
            canon = session.return_value.__enter__.return_value
            canon.get_entity.return_value = None
            canon.canonical_revision.return_value = "v1"
            result = scoped_projection(payload, "fixture", ["A"], "v1")
            self.assertEqual(result, {"next_action": {"note": "[WITHHELD]", "fact": "retained"}})
            with self.assertRaises(GatewayError):
                scoped_projection(payload, "fixture", ["A"], "v2")

    def test_candidates_and_overlong_legacy_text_are_screened_before_clipping(self):
        from console_runtime.gateway_contracts import MAX_TOOL_STRING_CHARS, public_candidate

        canon = Mock()
        canon.get_entity.return_value = None
        scoped = ScopedMemoryReferences(canon, ["A"])
        for text in ("hidden " + UNRESOLVED + "\n" + "z" * MAX_TOOL_STRING_CHARS,
                     "z" * (MAX_TOOL_STRING_CHARS - 14) + "\nhidden " + UNRESOLVED):
            review = public_candidate({"claim": text, "review_packet": {"claim": text}})
            for value in (scoped.claim(text), json.dumps(review)):
                self.assertNotIn("hidden", value)
                self.assertNotIn("MEM-00", value)

    def test_excerpts_cannot_reveal_partial_references_from_other_indexed_fields(self):
        from console_runtime.recall import RecallEngine

        engine = object.__new__(RecallEngine)
        canon = Mock()
        canon.get_entity.return_value = None
        candidate = dict(rank=1, score=1, excerpt="attached MEM-<em>0000</em>00…")
        for field in ("topics", "summary"):
            text = "attached " + UNRESOLVED
            entity = dict(memory_id="MEM-" + "1" * 26, claim="ordinary local text")
            entity[field] = [text] if field == "topics" else text
            row = engine._render_included(canon, entity, candidate)
            self.assertEqual(row["fts"]["excerpt"], "")
            self.assertEqual(row["claim"], entity["claim"])


    def test_noncanonical_embedded_references_are_not_exported_as_originals(self):
        from console_runtime.gateway_contracts import GatewayError
        from console_runtime.receipt_readback import _checked_text
        from ingestion.sensitivity import INTERNAL, UNKNOWN_REVIEW_REQUIRED

        canon = Mock()
        canon.get_entity.return_value = None
        for ref in (UNRESOLVED, UNRESOLVED.lower(), "MEM-" + "Z" * 26):
            with self.subTest(ref=ref), self.assertRaises(GatewayError):
                _checked_text(canon, "A", ["See " + ref],
                              {"class": UNKNOWN_REVIEW_REQUIRED, "canonical": INTERNAL})

    def test_scope_is_per_snapshot_and_covers_fts_and_nested_copies(self):
        local, foreign, restricted = ["MEM-" + digit * 26 for digit in "123"]
        records = {mid: dict(memory_id=mid, room_id=room, sensitivity_class=level)
                   for mid, room, level in ((local, "A", "INTERNAL"), (foreign, "B", "PUBLIC"),
                                            (restricted, "A", "RESTRICTED"))}
        canon = Mock()
        canon.get_entity.side_effect = records.get
        text = ("safe\n- " + local + "\n- " + foreign + " hidden body\n- " + restricted
                + "\n- " + UNRESOLVED + "\n- more facts")
        item = {"claim": text, "fts": {"excerpt": "hidden body MEM-<em>22</em>2"}}
        pack = {"included": {"memories": [item]}, "explanation": {"nodes": [item]},
                "historical": {"superseded": [item]}, "observation_target": foreign}
        scoped = ScopedMemoryReferences(canon, ["A"])
        wire = json.dumps(scoped.project(pack))
        for token in (foreign, restricted, UNRESOLVED, "hidden body", "<em>"):
            self.assertNotIn(token, wire)
        for token in ("more facts", local, "safe"):
            self.assertIn(token, wire)
        self.assertEqual(item["claim"], text)
        self.assertEqual(canon.get_entity.call_count, 4)
        self.assertIn(foreign, ScopedMemoryReferences(canon, ["B"]).claim(text))
        self.assertNotIn(foreign, scoped.claim(text))
        self.assertEqual(scoped.claim(text + " sk-" + "x" * 20), "[REDACTED]")

    def test_task_is_not_a_general_exception(self):
        head = ("ENGINEERING_FACT_RECEIPT_V1\ngoal_id=GOAL-TEST\ntask_id=TASK-TEST\n"
                "receipt_type=CONSTRUCTION\noutcome=PASS\nnext_actions:\n")
        claim = head + '- "复查 ' + TASK + '，之后重复 ' + TASK + '"'
        self.assertEqual(sanitize_remote(claim, "claim"), claim)
        for name in ("resulting_state", "observation_target"):
            extra = claim.replace("next_actions:", name + "=" + TASK + "\nnext_actions:")
            self.assertEqual(sanitize_remote(extra, "claim"), extra)
        for attack in ("sk-" + "x" * 20, "TASK-SK-" + "X" * 20, "bearer sample",
                       "api_key=sample", "authorization: sample", "X" + TASK,
                       TASK + "mixed", TASK.lower()):
            self.assertEqual(sanitize_remote(claim + '\n- "' + attack + '"', "claim"), "[REDACTED]")
        self.assertEqual(sanitize_remote(claim, "password"), "[REDACTED]")
        self.assertEqual(sanitize_remote(TASK, "claim"), "[REDACTED]")
        self.assertEqual(sanitize_remote(claim, "description"), "[REDACTED]")


if __name__ == "__main__":
    unittest.main()
