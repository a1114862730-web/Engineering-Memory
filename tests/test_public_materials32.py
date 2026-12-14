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
