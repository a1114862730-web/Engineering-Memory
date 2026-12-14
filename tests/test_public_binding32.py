"""Readback must bind the committed report to the visible receipt on every page."""
import json
import sys
import unittest

import test_public_readback30 as readback
from runtime.jcs import canonical_json


class ReceiptBindingTests(unittest.TestCase):
    setUp = readback.ReadbackTests.setUp
    app = readback.ReadbackTests.app
    run_read = readback.ReadbackTests.run_read

    def report_path(self):
        path, = (self.roots.canonical_root / "ingestion/ingestion/receipts").glob("*.json")
        return path

    async def check_edits(self, client, rid, first, edits):
        path = self.report_path()
        original = path.read_bytes()
        mid = first["memory_id"]
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        for name, mutate in edits.items():
            report = json.loads(original)
            mutate(report)
            altered = canonical_json(report).encode()
            self.assertNotEqual(canonical_json(json.loads(original)).encode(), altered)
            try:
                path.write_bytes(altered)
                for route, identifier, section, token in (
                    ("index", rid, None, None),
                    ("first", mid, "evidence", None),
                    ("materials", mid, "decision_materials", None),
                    ("resume", rid, "evidence", cursor),
                ):
                    with self.subTest(edit=name, route=route):
                        reply = await readback.inspect(client, identifier, section, token)
                        self.assertEqual(reply["status"], "EVIDENCE_GAP")
                        self.assertNotIn("text", reply["result"])
                        self.assertNotIn("next_cursor", reply["result"])
                        self.assertNotIn("private-marker", str(reply))
                        self.assertNotIn(str(path), str(reply))
            finally:
                path.write_bytes(original)
        resumed = await readback.inspect(client, mid, "evidence", cursor)
        self.assertEqual(resumed["status"], "OK")
        self.assertEqual(resumed["result"]["section_sha256"], first["section_sha256"])

    def test_evidence_descriptor_and_attachments(self):
        async def check(client, rid, first):
            await self.check_edits(client, rid, first, {
                "missing": lambda r: r.pop("evidence"),
                "hash": lambda r: r["evidence"].update(content_hash="0" * 64),
                "length": lambda r: r["evidence"].update(bytes=r["evidence"]["bytes"] + 1),
                "boolean length": lambda r: r["evidence"].update(bytes=True),
                "unverified": lambda r: r["evidence"].update(verify=False),
                "numeric flag": lambda r: r["evidence"].update(verify=1),
                "orphan attachment": lambda r: r["evidence"].update(attachments=[{}]),
                "orphan ID": lambda r: r.update(additional_ingestion_ids=[r["ingestion_id"]]),
            })
        self.run_read(check)

    def test_report_binding(self):
        async def check(client, rid, first):
            await self.check_edits(client, rid, first, {
                "hash": lambda r: r["envelope"].update(source_content_hash="0" * 64),
                "receipt": lambda r: r["envelope"].update(source_revision="EFR-" + "0" * 32),
                "source": lambda r: r["envelope"].update(source_ref="other"),
                "room": lambda r: r["envelope"].update(requested_room_id="other"),
                "ingestion": lambda r: r["envelope"].update(ingestion_id="other"),
                "duplicate": lambda r: r["candidates"].append(r["candidates"][0]),
                "type": lambda r: r["envelope"].update(source_type="OTHER"),
                "wrong entity": lambda r: r["candidates"][0].update(entity_type="OTHER"),
                "claim": lambda r: r["candidates"][0].update(claim="other"),
            })
        self.run_read(check)

    def test_original_evidence_path_is_not_required_after_move(self):
        async def check(client, rid, first):
            path = self.report_path()
            original = path.read_bytes()
            report = json.loads(original)
            absent = path.parent / "absent-on-this-machine" / "source.bin"
            self.assertFalse(absent.exists())
            report["evidence"]["path"] = str(absent)
            try:
                path.write_bytes(canonical_json(report).encode())
                page = await readback.inspect(client, rid, "evidence", first["next_cursor"])
                self.assertEqual(page["status"], "OK")
                self.assertEqual(page["result"]["section_sha256"], first["section_sha256"])
                self.assertNotIn("absent-on-this-machine", str(page))
                self.assertFalse(absent.exists())
            finally:
                path.write_bytes(original)
        self.run_read(check)

    def test_ambiguous_json_and_missing_source_block_continuation(self):
        async def check(client, rid, first):
            root = self.roots.canonical_root / "ingestion"
            envelope, = (root / "ingestion/envelopes").glob("*.json")
            source, = root.rglob("source.bin")
            initial = await readback.inspect(client, rid, "decision_materials")
            self.assertEqual(initial["status"], "EVIDENCE_GAP")
            cursor = initial["result"]["next_cursor"]
            self.assertTrue(cursor)
            for path, key in ((self.report_path(), "evidence"), (envelope, "source_ref"), (source, None)):
                with self.subTest(key=key):
                    original = path.read_bytes()
                    try:
                        if key:
                            raw = canonical_json(json.loads(original))
                            path.write_text('{"' + key + '":null,' + raw[1:], encoding="utf8")
                        else:
                            path.rename(path.with_suffix(".absent"))
                        body = await readback.inspect(client, rid, "decision_materials", cursor)
                        self.assertEqual(body["status"], "EVIDENCE_GAP")
                        self.assertNotIn("text", body["result"])
                        self.assertNotIn("field_sha256", body["result"])
                        self.assertNotIn("next_cursor", body["result"])
                    finally:
                        if key:
                            path.write_bytes(original)
                        else:
                            path.with_suffix(".absent").rename(path)
            resumed = await readback.inspect(client, rid, "decision_materials", cursor)
            self.assertEqual(resumed["result"]["section_sha256"], initial["result"]["section_sha256"])
        self.run_read(check)


if __name__ == "__main__":
    if "--installed" in sys.argv:
        readback.journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
