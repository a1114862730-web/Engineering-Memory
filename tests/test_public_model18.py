"""Bound temporary V2 render data without changing the published model."""
import json
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb
from runtime import readmodel_v2_sharded as rm
from runtime.sqlite_projection import _DeferredEntity
from runtime.state import _SnapshotRow, _snapshot_summary


class ShardScopeTests(unittest.TestCase):
    def test_deferred_edges_match_materialized_rows_without_container_copies(self):
        entities = {
            "R": ("ROOM", {"room_id": "R", "room_type": "GLOBAL"}),
            "P": ("PROVENANCE", {"provenance_id": "P", "room_scope": "GLOBAL"}),
            "M": ("MEMORY", {"memory_id": "M", "room_id": "R", "status": "ACTIVE",
                             "memory_type": "FACT", "freshness_status": "FRESH",
                             "provenance_refs": ["P", "X"], "evidence_refs": ["P"]}),
        }
        rows = {}
        for eid, (kind, entity) in entities.items():
            entity["entity_digest"] = eid * 64
            rows[eid] = (eid, kind, entity, entity["entity_digest"], b"", json.dumps(entity))
        builder = object.__new__(rm.ReadModelBuilderV2)
        builder._verified_rows = lambda: (rows, None)
        from unittest.mock import Mock
        builder._projection = Mock()
        expected, grouped, _, _ = builder._build_inputs()
        for eid in ("P", "M"):
            _, kind, entity, digest, raw_digest, raw = rows[eid]
            row = _SnapshotRow(kind, 0, 1, b"", _snapshot_summary(kind, eid, entity))
            view = _DeferredEntity(raw, eid, digest, row)
            rows[eid] = (eid, kind, view, digest, raw_digest, raw)
        with patch.object(_DeferredEntity, "get", side_effect=AssertionError("copied edge")):
            actual, buckets, _, _ = builder._build_inputs()
        self.assertEqual(buckets, grouped)
        for key in ("_digests", "_references", "_provenance_used_by"):
            self.assertEqual(actual[key], expected[key])

    def test_digest_positions_cover_offset_zero_repetitions_and_missing_values(self):
        digest = "a" * 64
        token = '"entity_digest":"' + digest + '"'
        dump = "{" + token + "}"
        self.assertEqual(rb._build_digest_position_index(token), {digest: 0})
        self.assertTrue(rb._canonical_dump_present(token, token, {}, entity_digest=digest))
        self.assertTrue(rb._canonical_dump_present(token + dump + token, dump, {}, entity_digest=digest))
        self.assertFalse(rb._canonical_dump_present(token + token, dump, {}, entity_digest=digest))
        self.assertFalse(rb._canonical_dump_present("{}", dump, {}, entity_digest=digest))

    def test_large_output_scans_each_object_before_releasing_it(self):
        data = {"entries": [{"nested": [{"fields": ["test", "fixture"]}]}] * 6000,
                "metadata": {"secret": [{"token": "password='x'"}]}}
        text = json.dumps(data)
        expected = rb._scan_content(data)
        self.assertTrue(all(expected))
        original = json.loads
        decoded = []

        def observe(value, **kwargs):
            result = original(value, **kwargs)
            decoded.append(result)
            return result

        with patch.object(rb.json, "loads", side_effect=observe):
            self.assertEqual(rb._scan_output_content("rooms/a/memories/shard-00.json", text), expected)
        self.assertIsNone(decoded[0], "large shard retained a complete second tree")
        with self.assertRaises(rb.BuildInvalidError):
            rb._scan_output_content("rooms/a/memories/shard-00.json", text[:-1])

    def test_large_render_releases_detached_records_between_dirty_shards(self):
        from test_public_readmodel_cost import ReadModelCostTests
        fixture = ReadModelCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        writer = fixture.writer
        builder = fixture.builder
        saved = builder._validate_dirty_files
        seen = []

        def inspect(dirty, paths, snapshot):
            seen.extend(snapshot["entities"]._detached)
            result = saved(dirty, paths, snapshot)
            seen.extend(snapshot["entities"]._detached)
            return result

        with patch.object(rb, "_ENTITY_ENTRY_CACHE", {}) as cache, \
                patch.object(rb, "_ENTITY_ENTRY_CACHE_MAX", 1), \
                patch.object(builder, "_validate_dirty_files", side_effect=inspect):
            actual = builder.build(commit=False)
            self.assertNotIn(fixture.first, seen)
            self.assertNotIn(fixture.prov, seen)
            self.assertFalse(cache)
        with patch.object(writer, "_rw_cached_snap", None):
            expected = builder.build(commit=False)
        self.assertEqual(actual["manifest"]["files"], expected["manifest"]["files"])
        self.assertEqual(actual["manifest"]["output_digest"], expected["manifest"]["output_digest"])
