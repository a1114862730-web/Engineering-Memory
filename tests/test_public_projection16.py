"""The cold projection scan can reuse snapshot proofs, never unverified SQLite columns."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
import test_public_fast_projection as fast


class ColdProjectionTests(unittest.TestCase):
    def setUp(self):
        case = fast.FastProjectionTests()
        self.addCleanup(case.doCleanups)
        self.reader, self.fixture = case.replay()
        self.enterContext(patch.object(db, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))
        self.row = next(r for r in self.fixture.rows if r["entity_type"] == "MEMORY")
        self.key = self.row["entity_id"]

    def update(self, sql, *values):
        with closing(sqlite3.connect(self.reader.db_path, isolation_level=None)) as connection:
            connection.execute(sql, values)

    def test_exact_rows_do_not_requery_their_own_derived_fields(self):
        with patch.object(db._DeferredEntity, "get", side_effect=AssertionError("redundant lookup")):
            self.assertTrue(self.reader.verify()[0])
        self.assertTrue(self.reader._ro_verified_entry)
        self.assertEqual(self.reader.entities(), self.fixture.rows)
        self.assertEqual(self.reader.get_entity(self.key), self.row)
        self.assertEqual(self.reader.entities_by_type("MEMORY"), [json.loads(self.row["canonical_json"])])

    def test_row_and_digest_require_same_exact_untouched_source(self):
        view = self.reader._replay_state._entities
        raw = self.row["canonical_json"]
        row = view.matching_row(self.key, "MEMORY", raw)
        self.assertIsNotNone(row)
        self.assertEqual(row.frame[-32:], view.matching_digest(self.key, "MEMORY", raw))
        self.assertEqual(row.frame[-32:].hex(), self.row["entity_digest"])
        for key, kind, text in ((self.key, "PROVENANCE", raw), ("other", "MEMORY", raw),
                                (self.key, "MEMORY", raw[:-1] + "!"),
                                (self.key, "MEMORY", raw.encode())):
            self.assertIsNone(view.matching_row(key, kind, text))
            self.assertIsNone(view.matching_digest(key, kind, text))
        view[self.key][1].clear()
        self.assertIsNone(view.matching_row(self.key, "MEMORY", raw))
        self.assertIsNone(view.matching_digest(self.key, "MEMORY", raw))

    def test_future_sequence_on_exact_row_rejected(self):
        self.update("UPDATE canonical_entities SET updated_sequence=999999 WHERE entity_id=?", self.key)
        ok, errors = self.reader.verify()
        self.assertFalse(ok)
        self.assertTrue(any("updated_sequence" in e for e in errors))
        self.assertIsNone(self.reader._ro_verified_entry)

    def test_matching_raw_with_wrong_digest_column_rejected(self):
        self.update("UPDATE canonical_entities SET entity_digest=? WHERE entity_id=?", "f"*64, self.key)
        ok, errors = self.reader.verify()
        self.assertFalse(ok)
        self.assertTrue(any("EMBEDDED_ENTITY_DIGEST_MISMATCH" in e for e in errors))
        self.assertIsNone(self.reader._ro_verified_entry)

    def test_duplicate_sql_identity_cannot_hide_in_the_index(self):
        self.update("ALTER TABLE canonical_entities RENAME TO original")
        self.update("CREATE TABLE canonical_entities AS SELECT * FROM original")
        self.update("INSERT INTO canonical_entities SELECT * FROM original WHERE entity_id=?", self.key)
        ok, errors = self.reader.verify()
        self.assertFalse(ok)
        self.assertTrue(any("duplicate entity_id" in e for e in errors))
        self.assertIsNone(self.reader._ro_verified_entry)

    def test_malformed_row_after_verified_records_blocks_open(self):
        self.update("UPDATE canonical_entities SET canonical_json='{' WHERE rowid="
                    "(SELECT max(rowid) FROM canonical_entities)")
        with self.assertRaises(db.ProjectionError):
            self.reader.open()
        self.assertIsNone(self.reader._ro_verified_entry)

    def test_reversed_sql_row_order_retains_ordered_identity_and_h4(self):
        self.update("ALTER TABLE canonical_entities RENAME TO original")
        self.update("CREATE TABLE canonical_entities AS SELECT * FROM original ORDER BY entity_id DESC")
        self.assertTrue(self.reader.verify()[0])
        self.assertEqual(self.reader.entities(), self.fixture.rows)
        self.assertEqual(self.reader.state_digest(), self.reader._replay_state.aggregate_digest())

    def test_visitors_receive_named_rows_and_detached_json(self):
        self.reader.open(_skip_ro_state_restore=True)
        ids = []

        def visit(row, entity, digest):
            ids.append(row["entity_id"])
            self.assertEqual(digest.hex(), row["entity_digest"])
            self.assertEqual(entity, json.loads(row["canonical_json"]))
            entity.clear()

        self.assertTrue(self.reader._verify_snapshot(None, sequential=True, visit_row=visit)[0])
        self.assertCountEqual(ids, [r["entity_id"] for r in self.fixture.rows])
        self.assertEqual(self.reader.entities(), self.fixture.rows)
