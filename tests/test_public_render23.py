"""Parallel rendering must be interchangeable with a detached serial build."""
from collections import OrderedDict
import json
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb, readmodel_v2_sharded as v2
import test_public_readmodel_cost as fixtures


class RenderTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.ReadModelCostTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.builder = f.builder
        self.builder.as_of = "2027-03-04T00:00:00Z"
        self.enterContext(patch.object(v2, "_PARALLEL_MIN", 1))
        self.enterContext(patch.object(v2, "_PUBLICATIONS", OrderedDict()))

    def test_real_workers_preserve_output_and_dates(self):
        with patch.object(v2, "_render_request", wraps=v2._render_request) as send:
            for stamp in ["2027-03-04", "2027-03-05", "2027-03-01"]:
                v2._PUBLICATIONS.clear()  # Exercise both workers on each cold date.
                self.builder.as_of = stamp
                result = self.builder.build()
                self.assertEqual(result["stats"]["shards_parallel"], 2)
                self.f.assert_full_render(result)
        self.assertEqual(send.call_count, 6)

    def test_corruption_or_denial_uses_serial_renderer(self):
        original = v2._render_request
        stale = []

        def damaged(workers, packet):
            reply = original(workers, packet)
            self.assertIsNotNone(reply)
            stale.append(reply)
            return reply[:-1] + bytes([reply[-1] ^ 1])

        for index, reply in enumerate([damaged, lambda *_: stale[0], lambda *_: None, lambda *_: b"-"]):
            self.builder.as_of = "2027-04-0%d" % (index + 1)
            with patch.object(v2, "_render_request", side_effect=reply) as send:
                result = self.builder.build()
            self.assertTrue(send.called)
            self.assertEqual(result["stats"]["shards_parallel"], 0)
            self.f.assert_full_render(result)

    def test_new_rules_do_not_reuse_published_clean_shards(self):
        self.builder.build()
        rules = rb.HIGH_RISK_SECRET_PATTERNS + [re.compile(r"fixture://example")]
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", rules), \
                patch.object(v2, "_render_request", side_effect=AssertionError("custom rules")):
            with self.assertRaisesRegex(rb.BuildInvalidError, "pattern"):
                self.builder.build()
        self.f.assert_full_render(self.builder.build())

    def test_same_day_append_updates_reverse_owners_and_blocked_audit(self):
        self.builder.build()
        event = self.f.memory(4, "CONFIDENTIAL")
        self.f.writer.apply_event(event)
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        result = self.builder.build()
        self.assertEqual(result["stats"]["shards_parallel"], 1)
        self.assertEqual(result["blocked_entities"][0]["reason"], "sensitivity_redacted")
        self.f.assert_full_render(result)
        path, = self.f.out.rglob("provenance/shard-*.json")
        record = json.loads(path.read_bytes())["entries"][0]
        self.assertEqual(record["derived"]["referenced_by"], [self.f.first, "MEM-" + "4".zfill(26)])

    def test_output_changed_after_parallel_render_is_rescanned(self):
        saved = self.builder._validate_dirty_files

        def inject(files, paths, snapshot):
            path, = [p for p in files if "/memories/shard-" in p]
            self.assertIs(files[path], snapshot["_scanned_outputs"][path][0])
            files[path] = files[path].replace("Fact 3", "changed for test")
            saved(files, paths, snapshot)

        original = v2._scan_output_content

        def detect(path, text):
            if "changed for test" in text:
                return {"synthetic"}, set()
            return original(path, text)

        with patch.object(self.builder, "_validate_dirty_files", side_effect=inject), \
                patch.object(v2, "_scan_output_content", side_effect=detect):
            with self.assertRaisesRegex(rb.BuildInvalidError, "synthetic"):
                self.builder.build()

    def test_parallel_bucket_does_not_lose_active_relation_edges(self):
        original = self.builder._build_inputs
        def inputs():
            snapshot, groups, index, check = original()
            index["contradicts"][self.f.first] = [
                {"relation_id": "edge", "from_entity_id": self.f.first, "to_entity_id": "other"}]
            return snapshot, groups, index, check
        with patch.object(self.builder, "_build_inputs", side_effect=inputs):
            result = self.builder.build()
            self.f.assert_full_render(result)
            self.assertEqual(result["stats"]["shards_parallel"], 1)

    def test_thread_quota_does_not_abort_the_writer(self):
        with patch.object(v2.ThreadPoolExecutor, "submit", side_effect=RuntimeError("no threads")):
            result = self.builder.build()
        self.assertEqual(result["stats"]["shards_parallel"], 0)
        self.f.assert_full_render(result)

    def test_launch_denied_falls_back_once_and_leaves_slots_available(self):
        with patch.object(v2.journal.subprocess, "Popen", side_effect=PermissionError("denied")) as spawn:
            result = self.builder.build()
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(result["stats"]["shards_parallel"], 0)
        self.f.assert_full_render(result)
        self.builder.as_of = "2027-03-05"
        v2._PUBLICATIONS.clear()
        self.assertEqual(self.builder.build()["stats"]["shards_parallel"], 2)

    def test_frame_limit_uses_ordinary_writer(self):
        with patch.object(v2.journal, "_FRAME_LIMIT", 64), \
                patch.object(v2, "_render_request", side_effect=AssertionError("oversized request")):
            result = self.builder.build()
        self.assertEqual(result["stats"]["shards_parallel"], 0)
        self.f.assert_full_render(result)

    def test_policy_change_during_staging_does_not_publish(self):
        path = self.f.out / "manifest.json"
        original = path.read_bytes()
        commit = self.builder._commit_incremental

        def change(*args, **kwargs):
            with patch.dict(rb.READMODEL_FIELD_POLICY["MEMORY"], claim="OMIT"):
                return commit(*args, **kwargs)

        with patch.object(self.builder, "_commit_incremental", side_effect=change):
            with self.assertRaisesRegex(rb.BuildNotPublishableError, "policy"):
                self.builder.build()
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.f.root.glob("generated.tmp-*")))

    def test_frame_limit_is_inclusive_for_response_and_excess_declines(self):
        from io import BytesIO

        def round_trip(workers, packet):
            reply = v2._render_one(packet)
            self.assertGreater(len(reply), 64)
            with patch.object(v2.journal, "_FRAME_LIMIT", len(reply)):
                self.assertEqual(v2._render_one(packet), reply)
            stream = BytesIO()
            v2.journal._send_frame(stream, reply)
            stream.seek(0)
            self.assertEqual(v2.journal._read_frame(stream, len(reply)), reply)
            stream.seek(0)
            with self.assertRaises(ValueError):
                v2.journal._read_frame(stream, len(reply) - 1)
            with patch.object(v2.journal, "_FRAME_LIMIT", len(reply) - 1):
                self.assertEqual(v2._render_one(packet), b"-")
            return reply

        with patch.object(v2, "_render_request", side_effect=round_trip):
            result = self.builder.build()
        self.assertEqual(result["stats"]["shards_parallel"], 2)
        self.f.assert_full_render(result)

    def test_lazy_projection_exports_keep_caller_identity(self):
        from runtime.sqlite_projection import HEALTH_CURRENT_AT_CHECKPOINT, SQLiteProjection
        self.assertIs(v2.SQLiteProjection, SQLiteProjection)
        self.assertEqual(rb.HEALTH_CURRENT_AT_CHECKPOINT, HEALTH_CURRENT_AT_CHECKPOINT)
        with self.assertRaises(AttributeError):
            getattr(v2, "unrelated_missing_name")
