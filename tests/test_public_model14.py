"""Build-local provenance edges must yield the original v0.2 fingerprint bytes."""
from hashlib import sha256
import json
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb
from runtime.readmodel_v2_sharded import ReadModelBuilderV2


class IncrementalInputTests(unittest.TestCase):
    def inputs(self, rows):
        builder = object.__new__(ReadModelBuilderV2)
        entities = {"R": {"entity_type": "ROOM", "entity": {"room_id": "R"}}}
        for eid, kind, fields in rows:
            entity = {kind.lower() + "_id": eid, "room_id": "R", "room_scope": "R",
                      "entity_digest": "digest-" + eid, **fields}
            entities[eid] = {"entity_type": kind, "entity": entity}
        data = {"entities": entities, "rooms": {"R": entities["R"]["entity"]}}
        with patch.object(builder, "_verified_rows", return_value=(None, None)), \
                patch.object(builder, "_load_snapshot", return_value=data):
            snapshot, grouped, index, _ = builder._build_inputs()
        return builder, snapshot, grouped["R"], index

    def check_fp(self, inputs, kind, lines):
        builder, snapshot, grouped, index = inputs
        prefix = "0.2|0.2.0|R|ACTIVE|1|" + kind + "|2026-01-01\n"
        expected = sha256((prefix + lines).encode()).hexdigest()
        actual = builder._shard_fingerprint(
            snapshot, "R", "ACTIVE", True, kind, grouped[kind],
            "2026-01-01", index, snapshot["_provenance_used_by"])
        self.assertEqual(actual, expected)

    def test_one_to_one_edges_keep_only_immutable_id_strings(self):
        refs = ["PROV-1"]
        data = self.inputs([("MEM-1", "MEMORY", {"provenance_refs": refs}),
                            ("PROV-1", "PROVENANCE", {})])
        snapshot = data[1]
        refs[0] = "changed"
        self.assertEqual(snapshot["_references"]["MEM-1"], "PROV-1")
        self.assertEqual(snapshot["_provenance_used_by"]["PROV-1"], "MEM-1")
        self.check_fp(data, "MEMORY", "MEM-1|digest-MEM-1||||PROV-1:digest-PROV-1|\n")
        self.check_fp(data, "PROVENANCE", "PROV-1|digest-PROV-1|||||MEM-1\n")

    def test_shared_sources_missing_and_duplicate_refs_keep_exact_bytes(self):
        data = self.inputs([
            ("M2", "MEMORY", {"provenance_refs": ["P"]}),
            ("M1", "MEMORY", {"provenance_refs": ["Q", "P", "Q"], "evidence_refs": ["P"]}),
            ("D", "DECISION", {"evidence_refs": ["P"]}),
            ("P", "PROVENANCE", {}), ("Z", "PROVENANCE", {})])
        self.check_fp(data, "MEMORY", "M1|digest-M1||||P:digest-P,Q:MISSING|\n"
                      "M2|digest-M2||||P:digest-P|\n")
        self.check_fp(data, "PROVENANCE", "P|digest-P|||||D,M1,M2\nZ|digest-Z|||||\n")

    def test_lineage_and_conflicts_remain_part_of_every_bucket_digest(self):
        def edge(key, kind):
            return (key, "RELATION", {"relation_type": kind, "status": "ACTIVE",
                                      "from_entity_id": "A", "to_entity_id": "B"})
        data = self.inputs([("A", "MEMORY", {}), ("B", "MEMORY", {}),
                            edge("C", "CONTRADICTS"), edge("S", "SUPERSEDES")])
        self.check_fp(data, "MEMORY", "A|digest-A|B||B||\nB|digest-B||A|A||\n")

    def test_rendered_owner_ids_are_detached_and_stay_whole_after_append(self):
        from test_public_readmodel_cost import ReadModelCostTests
        fixture = ReadModelCostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()

        def owners():
            shard, = fixture.out.rglob("provenance/shard-*.json")
            return json.loads(shard.read_bytes())["entries"][0]["derived"]["referenced_by"]

        self.assertEqual(owners(), [fixture.first])
        event = fixture.memory(4)
        fixture.writer.apply_event(event)
        fixture.writer.bind_checkpoint(fixture.engine.create_checkpoint())
        result = fixture.builder.build()
        self.assertEqual(owners(), [fixture.first, "MEM-" + "4".zfill(26)])
        fixture.assert_full_render(result)

    def test_clean_scan_entries_share_no_mutable_results_or_rule_state(self):
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_CACHE", {}))
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_RULES", None))

        @rb._reuse_build_scans
        def check():
            samples = ["fixture://A", "fixture://B"]
            high, words = rb._scan_content(samples)
            self.assertFalse(high or words)
            high.add("mutated")
            words.add("mutated")
            for cache in (rb._BUILD_SCAN_CACHE.get()["values"], rb._PERSISTENT_SCAN_CACHE):
                self.assertIs(cache[samples[0]], cache[samples[1]])
            self.assertEqual(rb._scan_content(samples), (set(), set()))
            self.assertTrue(rb._scan_content("password='x'")[0])
            self.assertTrue(rb._scan_content("password field")[1])
            self.assertEqual(rb._scan_content(samples), (set(), set()))
            with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("fixture")]):
                self.assertEqual(rb._scan_content(samples)[0], {"fixture"})
            self.assertEqual(rb._scan_content(samples), (set(), set()))

        check()
