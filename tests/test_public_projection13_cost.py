"""Batch only complete, exactly matched snapshot objects, preserving row gates."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db, state, state_commitment as proof
import test_public_projection_cost as cost


class ProjectionScanTests(unittest.TestCase):
    def setUp(self):
        f = self.f = cost.ProjectionCostTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        db._proj_verified_cache.clear()
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))

    def reader(self, rows=None):
        rows = self.f.rows if rows is None else rows
        raw = "{" + ",".join(json.dumps(r["entity_id"]) + ':["ROOM",'
                             + r["canonical_json"] + ']' for r in rows) + "}"
        replay = state.CanonicalState()
        replay._entities = state._SnapshotEntities(raw, proof._index_rows(raw, None))
        reader = self.enterContext(closing(db.SQLiteProjection(self.f.root, read_only=True)))
        reader._replay_state = replay
        return reader

    def test_complete_verified_rows_share_one_decode_and_preserve_order(self):
        reader = self.reader()
        with patch.object(db.json, "loads", wraps=json.loads) as decode:
            reader.open()
            self.assertTrue(reader.verify(self.f.cp)[0])
        calls = [c.args[0] for c in decode.call_args_list]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(json.loads(calls[0])), len(self.f.rows))
        self.assertEqual(reader.entities(), self.f.rows)
        expected = [json.loads(row["canonical_json"]) for row in self.f.rows]
        reader.entities_by_type("ROOM")[0].clear()
        self.assertEqual(reader.entities_by_type("ROOM"), expected)
        self.assertEqual(reader.state_digest(), self.f.cp["state_digest"])

    def test_independently_malformed_rows_never_share_a_json_frame(self):
        # Concatenating these with a comma would create a legal JSON object.
        for row, raw in zip(self.f.rows, ('{"field":1', '"end":2}')):
            self.f.update("UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
                          raw, row["entity_id"])
        with self.assertRaises(db.ProjectionError):
            self.reader().open()
        self.assertEqual(db._proj_verified_cache, {})

    def test_batch_is_bounded_and_does_not_reorder_rows(self):
        reader = self.reader()
        source = [tuple(row.values()) for row in self.f.rows] * 100
        with patch.object(db.json, "loads", wraps=json.loads) as decode:
            batch = list(reader._snapshot_rows(source, {}))
        self.assertEqual([r[0] for r in batch], source)
        self.assertGreater(len(decode.call_args_list), 1)
        for call in decode.call_args_list:
            self.assertLessEqual(len(json.loads(call.args[0])), 128)

    def test_batch_depth_limit_falls_back_to_individual_decoding(self):
        reader = self.reader()
        loads = json.loads

        def limited(raw):
            if raw.startswith("["):
                raise RecursionError("extra list exceeds decoder depth")
            return loads(raw)

        with patch.object(db.json, "loads", limited):
            self.assertTrue(reader.verify(self.f.cp)[0])
        self.assertEqual(reader.entities(), self.f.rows)

    def test_internal_id_checked_even_for_exact_snapshot_match(self):
        rows = [dict(r) for r in self.f.rows]
        rows[0]["entity_id"], rows[1]["entity_id"] = rows[1]["entity_id"], rows[0]["entity_id"]
        for row in rows[:2]:
            self.f.update("UPDATE canonical_entities SET canonical_json=?,entity_digest=? WHERE entity_id=?",
                          row["canonical_json"], row["entity_digest"], row["entity_id"])
        ok, errors = self.reader(rows).verify()
        self.assertFalse(ok)
        self.assertTrue(any("entity_id" in e for e in errors))
        self.assertEqual(db._proj_verified_cache, {})

    def test_later_generation_must_check_sequence_and_digest_again(self):
        reader = self.reader()
        self.assertTrue(reader.verify(self.f.cp)[0])
        reader.close()
        self.f.update("UPDATE canonical_entities SET updated_sequence=?,entity_digest=? WHERE entity_id=?",
                      self.f.cp["last_event_sequence"] + 1, "f" * 64, self.f.rows[-1]["entity_id"])
        ok, errors = self.reader().verify(self.f.cp)
        self.assertFalse(ok)
        self.assertTrue(any("updated_sequence" in e for e in errors))
        self.assertTrue(any("entity_digest" in e for e in errors))
