"""A date change never exempts provenance from current input and output checks."""
from collections import OrderedDict
import json
import os
import shutil
import unittest
from unittest.mock import patch

from runtime import readmodel_v2_sharded as v2
import test_public_readmodel_cost as fixtures


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.published = self.enterContext(patch.object(v2, "_PUBLICATIONS", OrderedDict()))
        self.f = fixtures.ReadModelCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.out = self.f.out
        self.source, = self.out.glob("rooms/*/provenance/shard-*.json")

    def render(self, day, reused):
        builder = v2.ReadModelBuilderV2(self.f.writer, self.out)
        builder.as_of = self.f.builder.as_of = day
        result = builder.build()
        self.assertEqual(result["stats"]["shards_reused"], reused)
        self.f.assert_full_render(result)
        return result

    def test_new_builder_at_midnight_and_backward_keeps_only_the_source(self):
        source = self.source.read_bytes()
        for day in ("2027-01-01", "2027-01-02", "2026-12-31"):
            with patch.object(v2.ReadModelBuilderV2, "_shard_entries",
                              autospec=True, side_effect=v2.ReadModelBuilderV2._shard_entries) as calls:
                self.render(day, 1)
            # First call is the actual render. The last two are the detached oracle.
            self.assertEqual([c.args[2] for c in calls.call_args_list],
                             ["MEMORY", "MEMORY", "PROVENANCE"])
            self.assertEqual(source, self.source.read_bytes())

    def test_mutated_provenance_rebuilds_even_when_its_inputs_match(self):
        source = self.source.read_bytes()
        self.source.write_bytes(source.replace(b"fixture://example", b"fixture://changed"))
        self.assertNotEqual(source, self.source.read_bytes())
        self.render("2027-03-04", 0)
        self.assertEqual(self.source.read_bytes(), source)

    def test_manifest_requires_exact_bytes_including_whitespace(self):
        path = self.out / "manifest.json"
        path.write_bytes(path.read_bytes() + b" ")
        self.render("2027-03-04", 0)
        self.render("2027-03-05", 1)

    def test_identical_tree_at_another_destination_is_cold(self):
        copy = self.f.root / "other"
        shutil.copytree(self.out, copy)
        builder = v2.ReadModelBuilderV2(self.f.writer, copy)
        first = builder.build()
        self.assertEqual(first["stats"]["shards_reused"], 0)
        self.assertEqual(builder.build()["stats"]["shards_reused"], 2)
        self.assertEqual(first["files"], self.f.builder.build(commit=False)["manifest"]["files"])

    def test_eviction_and_non_integer_count_do_not_reuse(self):
        with patch.object(v2, "_PUBLICATION_LIMIT", 1):
            b = v2.ReadModelBuilderV2(self.f.writer, self.out, shard_count=1)
            b.build()
            self.assertEqual(len(self.published), 1)
            other = v2.ReadModelBuilderV2(self.f.writer, self.out, shard_count=True)
            self.assertEqual(other.build()["stats"]["shards_reused"], 0)
            self.assertEqual(b.build()["stats"]["shards_reused"], 0)
            self.render("2027-03-04", 0)

    def test_audit_findings_survive_a_date_change(self):
        self.f.writer.apply_event(self.f.memory(4, "CONFIDENTIAL"))
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        self.published.clear()
        for day in ("2027-03-04", "2027-03-05"):
            self.assertEqual(self.render(day, 0)["blocked_entities"],
                             [{"entity_id": "MEM-" + "4".zfill(26), "reason": "sensitivity_redacted"}])
            self.assertFalse(self.published)

    def test_keyword_in_provenance_cannot_disappear_at_midnight(self):
        event = self.f.append("PROVENANCE", 5, {
            "room_scope": self.f.room, "claim_domain": "RUNTIME",
            "verification_status": "SYNTHETIC", "authority_level": "SYNTHETIC",
            "captured_at": "2026-01-01T00:00:00Z", "source_type": "SYNTHETIC_FIXTURE",
            "source_ref": "fixture://token/example", "content_hash": "a" * 64,
        })
        self.f.writer.apply_event(event)
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        self.published.clear()
        for day in ("2027-03-04", "2027-03-05"):
            self.render(day, 0)
            audit = json.loads((self.out / "manifest.json").read_bytes())["sanitization"]
            self.assertTrue(audit["flagged_keyword_only"])
            self.assertFalse(self.published)

    def test_lost_worker_on_refill_preserves_all_remaining_buckets(self):
        for n in range(4, 16):
            self.f.writer.apply_event(self.f.memory(n))
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        submit = v2.ThreadPoolExecutor.submit
        sent = []

        def refill(pool, method, workers, packet):
            sent.append(packet)
            if len(sent) == 4:
                return submit(pool, lambda: None)
            return submit(pool, method, workers, packet)

        with patch.object(v2.ThreadPoolExecutor, "submit", refill), patch.object(v2, "_PARALLEL_MIN", 1):
            result = self.render("2027-03-04", 0)
        self.assertEqual(len(sent), 6)
        self.assertEqual(result["stats"]["shards_parallel"], 3)
        self.assertGreater(result["stats"]["shards_total"], 6)
        # Exercise an exception delivered by a future with all slots busy.
        self.published.clear()
        with patch.object(v2, "_PARALLEL_MIN", 1), \
                patch.object(v2, "_render_request", side_effect=BrokenPipeError("synthetic pipe")) as send:
            fallback = self.render("2027-03-05", 0)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(fallback["stats"]["shards_parallel"], 0)
        self.published.clear()
        with patch.object(v2, "_PARALLEL_MIN", 1):
            retry = self.render("2027-03-05", 0)
        self.assertEqual(retry["stats"]["shards_parallel"], retry["stats"]["shards_total"])

    def test_batched_packet_preserves_unicode_and_escaped_json(self):
        original = self.f.append
        claim = '字面量 \\" },{ \n多行 [测试] 😀'

        def changed(kind, n, fields):
            fields["claim"] = claim
            return original(kind, n, fields)

        with patch.object(self.f, "append", side_effect=changed):
            for n in range(4, 15):
                self.f.writer.apply_event(self.f.memory(n))
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        with patch.object(v2, "_PARALLEL_MIN", 1):
            result = self.render("2027-03-04", 0)
        self.assertGreater(result["stats"]["shards_parallel"], 3)
        self.assertEqual(result["stats"]["shards_parallel"], result["stats"]["shards_total"])
        items = [e["fields"]["claim"] for p in self.out.glob("rooms/*/memories/shard-*.json")
                 for e in json.loads(p.read_bytes())["entries"]]
        self.assertEqual(items.count(claim), 11)

    @unittest.skipUnless(hasattr(os, "register_at_fork"), "requires fork")
    def test_fork_clears_inherited_publications_and_locked_mutex(self):
        self.assertTrue(self.published)
        with v2._PUBLICATION_LOCK:
            pid = os.fork()
            if pid == 0:
                ready = not v2._PUBLICATIONS and v2._PUBLICATION_LOCK.acquire(blocking=False)
                os._exit(0 if ready else 1)
            _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertTrue(self.published)
