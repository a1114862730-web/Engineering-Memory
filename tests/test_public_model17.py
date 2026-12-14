"""Incremental output scans must agree with exhaustive traversal."""
import json
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb
from runtime.readmodel_v2_sharded import ReadModelBuilderV2, shard_bucket_for_entity


class ModelBucketTests(unittest.TestCase):
    def test_interleaved_members_retain_exact_bucket_order_and_digest(self):
        import hashlib
        builder = object.__new__(ReadModelBuilderV2)
        builder.shard_count = 7
        ids = sorted("M%d" % n for n in range(100))
        snapshot = {"_digests": {k: "D" + k for k in ids}, "_references": {"M4": "X"}}
        rel = {"supersedes_in": {}, "supersedes_out": {}, "contradicts": {}}
        buckets = builder._bucket_fingerprints(
            snapshot, "R", "ACTIVE", True, "MEMORY", ids, "", rel, {})
        self.assertEqual(len(buckets), 7)
        for index, (members, digest) in buckets.items():
            expected = [k for k in ids if shard_bucket_for_entity(k, 7) == index]
            self.assertEqual(members, expected)
            text = "0.2|0.2.0|R|ACTIVE|1|MEMORY|\n"
            for key in expected:
                ref = "X:MISSING" if key == "M4" else ""
                text += f"{key}|D{key}||||{ref}|\n"
            self.assertEqual(digest, hashlib.sha256(text.encode()).hexdigest())


class ModelScanTests(unittest.TestCase):
    def test_one_rule_snapshot_per_document_of_cached_strings(self):
        class CountingRules(list):
            iterations = 0

            def __iter__(self):
                self.iterations += 1
                return super().__iter__()

        rules = CountingRules(rb.HIGH_RISK_SECRET_PATTERNS)
        text = json.dumps([{"key": ["value", "value"]}] * 200)

        @rb._reuse_build_scans
        def check():
            rb._scan_content(["key", "value"])
            rules.iterations = 0
            self.assertEqual(rb._scan_output_content("shard.json", text), (set(), set()))
            self.assertEqual(rules.iterations, 1)
            with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("value")]):
                self.assertEqual(rb._scan_output_content("shard.json", text), ({"value"}, set()))
            self.assertEqual(rb._scan_output_content("shard.json", text), (set(), set()))

        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", rules):
            check()

    def test_nested_hits_including_keys_survive_cache_exhaustion(self):
        values = ["fixture", "password='x'", {"token": [{"secret": "fixture"}]}]
        expected = rb._scan_content(values)
        self.assertTrue(all(expected))

        @rb._reuse_build_scans
        def check():
            for _ in range(2):
                self.assertEqual(rb._scan_content(values), expected)
                self.assertEqual(rb._scan_output_content("index.json", json.dumps(values)), expected)
                self.assertEqual(rb._scan_content(["fixture"]), (set(), set()))

        for limit in (0, 1, 1000):
            with patch.object(rb, "_BUILD_SCAN_MAX_ENTRIES", limit):
                check()
