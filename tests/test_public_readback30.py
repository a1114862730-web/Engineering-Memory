"""MCP handoff over the real receipt, canonical journal and evidence store."""
import asyncio
import hashlib
import json
import unittest
from unittest.mock import patch

import test_public_journey as journey
import test_public_receipt_reconciliation as fixture
from console_runtime.actor_project_bindings import ActorProjectBindings
from runtime.jcs import canonical_json


async def inspect(client, identifier, section=None, cursor=None, **kw):
    return await journey.call(client, "emh_inspect", kind="receipt_content",
                              identifier=identifier, section=section, cursor=cursor, **kw)


class ReadbackTests(unittest.TestCase):
    setUp = fixture.ReceiptReconciliationTests.setUp
    app = fixture.ReceiptReconciliationTests.app

    def test_handoff(self):
        async def exercise():
            self.receipt["facts"] = [{"fact": "v" * 15400}]
            self.receipt["decisions"] = [{"rule": "保留旧记录" + "x" * 700}]
            self.receipt["evidence"] = [{"input": "09:10", "sample": "记录🙂\n" * 1800}]
            async with fixture.client_for(self.app(), self.token) as client:
                write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
                self.assertEqual(write["canonical_effect"], "CANONICAL_COMMITTED")
            rid = write["receipt_id"]
            async with fixture.client_for(self.app(), self.token) as client:
                body = await inspect(client, rid, "decisions")
                self.assertEqual(body["status"], "OK", body["result"].get("error_code"))
                result = body["result"]
                self.assertEqual(json.loads(result["text"]), self.receipt["decisions"])
                self.assertTrue(result["complete"])
                mid = result["memory_id"]
                self.assertEqual(result["receipt_id"], rid)
                pack = await journey.call(client, "emh_recall", query=mid, budget=32000)
                self.assertNotIn("保留旧记录", str(pack))
                cursor = None
                parts = []
                for _ in range(12):
                    page = await inspect(client, mid, "evidence", cursor)
                    self.assertEqual(page["status"], "OK")
                    row = page["result"]
                    self.assertEqual(row["offset"], sum(map(len, parts)))
                    self.assertEqual(row["receipt_id"], rid)
                    self.assertEqual(row["source_sha256"], result["source_sha256"])
                    parts.append(row["text"])
                    cursor = row["next_cursor"]
                    if row["complete"]:
                        self.assertIsNone(cursor)
                        break
                    self.assertTrue(cursor)
                else:
                    self.fail("pagination did not finish")
                text = "".join(parts)
                self.assertGreater(len(parts), 1)
                self.assertEqual(text, canonical_json(self.receipt["evidence"]))
                self.assertEqual(row["section_sha256"], hashlib.sha256(text.encode()).hexdigest())
                self.assertEqual(row["total_chars"], len(text))
        asyncio.run(exercise())

    def run_read(self, check):
        async def exercise():
            self.receipt["evidence"] = [{"original": "private-marker-" + "A" * 7000}]
            async with fixture.client_for(self.app(), self.token) as client:
                write = await journey.call(client, journey.SUBMIT, receipt=self.receipt)
                self.assertEqual(write["canonical_effect"], "CANONICAL_COMMITTED")
                rid = write["receipt_id"]
                first = await inspect(client, rid, "evidence")
                self.assertEqual(first["status"], "OK")
                await check(client, rid, first["result"])
        asyncio.run(exercise())

    def assert_withheld(self, body):
        self.assertNotEqual(body["status"], "OK")
        self.assertNotIn("private-marker", str(body))
        self.assertNotIn("text", body["result"])
        self.assertNotIn("next_cursor", body["result"])

    def test_invalid_scope_and_cursors(self):
        async def check(client, rid, first):
            cursor = first["next_cursor"]
            index = await inspect(client, rid)
            self.assertIn("evidence", index["result"]["sections"])
            self.assertNotIn("text", index["result"])
            for field in ("git", "executor", "extensions", "payload", "intake_source", "baseline"):
                self.assert_withheld(await inspect(client, rid, field))
            for bad in ("", "0", "-1", "03.0", cursor + "a", "7" * 300):
                self.assert_withheld(await inspect(client, rid, "evidence", bad))
            self.assert_withheld(await inspect(client, rid, "facts", cursor))
            self.assert_withheld(await inspect(client, rid, None, cursor))
            self.assert_withheld(await inspect(client, rid, "evidence", history_query="other"))
            self.assert_withheld(await inspect(client, rid, "evidence", project_id="project:other"))
            other = dict(self.receipt, submission_key="other-input", task_id="TASK-TWO")
            second = await journey.call(client, journey.SUBMIT, receipt=other)
            self.assertEqual(second["canonical_effect"], "CANONICAL_COMMITTED")
            self.assert_withheld(await inspect(client, second["receipt_id"], "evidence", cursor))
            for bad in ("EFR-" + "0"*32, "MEM-" + "0"*26, "receipt:" + rid, "../" + rid):
                self.assert_withheld(await inspect(client, bad, "evidence"))
            empty = await inspect(client, rid, "decisions")
            self.assertEqual(empty["result"]["text"], "[]")
        self.run_read(check)

    def unbind(self):
        ActorProjectBindings(config_root=self.roots.config_root,
                             lock_root=self.roots.lock_path("actor-project-bindings")).unbind(
                                 journey.ACTOR, journey.PROJECT)

    def test_access_revoked_between_pages(self):
        async def check(client, rid, first):
            self.unbind()
            self.assert_withheld(await inspect(client, rid, "evidence", first["next_cursor"]))
        self.run_read(check)

    def test_access_revoked_during_page(self):
        from console_runtime import receipt_readback
        build = receipt_readback._page

        def revoke(*args):
            page = build(*args)
            self.unbind()
            return page

        async def check(client, rid, first):
            with patch.object(receipt_readback, "_page", side_effect=revoke) as called:
                self.assert_withheld(await inspect(client, rid, "evidence"))
                self.assertEqual(called.call_count, 1)
        self.run_read(check)

    def test_tampered_and_missing_files_are_never_cached_successes(self):
        import os

        async def check(client, rid, first):
            root = self.roots.canonical_root / "ingestion"
            source, = root.rglob("source.bin")
            envelope, = (root / "ingestion/envelopes").glob("*.json")
            report, = (root / "ingestion/receipts").glob("*.json")
            for path in (source, envelope, report):
                original = path.read_bytes()
                old = path.stat()
                try:
                    path.write_bytes(b"!" + original[1:])
                    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                    body = await inspect(client, rid, "evidence", first["next_cursor"])
                    self.assert_withheld(body)
                    self.assertNotIn(str(path), str(body))
                    path.rename(path.with_suffix(".missing"))
                    self.assert_withheld(await inspect(client, rid, "evidence"))
                finally:
                    if not path.exists():
                        path.with_suffix(".missing").rename(path)
                    path.write_bytes(original)
                self.assertEqual((await inspect(client, rid, "evidence"))["status"], "OK")
        self.run_read(check)

    def test_full_value_screened_before_splitting(self):
        from console_runtime.receipt_readback import _checked_text, _PAGE
        from console_runtime.gateway_contracts import GatewayError
        from ingestion.sensitivity import INTERNAL, UNKNOWN_REVIEW_REQUIRED

        admitted = {"class": UNKNOWN_REVIEW_REQUIRED, "canonical": INTERNAL}
        for item in ({"note": "more " + "/private/not-for-export"},
                     {"local C:/folder/item": "value"}, {"payload": {}},
                     {"internal": {"source_text": "sample"}}, {"x": "file:///tmp/hidden"},
                     {"private": "x" * (_PAGE-18) + " Bearer example"},
                     {"note": "v" * _PAGE + " restricted "},
                     {"note": "v" * _PAGE + " api_key=sample"}):
            with self.assertRaises(GatewayError):
                _checked_text(None, "ROOM", [item], admitted)

    def test_maximum_business_fields_are_not_silently_shortened(self):
        from console_runtime.receipt_readback import _checked_text, _page
        from console_runtime.receipt_schema import MAX_TEXT_CHARS, MAX_ITEMS_PER_SECTION
        from ingestion.sensitivity import INTERNAL, UNKNOWN_REVIEW_REQUIRED

        content = [{"row": "量" * MAX_TEXT_CHARS}] + [{"ok": True}] * (MAX_ITEMS_PER_SECTION-1)
        admitted = {"class": UNKNOWN_REVIEW_REQUIRED, "canonical": INTERNAL}
        raw = _checked_text(None, "ROOM", content, admitted)
        cursor, chunks = None, []
        for _ in range(20):
            row = _page({"memory_id": "example", "source_sha256": "sample"}, raw, "facts", cursor)
            chunks.append(row["text"])
            cursor = row["next_cursor"]
            if row["complete"]:
                break
        self.assertIsNone(cursor)
        self.assertEqual(json.loads("".join(chunks)), content)

    def test_changed_commit_event_is_not_authority(self):
        async def check(client, rid, first):
            path, = (self.roots.canonical_root / "ingestion/ingestion/receipts").glob("*.json")
            item = json.loads(path.read_bytes())
            item["journal"]["event_ids"][0] = "EVT-" + "0" * 26
            path.write_text(canonical_json(item), encoding="utf8")
            self.assert_withheld(await inspect(client, rid, "evidence"))
        self.run_read(check)

    def test_other_room_reference_is_withheld(self):
        from console_runtime.receipt_readback import _checked_text
        from console_runtime.gateway_contracts import GatewayError
        from ingestion.sensitivity import INTERNAL, UNKNOWN_REVIEW_REQUIRED
        from unittest.mock import Mock

        canon = Mock()
        canon.get_entity.return_value = dict(room_id="OTHER", status="ACTIVE", authority_scope="ROOM",
                                             sensitivity_class="INTERNAL")
        with self.assertRaises(GatewayError):
            _checked_text(canon, "ROOM", [{"link": "MEM-" + "0"*26}],
                          {"class": UNKNOWN_REVIEW_REQUIRED, "canonical": INTERNAL})
        canon.get_entity.assert_called_once()


if __name__ == "__main__":
    import sys
    if "--installed" in sys.argv:
        journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
