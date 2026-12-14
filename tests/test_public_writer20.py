"""Verified writer state uses private immutable frames until mutable access."""
from contextlib import closing
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db, state
import test_public_fast_projection as fast


class WriterFrameTests(unittest.TestCase):
    def setUp(self):
        fixture = fast.FastProjectionTests()
        self.addCleanup(fixture.doCleanups)
        self.reader, self.data = fixture.replay()
        self.enterContext(patch.object(db, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))
        self.assertTrue(self.reader.verify()[0])
        self.entry = self.reader._ro_verified_entry
        self.assertIsInstance(self.entry["parsed_entities"], db._VerifiedRows)
        self.writer = self.enterContext(closing(db.SQLiteProjection(self.data.root)))
        self.writer.open()

    def test_verified_frames_need_no_reconstruction_until_exposed(self):
        view = self.writer._state._entities
        expected = self.reader.state_digest()
        with patch.object(state, "entity_digest_frame", wraps=state.entity_digest_frame) as build:
            self.assertEqual(self.writer._state.aggregate_digest(), expected)
            self.assertEqual(build.call_count, 0)
            key = next(key for key, row in self.entry["rows_by_id"].items()
                       if row["entity_type"] == "MEMORY")
            entity = view[key][1]
            self.assertEqual(self.writer._state.aggregate_digest(), expected)
            self.assertEqual(build.call_count, 1)
            entity["extra"] = ["changed"]
            self.assertNotEqual(self.writer._state.aggregate_digest(), expected)
            self.assertEqual(build.call_count, 2)
        self.assertEqual(self.reader.entities(), self.data.rows)
        self.assertEqual(self.writer._state.aggregate_digest(), state.aggregate_digest_of(dict(view)))

    def test_private_columns_ignore_insertion_order_of_source_mapping(self):
        # The cache scans SQL in physical order. Its H4 order is independent.
        self.writer.close()
        parsed = self.entry["parsed_entities"]
        keys = [row["entity_id"] for row in parsed.rows]
        with patch.object(parsed, "values", {key: parsed.values[key] for key in reversed(keys)}):
            self.writer.open()
            snap = self.writer._rw_cached_snap
            self.assertEqual(list(snap["parsed_by_id"]), keys)
            self.assertEqual(snap["ordered_ids"], keys)
            self.assertEqual(snap["ordered_frames"], [self.entry["frames"][k] for k in keys])
            view = self.writer._state._entities
            del view[keys[0]]
            view[keys[1]] = ("MEMORY", {"nested": [1]})
            self.assertEqual(self.writer._state.aggregate_digest(), state.aggregate_digest_of(dict(view)))
            self.assertEqual(self.reader.entities(), self.data.rows)
            self.assertEqual(len(self.entry["frames"]), len(keys))

    def test_rebinding_requires_both_framing_and_hash_even_when_columns_match(self):
        parsed = self.entry["parsed_entities"]
        key = next(k for k, v in parsed.values.items() if type(v) is state._SnapshotRow)
        row = parsed.values[key]

        def matches():
            rows = self.reader._conn.execute(
                "SELECT entity_id,entity_type,schema_version,canonical_json,entity_digest,"
                " created_sequence,updated_sequence FROM canonical_entities NOT INDEXED")
            return db.SQLiteProjection._same_live_table(rows, self.entry, 1000)

        self.assertTrue(matches())
        for position in (0, -33, -1):
            frame = bytearray(row.frame)
            frame[position] ^= 1
            with patch.dict(parsed.values, {key: row._replace(frame=bytes(frame))}):
                self.assertFalse(matches())
        self.assertTrue(matches())
