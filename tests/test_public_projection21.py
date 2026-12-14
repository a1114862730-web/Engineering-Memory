"""Cold projection scalar reuse must preserve the actual SQL columns."""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
import test_public_fast_projection as fast


class CompactScalarTests(unittest.TestCase):
    def setUp(self):
        fixture = fast.FastProjectionTests()
        self.addCleanup(fixture.doCleanups)
        self.reader, self.data = fixture.replay()
        self.enterContext(patch.object(db, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))

    def test_verified_rows_share_only_identical_scalars(self):
        self.assertTrue(self.reader.verify()[0])
        self.assertEqual(self.reader.entities(), self.data.rows)
        values = self.reader._ro_parsed_entities.values
        matched = []
        for row in self.reader._ro_entities_rows:
            source = values[row["entity_id"]]
            if type(source) is db._SnapshotRow:
                self.assertIs(row["entity_type"], source.kind)
                self.assertIs(row["schema_version"], db.CANONICAL_SCHEMA_VERSION)
                matched.append(row["entity_type"])
        self.assertCountEqual(matched, ["MEMORY", "PROVENANCE"])

    def test_uncommon_columns_survive_verification_and_writer_attach(self):
        with closing(sqlite3.connect(self.reader.db_path, isolation_level=None)) as conn:
            conn.execute("UPDATE canonical_entities SET schema_version=?, created_sequence=0"
                         " WHERE entity_type='MEMORY'", ("0.1 " + "版" * 100,))
            conn.execute("UPDATE canonical_entities SET schema_version=X'302E31'"
                         " WHERE entity_type='PROVENANCE'")
            conn.row_factory = sqlite3.Row
            expected = [dict(r) for r in conn.execute(
                "SELECT * FROM canonical_entities ORDER BY entity_id")]
        self.assertTrue(self.reader.verify()[0])
        self.assertEqual(self.reader.entities(), expected)
        with closing(db.SQLiteProjection(self.data.root)) as writer:
            writer.open()
            self.assertIsNotNone(writer._rw_cached_snap)
            self.assertEqual(writer.entities(), expected)
        self.assertEqual(self.reader.entities(), expected)

    def test_equal_sequences_outside_small_integer_cache_keep_sql_type(self):
        with closing(sqlite3.connect(self.reader.db_path)) as conn:
            rows = conn.execute(
                "SELECT entity_id, entity_type, schema_version, canonical_json, entity_digest,"
                " CASE WHEN entity_type='MEMORY' THEN 50000 ELSE 50000.0 END, 50000"
                " FROM canonical_entities WHERE entity_type IN ('MEMORY','PROVENANCE')")
            collected = {}
            self.assertEqual(list(self.reader._snapshot_rows(
                rows, {}, collect=(collected, {}, {}, 50000))), [])
        self.assertEqual(len(collected), 2)
        for row in collected.values():
            if row["entity_type"] == "MEMORY":
                self.assertIs(row["created_sequence"], row["updated_sequence"])
            else:
                self.assertIs(type(row["created_sequence"]), float)
                self.assertIs(type(row["updated_sequence"]), int)
