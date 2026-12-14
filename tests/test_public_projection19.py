"""Bound projections check all rows without eagerly wrapping each snapshot value."""
import json
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
import test_public_fast_projection as fast


class CompactRowsTests(unittest.TestCase):
    def setUp(self):
        f = fast.FastProjectionTests()
        self.addCleanup(f.doCleanups)
        self.reader, self.fixture = f.replay()
        self.enterContext(patch.object(db, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))

    def test_cold_scan_does_not_allocate_a_wrapper_for_every_untouched_row(self):
        with patch.object(db._DeferredEntity, "__init__", side_effect=AssertionError("eager object")):
            self.assertTrue(self.reader.verify()[0])
            self.assertEqual(self.reader.entities(), self.fixture.rows)
            self.assertEqual(len(self.reader.entities_by_type("ROOM")), 2)

    def test_fts_and_negative_filters_do_not_expand_an_entire_projection(self):
        from contextlib import closing
        from runtime.fts5_discovery import Fts5DiscoveryIndex
        with closing(db.SQLiteProjection(self.fixture.root)) as writer, closing(
                Fts5DiscoveryIndex(self.fixture.root, writer)) as index:
            index.rebuild()
        self.assertTrue(self.reader.verify()[0])
        with closing(Fts5DiscoveryIndex(self.fixture.root, self.reader, read_only=True,
                                        projection_pinned=True)) as index:
            with patch.object(db._DeferredEntity, "__init__", side_effect=AssertionError("eager object")):
                self.assertTrue(index.verify()[0])
                self.assertEqual(self.reader.memory_candidates(policy=True), [])
                self.assertEqual(self.reader.memory_candidates(statuses=("ARCHIVED",)), [])
        key = next(r["entity_id"] for r in self.fixture.rows if r["entity_type"] == "MEMORY")
        self.assertEqual([e["memory_id"] for e in self.reader.memory_candidates(superseded_ids={key})],
                         [key])

    def test_writer_keeps_its_own_rows_and_only_expands_requested_entities(self):
        from contextlib import closing
        self.assertTrue(self.reader.verify()[0])
        key = next(r["entity_id"] for r in self.fixture.rows if r["entity_type"] == "MEMORY")
        with closing(db.SQLiteProjection(self.fixture.root)) as writer:
            with patch.object(db._DeferredEntity, "__init__", side_effect=AssertionError("all rows")):
                writer.open()
                self.assertTrue(writer._rw_cached_snap)
                self.assertEqual(writer._state.aggregate_digest(), self.reader.state_digest())
            snap = writer._rw_cached_snap
            self.assertEqual(list(snap["parsed_by_id"]), snap["ordered_ids"])
            item = snap["parsed_by_id"][key]
            self.assertEqual(item[0], key)
            self.assertEqual(item[4].hex(), item[3])
            self.assertEqual(db._copy_decoded_json(item[2]), json.loads(item[5]))
            writer._state._entities[key][1].clear()
            self.assertEqual(db._copy_decoded_json(snap["parsed_by_id"][key][2]), json.loads(item[5]))
            self.assertNotEqual(writer._state.aggregate_digest(), self.reader.state_digest())
            self.assertEqual(self.reader.entities(), self.fixture.rows)

    def test_writer_inserts_between_ids_without_mutating_either_pinned_reader(self):
        from contextlib import closing
        from runtime.engine import JournalEngine
        from test_public_storage import append_room

        self.assertTrue(self.reader.verify()[0])
        root = self.fixture.root
        with closing(JournalEngine(root)) as engine, closing(db.SQLiteProjection(root)) as writer:
            engine.open()
            writer.open()
            self.assertIsInstance(writer._rw_cached_snap["parsed_by_id"], db._WriterRows)
            readers = []
            for number in (9, 8):
                event = append_room(engine, number)
                cp = engine.create_checkpoint()
                writer.apply_event(event)
                writer.bind_checkpoint(cp)
                fresh = self.enterContext(closing(db.SQLiteProjection(root, read_only=True)))
                self.assertTrue(fresh.verify(cp)[0])
                self.assertEqual(fresh.state_digest(), engine.state.aggregate_digest())
                expected = writer.entities()
                self.assertEqual(fresh.entities(), expected)
                self.assertEqual([row["entity_id"] for row in expected], sorted(
                    row["entity_id"] for row in expected))
                readers.append((fresh, expected, cp))
            self.assertEqual(self.reader.entities(), self.fixture.rows)
            for pinned, rows, prior in readers:
                self.assertTrue(pinned.verify(prior)[0])
                self.assertEqual(pinned.entities(), rows)
        with patch.object(db, "_proj_verified_cache", {}):
            with closing(db.SQLiteProjection(root, read_only=True)) as cold:
                self.assertTrue(cold.verify(cp)[0])
                self.assertEqual(cold.entities(), expected)

    def test_absent_types_do_not_scan_or_grow_the_verified_cache(self):
        from contextlib import closing
        self.assertTrue(self.reader.verify()[0])
        entry = self.reader._ro_verified_entry
        methods = db._VerifiedRows
        with closing(db.SQLiteProjection(self.fixture.root, read_only=True)) as peer:
            self.assertTrue(peer.verify()[0])
            self.assertIs(peer._ro_verified_entry, entry)
            with patch.object(methods, "entities_of_type", autospec=True,
                              side_effect=methods.entities_of_type) as scans:
                for view in (self.reader, peer):
                    for name in ("RELATION", "DECISION", "RELATION", "RELATION"):
                        self.assertEqual(view.entities_by_type(name), [])
                self.assertEqual(scans.call_count, 0)
                for i in range(100):
                    self.assertEqual(self.reader.entities_by_type(f"unused-{i}"), [])
                self.assertEqual(scans.call_count, 0)
                self.assertFalse(entry.get("by_type"))
                self.assertEqual(len(peer.entities_by_type("ROOM")), 2)
                self.assertEqual(len(self.reader.entities_by_type("ROOM")), 2)
                self.assertEqual(scans.call_count, 1)

    def test_type_membership_is_local_to_the_verified_generation(self):
        one, two = self.fixture.rows[:2]
        previous = db._VerifiedRows((one,), {})
        fresh = db._VerifiedRows((one, dict(two, entity_type="INCIDENT")), {})
        self.assertNotIn("INCIDENT", previous.kinds)
        self.assertIn("INCIDENT", fresh.kinds)
        self.assertIsInstance(fresh.kinds, frozenset)

    def test_materializing_typed_results_cannot_change_future_reads(self):
        self.assertTrue(self.reader.verify()[0])
        for kind in ("MEMORY", "PROVENANCE", "ROOM"):
            expected = [json.loads(r["canonical_json"]) for r in self.fixture.rows
                        if r["entity_type"] == kind]
            self.assertTrue(expected)
            values = self.reader.entities_by_type(kind)
            self.assertEqual(values, expected)
            values[0].clear()
            self.assertEqual(self.reader.entities_by_type(kind), expected)

    def test_cold_fields_keep_order_and_identity_after_an_earlier_mutable_read(self):
        state = self.reader._replay_state
        record = next(r for r in self.fixture.rows if r["entity_type"] == "MEMORY")
        exposed = state._entities[record["entity_id"]][1]
        self.assertTrue(self.reader.verify()[0])
        exposed.clear()
        rows = self.reader._ro_parsed_entities
        for first, repeated, original in zip(rows, rows, self.fixture.rows, strict=True):
            self.assertEqual(first[0], original["entity_id"])
            self.assertEqual(first[4].hex(), original["entity_digest"])
            self.assertEqual(first[5], repeated[5])
            self.assertEqual(db._copy_decoded_json(first[2]), json.loads(original["canonical_json"]))
