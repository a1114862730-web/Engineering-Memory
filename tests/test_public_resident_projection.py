"""Proof reuse must stay within a verified file generation, never a clock window."""
from contextlib import closing
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
from runtime import fts5_discovery as fts
import test_public_projection_cost as pc
import test_public_fts_cost as fc


class ResidentProjectionTests(unittest.TestCase):
    def fixture(self, cls):
        f = cls()
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def test_quiet_pin_already_attested_every_byte(self):
        f = self.fixture(pc.ProjectionCostTests)
        with closing(db.SQLiteProjection(f.root, read_only=True)) as reader, \
                patch.object(db, "_file_generation", wraps=db._file_generation) as hashed, \
                patch.object(db, "_full_db_wal_signature", wraps=db._full_db_wal_signature) as extra:
            reader.open()
            self.assertIsNotNone(reader._ro_verified_entry)
            self.assertEqual(hashed.call_count, 2)
            self.assertEqual(extra.call_count, 0)
            self.assertTrue(reader.verify(f.cp)[0])

    def test_bound_reader_verifies_cold_rows_in_one_sequential_pass(self):
        f = self.fixture(pc.ProjectionCostTests)
        db._proj_verified_cache.clear()
        seen = []
        original = db._open_read_only_snapshot

        def trace(*args, **kwargs):
            conn = original(*args, **kwargs)
            conn.set_trace_callback(seen.append)
            return conn

        with patch.object(db, "_PREVERIFY_MIN_BYTES", 1, create=True), \
                patch.object(db, "_open_read_only_snapshot", trace), \
                closing(db.SQLiteProjection(f.root, read_only=True)) as reader:
            reader._replay_state = f.engine.state
            reader.open()
            self.assertTrue(reader.verify(f.cp)[0])
            self.assertEqual(reader.entities(), f.rows)
            self.assertEqual(reader.entities_by_type("ROOM"),
                             [db.json.loads(r["canonical_json"]) for r in f.rows])
            wrong = dict(f.cp, state_digest="0" * 64)
            self.assertFalse(reader.verify(wrong)[0])
        scans = [s for s in seen if "FROM canonical_entities" in s]
        self.assertEqual(len(scans), 1)
        self.assertNotIn("ORDER BY", scans[0])

    def test_bound_reader_still_refuses_bad_json_at_open(self):
        f = self.fixture(pc.ProjectionCostTests)
        f.update("UPDATE canonical_entities SET canonical_json = '!' WHERE entity_id=?",
                 f.rows[-1]["entity_id"])
        with patch.object(db, "_PREVERIFY_MIN_BYTES", 1, create=True), \
                closing(db.SQLiteProjection(f.root, read_only=True)) as reader:
            reader._replay_state = f.engine.state
            with self.assertRaises(db.ProjectionError):
                reader.open()

    def test_equal_size_edit_between_pin_and_publish_never_certified(self):
        f = self.fixture(pc.ProjectionCostTests)
        path = Path(f.path)
        # Force a fresh verification. The reader may already have old pages.
        db._proj_verified_cache.clear()
        with closing(db.SQLiteProjection(f.root, read_only=True)) as reader:
            reader.open()
            stat = path.stat()
            position = path.read_bytes().index(b"Storage test")
            with path.open("r+b") as stream:
                stream.seek(position)
                stream.write(b"Changed test")
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            reader.verify(f.cp)
            self.assertIsNone(reader._ro_verified_entry)
        with closing(db.SQLiteProjection(f.root, read_only=True)) as fresh:
            self.assertFalse(fresh.verify(f.cp)[0])

    def test_quiet_fts_uses_initial_fingerprint_then_rechecks_after_pin(self):
        f = self.fixture(fc.FtsVerificationTests)
        f.index.close()
        reader = f.read_index()
        with patch.object(db, "_file_generation", wraps=db._file_generation) as generation, \
                patch.object(fts, "_full_db_wal_signature", wraps=fts._full_db_wal_signature) as full:
            self.assertEqual(reader.health(), fts.FTS_HEALTH_CURRENT_AT_PROJECTION)
            self.assertEqual(generation.call_count, 1)
            self.assertGreaterEqual(full.call_count, 2)

    def test_request_filters_do_not_pollute_generation_index(self):
        from test_public_typed_reads import PublicTypedReads
        with patch.object(db, "_proj_cache_min_entities", 1):
            f = self.fixture(PublicTypedReads)
            with closing(db.SQLiteProjection(f.root, read_only=True)) as reader:
                self.assertTrue(reader.verify()[0])
                fact = reader.entities_by_type("MEMORY")[0]
                mid = fact["memory_id"]
                statuses = ("SUPERSEDED", "ARCHIVED")
                self.assertEqual(reader.memory_candidates(statuses=statuses), [])
                self.assertEqual(reader.memory_candidates(policy=True), [])
                found = reader.memory_candidates(statuses=statuses, superseded_ids={mid})
                self.assertEqual(found, [fact])
                found[0].clear()
            with closing(db.SQLiteProjection(f.root, read_only=True)) as second:
                self.assertEqual(second.memory_candidates(statuses=statuses), [])
                self.assertEqual(second.memory_candidates(statuses=(fact["status"],)), [fact])
                self.assertEqual(second.memory_candidates(superseded_ids={mid}), [fact])
                self.assertEqual(second.memory_candidates(policy=True), [])

    def test_two_readers_share_only_private_index(self):
        f = self.fixture(pc.ProjectionCostTests)
        with closing(db.SQLiteProjection(f.root, read_only=True)) as a, \
                closing(db.SQLiteProjection(f.root, read_only=True)) as b:
            first = a.entities_by_type("ROOM")
            first[0].clear()
            second = b.entities_by_type("ROOM")
            self.assertTrue(second[0])
            self.assertIsNotNone(a._ro_by_type)
            self.assertIs(a._ro_by_type, b._ro_by_type)
            self.assertIsNot(a._conn, b._conn)
            self.assertTrue(a._conn.in_transaction and b._conn.in_transaction)
