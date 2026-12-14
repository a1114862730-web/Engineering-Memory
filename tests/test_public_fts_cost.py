"""Exercise FTS verification against real pinned projection and WAL snapshots."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import fts5_discovery
from runtime.engine import JournalEngine
from runtime.fts5_discovery import (
    Fts5DiscoveryIndex, FtsIndexNotReadyError, FTS_HEALTH_CURRENT_AT_PROJECTION,
    FTS_HEALTH_REBUILD_REQUIRED,
)
from runtime.sqlite_projection import SQLiteProjection
from test_public_storage import append_room


class FtsVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.writer = self.enterContext(closing(SQLiteProjection(self.root)))
        with closing(JournalEngine(self.root)) as engine:
            engine.open()
            for number in range(1, 52):
                append_room(engine, number)
            cp = engine.create_checkpoint()
            self.writer.rebuild(engine.journal.events, cp)
        self.index = self.enterContext(closing(Fts5DiscoveryIndex(self.root, self.writer)))
        self.index.rebuild()
        self.reader = self.enterContext(closing(SQLiteProjection(self.root, read_only=True)))
        self.assertTrue(self.reader.verify(cp)[0])
        self.first, self.second = (row["entity_id"] for row in self.reader.entities()[:2])
        self.witness = {}

    def read_index(self):
        index = self.enterContext(closing(Fts5DiscoveryIndex(
            self.root, self.reader, read_only=True, projection_pinned=True)))
        index._ro_witness_cache = self.witness
        return index

    def change_digest(self):
        cursor = self.index._conn.execute(
            "UPDATE search_documents SET source_entity_digest=? WHERE entity_id=?",
            ("a" * 64, self.first))
        self.assertEqual(cursor.rowcount, 1)

    def test_verify_streams_without_copying_or_reparsing_pinned_entities(self):
        index = self.read_index()
        with patch.object(self.reader, "entities", side_effect=AssertionError("full copy")), \
                patch("runtime.fts5_discovery.json.loads", side_effect=AssertionError("reparse")):
            self.assertEqual(index.verify(), (True, []))

    def test_exact_witness_can_be_reused_but_not_after_another_commit(self):
        self.assertEqual(self.read_index().health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        index = self.read_index()
        with patch.object(index, "verify", side_effect=AssertionError("double verification")):
            self.assertEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.change_digest()
        self.assertNotEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.assertEqual(self.read_index().health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_interleaved_commit_never_publishes_old_health_under_new_bytes(self):
        index = self.read_index()
        original = index.verify

        def verify_and_change():
            result = original()
            self.assertTrue(result[0])
            self.change_digest()
            return result

        with patch.object(index, "verify", verify_and_change):
            index.health()
        self.assertEqual(self.read_index().health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_wrong_single_room_rejects_discovery_even_when_membership_table_is_intact(self):
        self.index._conn.execute(
            "UPDATE search_documents SET room_scope=? WHERE entity_id=?",
            (self.second, self.first))
        with self.assertRaises(FtsIndexNotReadyError):
            self.read_index().search_many(["Storage"], allowed_room_scope=[self.second])

    def test_external_commit_while_opening_reader_does_not_borrow_old_proof(self):
        self.assertEqual(self.read_index().health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        index = self.read_index()
        original = fts5_discovery._open_read_only_snapshot

        def change_before_pin(*args, **kwargs):
            self.change_digest()
            return original(*args, **kwargs)

        with patch.object(fts5_discovery, "_open_read_only_snapshot", change_before_pin):
            self.assertNotEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.assertEqual(self.read_index().health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_single_search_rejects_commit_between_check_and_match(self):
        index = self.read_index()
        original = index._search_validated

        def change_before_match(*args, **kwargs):
            self.change_digest()
            return original(*args, **kwargs)

        with patch.object(index, "_search_validated", change_before_match):
            with self.assertRaises(FtsIndexNotReadyError):
                index.search("Storage")

    def test_quiet_reader_cannot_sign_same_stat_modified_bytes(self):
        doc = self.index.indexed_entities()[0]
        self.index.close()
        index = self.read_index()
        self.assertEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        db = Path(index.db_path)
        before = db.stat()
        digest = doc["source_entity_digest"].encode()
        offset = db.read_bytes().index(digest)
        with db.open("r+b") as stream:
            stream.seek(offset)
            stream.write(b"d" * len(digest))
        os.utime(db, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(before.st_size, db.stat().st_size)
        self.assertFalse(index.verify()[0])
        self.assertNotEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.assertEqual(self.read_index().health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_non_text_document_identity_is_rejected_without_a_comparison_error(self):
        self.index._conn.execute(
            "UPDATE search_documents SET entity_id=? WHERE entity_id=(SELECT MAX(entity_id) FROM search_documents)",
            (self.first.encode(),))
        index = self.read_index()
        self.assertFalse(index.verify()[0])
        self.assertEqual(index.health(), FTS_HEALTH_REBUILD_REQUIRED)

    def test_writable_connection_and_pinned_reader_preserve_room_isolation(self):
        for index in (self.index, self.read_index()):
            with self.subTest(read_only=index._read_only):
                result = index.search("Storage", allowed_room_scope=[self.second])
                self.assertEqual([row["entity_id"] for row in result["candidates"]], [self.second])
                self.assertFalse(index._conn.in_transaction)
        self.assertTrue(self.reader._conn.in_transaction)
        self.assertFalse(self.writer._conn.in_transaction)

    def test_stream_detects_orphans_missing_documents_and_extra_rooms(self):
        conn = self.index._conn
        conn.execute("DELETE FROM search_documents WHERE entity_id=?", (self.first,))
        conn.execute("INSERT INTO search_document_rooms VALUES (?,?)", (self.second, self.first))
        conn.execute("INSERT INTO search_document_rooms VALUES ('ZZZ',?)", (self.second,))
        conn.execute("UPDATE search_documents SET entity_id='AAA' WHERE entity_id="
                     "(SELECT MAX(entity_id) FROM search_documents)")
        ok, errors = self.read_index().verify()
        self.assertFalse(ok)
        for message in ("orphan room scope row: ZZZ", "orphan doc: AAA",
                        "missing doc: " + self.first, "stale room scope: " + self.second):
            self.assertIn(message, errors)


if __name__ == "__main__":
    unittest.main()
