"""Synchronise discovery deltas without accepting a moving source."""
import unittest
from unittest.mock import patch

from runtime.fts5_discovery import (
    FtsSyncError, FTS_HEALTH_CURRENT_AT_PROJECTION, FTS_HEALTH_REBUILD_REQUIRED,
)


class SyncTests(unittest.TestCase):
    def setUp(self):
        from test_public_fts_cost import FtsVerificationTests
        self.f = FtsVerificationTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.idx = self.f.index
        self.conn = self.idx._conn

    def test_unavailable_projection_and_change_during_health_fail_closed(self):
        from runtime.fts5_discovery import FtsUnavailableError
        with patch.object(self.f.writer, "create", side_effect=OSError("offline")):
            with self.assertRaises(FtsUnavailableError):
                self.idx.sync()
        health = self.f.writer.health

        def move():
            status = health()
            self.f.writer._conn.execute(
                "UPDATE canonical_entities SET updated_sequence=updated_sequence+1"
                " WHERE entity_id=?", (self.f.second,))
            return status

        with patch.object(self.f.writer, "health", side_effect=move):
            with self.assertRaisesRegex(FtsSyncError, "projection changed"):
                self.idx.sync()

    def test_no_changes_do_not_copy_room_context(self):
        with patch.object(self.idx, "_room_context", side_effect=AssertionError("unused")):
            self.assertEqual(self.idx.sync(), {"synced": True, "documents_changed": 0})
        self.assertEqual(self.idx.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def test_digest_mismatch_repairs_just_that_document_and_purges_orphans(self):
        self.f.change_digest()
        matching = self.conn.execute(
            "SELECT rowid FROM search_documents WHERE entity_id=?", (self.f.first,)).fetchone()[0]
        self.conn.execute(
            "INSERT INTO search_documents SELECT NULL,'extra',entity_type,room_scope,"
            "room_status,lifecycle_status,searchable_text,source_entity_digest,updated_sequence"
            " FROM search_documents WHERE entity_id=?", (self.f.first,))
        self.conn.execute("INSERT INTO fts5_discovery(rowid,entity_id,body)"
                          " VALUES(last_insert_rowid(),'extra','extra')")
        self.conn.execute("INSERT INTO search_document_rooms VALUES ('extra','extra')")
        self.assertEqual(self.idx.sync()["documents_changed"], 1)
        self.assertEqual(self.conn.execute("SELECT rowid FROM search_documents WHERE entity_id=?",
                                           (self.f.first,)).fetchone()[0], matching)
        self.assertEqual(self.idx.verify(), (True, []))

    def test_change_to_projection_during_sync_rolls_back_the_delta(self):
        self.f.change_digest()
        before = self.idx.metadata()
        original = self.idx._document

        def change(row, rooms):
            self.f.writer._conn.execute(
                "UPDATE canonical_entities SET updated_sequence=updated_sequence+1"
                " WHERE entity_id=?", (self.f.second,))
            return original(row, rooms)

        with patch.object(self.idx, "_document", side_effect=change):
            with self.assertRaisesRegex(FtsSyncError, "projection changed"):
                self.idx.sync()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.idx.metadata(), before)
        self.assertEqual(self.conn.execute(
            "SELECT source_entity_digest FROM search_documents WHERE entity_id=?",
            (self.f.first,)).fetchone()[0], "a" * 64)

    def test_equal_digest_does_not_hide_changed_text_or_room_grants(self):
        for sql in ("UPDATE search_documents SET searchable_text='other' WHERE entity_id=?",
                    "UPDATE search_document_rooms SET room_id='other' WHERE entity_id=?"):
            with self.subTest(sql=sql):
                self.idx.rebuild()
                self.conn.execute(sql, (self.f.first,))
                self.assertEqual(self.idx.sync()["documents_changed"], 0)
                self.assertEqual(self.idx.health(), FTS_HEALTH_REBUILD_REQUIRED)
