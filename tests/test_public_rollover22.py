"""Re-evaluate dates, scan output again and retain exact dump rejection."""
import json
from datetime import date
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb, readmodel_v2_sharded as shards
from runtime.jcs import canonical_json
import test_public_readmodel_cost as fixtures


class RolloverTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReadModelCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.builder = self.f.builder

    def test_rollover_recomputes_eligibility_and_matches_detached_build(self):
        original = self.f.append

        def expiring(kind, n, fields):
            fields.update(valid_from="2026-09-12T00:00:00Z",
                          valid_to="2026-09-13T00:00:00Z", freshness_status="FRESH")
            return original(kind, n, fields)

        with patch.object(self.f, "append", side_effect=expiring):
            event = self.f.memory(4)
        self.f.writer.apply_event(event)
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        for day, reason in [(11, "temporal_not_yet_effective"), (12, None), (13, None),
                            (14, "temporal_expired"), (12, None)]:
            date = f"2026-09-{day:02d}"
            self.builder.as_of = date + "T23:59:59Z"
            result = self.builder.build()
            self.f.assert_full_render(result)
            # Adding the owner invalidates its source. Later date changes
            # rebuild every memory but keep the one unchanged source.
            self.assertEqual(result["stats"]["shards_reused"], 0 if day == 11 else 1)
            files = (self.f.out / "rooms").glob("*/memories/shard-*.json")
            eligibility, = [e["eligibility"] for p in files
                            for e in json.loads(p.read_text(encoding="utf8"))["entries"]
                            if e["entity_id"] == "MEM-" + str(4).zfill(26)]
            self.assertEqual(eligibility["as_of"], date)
            self.assertEqual([r for r in eligibility["reasons"] if r.startswith("temporal_")],
                             [reason] if reason else [])
            self.assertEqual(self.builder.build()["stats"]["shards_rebuilt"], 0)

    def test_cross_file_raw_dump_still_rejected(self):
        saved = self.builder._validate_dirty_files

        def inject(dirty, paths, snapshot):
            self.assertIn(self.f.first, snapshot["_has_extensions"])
            entity = snapshot["entities"][self.f.first]["entity"]
            dirty["catalog/lineage-index.md"] += "\n" + canonical_json(entity)
            saved(dirty, paths, snapshot)
        with patch.object(self.builder, "_validate_dirty_files", side_effect=inject):
            with self.assertRaisesRegex(rb.BuildInvalidError, "canonical_json dump"):
                self.builder.build(commit=False)

    def test_decision_boundary_and_hidden_field_block(self):
        snapshot, _, relations, _ = self.builder._build_inputs()
        decision = dict(decision_id="D", decision_status="ACCEPTED", room_id=self.f.room,
                        evidence_refs=[self.f.prov], effective_from="2026-09-12",
                        effective_to="2026-09-13", sensitivity_class="PUBLIC", extensions={})
        snapshot["entities"] = dict(snapshot["entities"])
        snapshot["entities"]["D"] = {"entity_type": "DECISION", "entity": decision}
        for day, allowed in ((11, False), (12, True), (13, True), (14, False)):
            stamp = date(2026, 9, day)
            entries = self.builder._shard_entries(snapshot, "DECISION", ["D"], stamp,
                                                  relations, [], [])
            doc = json.loads(self.builder._shard_text(self.f.room, "DECISION", 0, True, entries))
            field = doc["entries"][0]["eligibility"]
            self.assertEqual(field["as_of"], stamp.isoformat())
            self.assertIs(field["eligible"], allowed)
        decision["extensions"]["nested"] = ["synthetic_scan_test"]
        blocked = []
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("^synthetic_scan_test$")]):
            entries = self.builder._shard_entries(snapshot, "DECISION", ["D"], stamp,
                                                  relations, blocked, [])
            text = self.builder._shard_text(self.f.room, "DECISION", 0, True, entries)
        self.assertNotIn("synthetic_scan_test", text)
        self.assertEqual(blocked, [{"entity_id": "D", "reason": "secret_pattern_hit"}])

    def test_output_edit_invalidates_scan_even_if_path_is_unchanged(self):
        saved = self.builder._validate_dirty_files

        def inject(dirty, paths, snapshot):
            path = next(iter(snapshot["_scanned_outputs"]))
            doc = json.loads(dirty[path])
            doc["new"] = "marker_for_changed_text"
            dirty[path] = canonical_json(doc)
            saved(dirty, paths, snapshot)

        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("marker_for_changed_text")]), \
                patch.object(self.builder, "_validate_dirty_files", side_effect=inject):
            with self.assertRaisesRegex(rb.BuildInvalidError, "pattern"):
                self.builder.build(commit=False)

    def test_rules_changed_after_shard_output_force_rescan(self):
        saved = self.builder._validate_dirty_files

        def inspect(dirty, paths, snapshot):
            self.assertTrue(snapshot["_scanned_outputs"])
            with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("^Fact 3$")]):
                saved(dirty, paths, snapshot)
        with patch.object(self.builder, "_validate_dirty_files", side_effect=inspect):
            with self.assertRaisesRegex(rb.BuildInvalidError, "pattern"):
                self.builder.build(commit=False)

    def test_original_scan_and_final_dump_check_remain_independent(self):
        saved = self.builder._validate_dirty_files

        def include_room_digest(dirty, paths, snapshot):
            # The default catalog does not contain the room digest. Add a
            # candidate that must take the exact comparison path.
            room = snapshot["entities"][self.f.room]["entity"]
            self.assertNotIn("extensions", room)
            marker = canonical_json({"entity_digest": room["entity_digest"]})
            dirty["catalog/lineage-index.md"] += "\n" + marker
            saved(dirty, paths, snapshot)

        with patch.object(shards, "_scan_output_content", wraps=rb._scan_output_content) as calls, \
                patch.object(self.builder, "_validate_dirty_files", side_effect=include_room_digest), \
                patch.object(shards, "_canonical_dump_present",
                             wraps=rb._canonical_dump_present) as checks:
            result = self.builder.build(commit=False)
        files = result["files"]
        paths = [path for path in files if "/shard-" in path]
        self.assertTrue(paths)
        self.assertCountEqual([call.args[0] for call in calls.call_args_list
                               if "/shard-" in call.args[0]], paths)
        self.assertTrue(checks.called)  # room lacks the required omission
        for call in checks.call_args_list:
            self.assertNotIn('"extensions":', call.args[1])
