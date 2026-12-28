"""Read the original decision and its recorded context without inferring support."""
import asyncio
import hashlib
import json
import sys
import unittest

import test_public_readback30 as rb
from runtime.jcs import canonical_json


VIEW = "decision_materials"


class MaterialTests(unittest.TestCase):
    setUp = rb.ReadbackTests.setUp
    app = rb.ReadbackTests.app
    assert_withheld = rb.ReadbackTests.assert_withheld

    def exercise(self, check):
        async def run():
            async with rb.fixture.client_for(self.app(), self.token) as client:
                write = await rb.journey.call(client, rb.journey.SUBMIT, receipt=self.receipt)
                self.assertEqual(write["canonical_effect"], "CANONICAL_COMMITTED")
            async with rb.fixture.client_for(self.app(), self.token) as client:
                await check(client, write["receipt_id"])
        asyncio.run(run())

    def test_internal_report_has_consistent_source_and_evidence_states(self):
        self.receipt.update(facts=[{"fact": "greenhouse 内部检查"}], decisions=[{"rule": "通风"}],
                            verification=[{"check": "ventilation"}], evidence=[{"value": 1}])
        self.receipt["extensions"] = {"applicability": {
            "version": "EMH_APPLICABILITY_SCOPE_V1", "scope": "TASK-GARDEN-ROOT-REVIEW-01",
            "exclusions": ["TASK-GARDEN-SOIL-SURVEY-07"]}}

        async def check(cli, rid):
            mid = (await rb.inspect(cli, rid))["result"]["memory_id"]
            direct = await rb.journey.call(cli, "emh_inspect", kind="epistemic", identifier=mid)
            assessment = direct["result"]["assessment"]
            history = await rb.journey.call(cli, "emh_inspect", kind="epistemic", history_query="greenhouse")
            note, = history["result"]["decision_history"]["notes"]
            recall = await rb.journey.call(cli, "emh_recall", query="greenhouse", intent="HISTORY",
                                           include_history=True, include_provenance=True)
            row, = recall["result"]["included"]["memories"]
            self.assertEqual(note["entity_id"], mid)
            self.assertEqual(note["approval"]["status"], "APPROVED")
            self.assertEqual(note["source_conditions"], assessment["source_conditions"])
            conditions = note["source_conditions"]
            self.assertEqual(conditions["status"], "VERIFIED")
            self.assertEqual(conditions["verification_scope"], "SOURCE_BINDING_ONLY")
            self.assertEqual(conditions["applicability"]["exclusions"],
                             self.receipt["extensions"]["applicability"]["exclusions"])
            self.assertEqual(assessment["applicability"]["declared_applicability"]["scope"],
                             self.receipt["extensions"]["applicability"]["scope"])
            self.assertEqual(note["verification"], "UNVERIFIED")
            self.assertEqual(note["verification"], assessment["evidence_qualification"]["verification_summary"])
            self.assertEqual(note["verification"], row["epistemic"]["verification"])
            original = await rb.inspect(cli, rid, "applicability")
            view = await rb.inspect(cli, mid, VIEW)
            self.assertEqual(original["status"], "OK")
            self.assertEqual(view["status"], "OK")
            self.assertEqual(json.loads(original["result"]["text"]), conditions["applicability"])
            self.assertEqual(json.loads(view["result"]["text"])["applicability"], conditions["applicability"])
            self.assertFalse(view["result"]["support_assessed"])
            self.assertEqual(view["result"]["action_permission"], "NONE")
        self.exercise(check)

    def test_no_declared_scope_keeps_approval_separate_from_verification(self):
        async def check(cli, rid):
            contract = await rb.journey.call(cli, "emh_write_contract", section="EPISTEMIC")
            guidance = contract["result"]["epistemic_contract"]["evidence_qualification"]
            self.assertIn("has_declared_applicability=false implies NOT_VERIFIED", guidance["source_conditions"])
            self.assertIn("Other checks can also cause NOT_VERIFIED", guidance["source_conditions"])
            self.assertIn("SOURCE_BINDING_ONLY confirms provenance linkage only", guidance["source_conditions"])
            self.assertIn("Approval and source binding do not verify facts", guidance["verification_summary"])
            self.assertIn("Treat UNVERIFIED claims as reported", guidance["verification_summary"])

            mid = (await rb.inspect(cli, rid))["result"]["memory_id"]
            direct = await rb.journey.call(cli, "emh_inspect", kind="epistemic", identifier=mid)
            assessment = direct["result"]["assessment"]
            self.assertIs(assessment["applicability"]["has_declared_applicability"], False)
            self.assertNotIn("source_conditions", assessment["evidence_qualification"])
            self.assertEqual(assessment["evidence_qualification"]["verification_summary"], "UNVERIFIED")
            history = await rb.journey.call(cli, "emh_inspect", kind="epistemic", history_query="disposable")
            note, = history["result"]["decision_history"]["notes"]
            self.assertEqual(note["approval"]["status"], "APPROVED")
            self.assertEqual(note["approval"]["scope"], "CANDIDATE_STORE_BINDING_ONLY")
            self.assertEqual(note["source_conditions"], {"status": "NOT_VERIFIED"})
            self.assertEqual(note["source_conditions"], direct["result"]["assessment"]["source_conditions"])
            self.assertEqual(note["verification"], "UNVERIFIED")
        self.exercise(check)

    def test_unavailable_exclusion_blocks_whole_declaration_in_all_views(self):
        ref = "MEM-" + "0" * 26
        self.receipt["facts"] = [{"fact": "greenhouse internal test"}]
        self.receipt["extensions"] = {"applicability": {
            "version": "EMH_APPLICABILITY_SCOPE_V1", "scope": "sandbox", "exclusions": [ref]}}

        async def check(cli, rid):
            mid = (await rb.inspect(cli, rid))["result"]["memory_id"]
            direct = await rb.journey.call(cli, "emh_inspect", kind="epistemic", identifier=mid)
            history = await rb.journey.call(cli, "emh_inspect", kind="epistemic", history_query="greenhouse")
            note, = history["result"]["decision_history"]["notes"]
            self.assertEqual(note["approval"]["status"], "APPROVED")
            self.assertIs(direct["result"]["assessment"]["applicability"]["has_declared_applicability"], True)
            self.assertEqual(note["verification"], "UNVERIFIED")
            for view in (direct["result"]["assessment"], note):
                self.assertEqual(view["source_conditions"], {"status": "NOT_VERIFIED"})
                self.assertNotIn(ref, json.dumps(view))
            self.assert_withheld(await rb.inspect(cli, rid, "applicability"))
            self.assert_withheld(await rb.inspect(cli, mid, VIEW))
        self.exercise(check)

    def test_report_recheck_must_match_and_cannot_override_section_screening(self):
        from console_runtime.gateway_contracts import GatewayError
        from console_runtime.receipt_readback import _checked_text, _report_safety
        from ingestion.sensitivity import INTERNAL

        admitted = {"class": INTERNAL, "canonical": INTERNAL}
        app = {"scope": "sandbox"}
        for text in ("ordinary", "confidential", "internal api_key=sample"):
            safety = _report_safety({"facts": [text], "applicability": app}, admitted)
            with self.assertRaises(GatewayError):
                _checked_text(None, "ROOM", app, admitted, report_safety=safety)
        for text in ("TASK-SK-" + "X" * 20, "Bearer sample", "C:/sample/file", "confidential"):
            value = {"scope": "sandbox", "exclusions": [text]}
            safety = _report_safety({"facts": ["internal"], "applicability": value}, admitted)
            with self.assertRaises(GatewayError):
                _checked_text(None, "ROOM", value, admitted, report_safety=safety)

    def test_context_and_exact_fields(self):
        self.receipt.update(decisions=[{"rule": "试点"}], verification=[{"command": "emh --help"}],
                            evidence=[{"exit_code": 0}], unresolved=[{"note": "缺少业务验证"}],
                            constraints=[{"note": "试验环境"}], next_actions=[{"text": "not in view"}])
        self.receipt["extensions"] = {"applicability": {
            "version": "EMH_APPLICABILITY_SCOPE_V1", "scope": "试验环境"}}

        async def check(cli, rid):
            index = (await rb.inspect(cli, rid))["result"]
            self.assertIn(VIEW, index["views"])
            self.assertNotIn(VIEW, index["sections"])
            response = await rb.inspect(cli, rid, VIEW)
            self.assertEqual(response["status"], "OK")
            row = response["result"]
            self.assertTrue(row["complete"])
            self.assertEqual(row["verification_scope"], "SOURCE_BINDING_ONLY")
            self.assertEqual(row["association"], "SAME_RECEIPT_ONLY")
            self.assertEqual(row["support_assessed"], False)
            self.assertEqual(row["action_permission"], "NONE")
            self.assertEqual(row["gaps"], [])
            self.assertNotIn("not in view", str(row))
            data = json.loads(row["text"])
            self.assertEqual(set(data), {"facts", "decisions", "verification", "evidence",
                                        "unresolved", "constraints", "applicability"})
            self.assertEqual(set(row["field_sha256"]), set(data))
            for key, value in data.items():
                original = (await rb.inspect(cli, row["memory_id"], key))["result"]
                self.assertEqual(original["receipt_id"], rid)
                self.assertEqual(original["source_sha256"], row["source_sha256"])
                self.assertEqual(canonical_json(value), original["text"])
                self.assertEqual(row["field_sha256"][key], original["section_sha256"])
        self.exercise(check)

    def test_empty_lists_preserve_history_and_have_explicit_gaps(self):
        async def check(cli, rid):
            result = await rb.inspect(cli, rid, VIEW)
            self.assertEqual(result["status"], "EVIDENCE_GAP")
            row = result["result"]
            self.assertEqual(set(row["gaps"]), {"EMPTY_DECISIONS", "EMPTY_VERIFICATION", "EMPTY_EVIDENCE"})
            self.assertTrue(row["complete"])
            data = json.loads(row["text"])
            self.assertEqual(data["evidence"], [])
            self.assertNotIn("applicability", data)
            self.assertEqual((await rb.inspect(cli, rid, "decisions"))["status"], "OK")
        self.exercise(check)

    def test_conditions_cannot_outlive_the_bound_evidence(self):
        self.receipt["extensions"] = {"applicability": {
            "version": "EMH_APPLICABILITY_SCOPE_V1", "scope": "试验环境"}}

        async def check(cli, rid):
            mid = (await rb.inspect(cli, rid))["result"]["memory_id"]

            async def conditions():
                res = await rb.journey.call(cli, "emh_inspect", kind="epistemic", identifier=mid)
                return res["result"]["assessment"]["source_conditions"]

            self.assertEqual((await conditions())["status"], "VERIFIED")
            root = self.roots.canonical_root / "ingestion"
            source, = root.rglob("source.bin")
            report, = (root / "ingestion/receipts").glob("*.json")
            for path in (report, source):
                with self.subTest(file=path.suffix):
                    raw = path.read_bytes()
                    try:
                        if path == report:
                            changed = json.loads(raw)
                            changed["evidence"]["bytes"] += 1
                            path.write_bytes(canonical_json(changed).encode())
                        else:
                            path.write_bytes(b"!" + raw[1:])
                        self.assert_withheld(await rb.inspect(cli, rid, "decision_materials"))
                        self.assertEqual(await conditions(), {"status": "NOT_VERIFIED"})
                    finally:
                        path.write_bytes(raw)
            self.assertEqual((await conditions())["status"], "VERIFIED")
        self.exercise(check)

    def test_page_integrity_and_identifier_isolation(self):
        self.receipt.update(decisions=[{"rule": "多字节🙂" * 1550}], evidence=[{"value": 7}])

        async def check(cli, rid):
            initial = (await rb.inspect(cli, rid, VIEW))["result"]
            self.assertTrue(initial["next_cursor"])
            saved = initial["next_cursor"]
            second = await rb.journey.call(cli, rb.journey.SUBMIT,
                                           receipt=dict(self.receipt, task_id="TASK-NEW", submission_key="independent-32"))
            self.assertEqual(second["canonical_effect"], "CANONICAL_COMMITTED")
            self.assert_withheld(await rb.inspect(cli, second["receipt_id"], VIEW, saved))
            self.assert_withheld(await rb.inspect(cli, rid, "decisions", saved))
            self.assert_withheld(await rb.inspect(cli, rid, VIEW, saved + "f"))
            self.assert_withheld(await rb.inspect(cli, rid, VIEW, project_id="project:other"))
            parts, cursor = [], None
            for _ in range(10):
                response = await rb.inspect(cli, initial["memory_id"], VIEW, cursor)
                self.assertEqual(response["status"], "EVIDENCE_GAP")
                row = response["result"]
                self.assertEqual(row["gaps"], ["EMPTY_VERIFICATION"])
                self.assertEqual(row["offset"], sum(map(len, parts)))
                self.assertEqual(row["field_sha256"], initial["field_sha256"])
                parts.append(row["text"])
                cursor = row["next_cursor"]
                if row["complete"]:
                    break
            self.assertIsNone(cursor)
            self.assertGreater(len(parts), 1)
            raw = "".join(parts)
            self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), initial["section_sha256"])
            self.assertEqual(json.loads(raw)["decisions"], self.receipt["decisions"])
        self.exercise(check)

    def test_hidden_part_blocks_whole_view(self):
        self.receipt.update(decisions=[{"rule": "unreleased-decision"}],
                            constraints=[{"notice": "x" * 4000 + " MEM-" + "0" * 26}])

        async def check(cli, rid):
            body = await rb.inspect(cli, rid, VIEW)
            self.assertEqual(body["status"], "EVIDENCE_GAP")
            self.assert_withheld(body)
            self.assertNotIn("unreleased-decision", str(body))
            self.assertNotIn("field_sha256", str(body))
            self.assertEqual((await rb.inspect(cli, rid, "decisions"))["status"], "OK")
        self.exercise(check)


if __name__ == "__main__":
    if "--installed" in sys.argv:
        rb.journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
