"""An exit proof must cover all inputs and outlive no request."""
from contextlib import closing
from pathlib import Path
import os
import threading
import unittest
from unittest.mock import patch

from test_public_request_proof import api
from test_public_storage import append_room
from runtime import sqlite_projection as db
from runtime.fts5_discovery import Fts5DiscoveryIndex, FTS_HEALTH_CURRENT_AT_PROJECTION


class ClosingProofTests(unittest.TestCase):
    def setUp(self):
        from test_public_request_proof import RequestProofTests
        fixture = RequestProofTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root, self.parts = fixture.segmented()
        with closing(db.SQLiteProjection(self.root)) as proj, closing(
                Fts5DiscoveryIndex(self.root, proj)) as index:
            index.rebuild()

    def run_view(self):
        with api.bootstrap_read_scope(self.root, "subject", actor_id="A"):
            with api.CanonicalSession(self.root) as session:
                session.fts.open()

    def test_fts_edit_while_checking_projection_is_a_conflict(self):
        checked = threading.Event()
        sign = db._full_db_wal_signature
        path = self.root / api.DEFAULT_FTS_FILENAME

        def change_during_projection(name):
            if Path(name) == path:
                result = sign(name)
                checked.set()
                return result
            checked.wait(0.1)
            stat = path.stat()
            with path.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                byte = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([byte[0] ^ 1]))
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return sign(name)

        with patch.object(api, "_full_db_wal_signature", change_during_projection):
            with self.assertRaises(api.CanonicalReadConflict):
                self.run_view()

    def test_missing_database_witness_blocks_result_and_next_read_is_independent(self):
        for name in (api.DEFAULT_DB_FILENAME, api.DEFAULT_FTS_FILENAME):
            def check(path):
                return None if Path(path).name == name else db._full_db_wal_signature(path)
            with patch.object(api, "_full_db_wal_signature", check):
                with self.assertRaises(api.CanonicalReadConflict):
                    self.run_view()
            self.run_view()

    def test_journal_is_read_after_the_slowest_database_check(self):
        finished = threading.Event()
        sign = db._full_db_wal_signature
        read = api._file_sha256_or_none

        def check(path):
            if Path(path).name == api.DEFAULT_FTS_FILENAME:
                finished.wait(0.1)
                data = self.parts[0].read_bytes()
                self.parts[0].write_bytes(data[:-1] + b"!")
            return sign(path)

        def observe(path):
            value = read(path)
            if path == self.parts[0]:
                finished.set()
            return value

        with patch.object(api, "_full_db_wal_signature", check), \
                patch.object(api, "_file_sha256_or_none", observe):
            with self.assertRaises(api.CanonicalReadConflict):
                self.run_view()

    def test_exit_uses_both_full_database_checks(self):
        with patch.object(api, "_full_db_wal_signature",
                          wraps=db._full_db_wal_signature) as check:
            self.run_view()
            self.assertEqual(check.call_count, 2)


class CommittedIndexTests(unittest.TestCase):
    def setUp(self):
        from test_public_projection_cost import ProjectionCostTests
        f = self.f = ProjectionCostTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(db, "_PREVERIFY_MIN_BYTES", 1))
        self.writer = self.enterContext(closing(db.SQLiteProjection(f.root)))
        self.idx = self.enterContext(closing(Fts5DiscoveryIndex(f.root, self.writer)))
        self.idx.rebuild()
        self.writer.apply_event(append_room(f.engine, 4))
        self.cp = f.engine.create_checkpoint()
        self.writer.bind_checkpoint(self.cp)
        self.idx.sync()

    def publish(self):
        self.assertEqual(self.idx.health_after_sync(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.idx.close()
        self.writer.close()

    def read(self):
        reader = self.enterContext(closing(db.SQLiteProjection(self.f.root, read_only=True)))
        reader._replay_state = self.f.engine.state
        reader.open()
        self.assertTrue(reader.verify(self.cp)[0])
        return self.enterContext(closing(Fts5DiscoveryIndex(
            self.f.root, reader, read_only=True, projection_pinned=True)))

    def test_first_read_after_wal_checkpoint_can_reuse_full_index_verification(self):
        self.publish()
        index = self.read()
        with patch.object(index, "verify", side_effect=AssertionError("duplicate full scan")):
            self.assertEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
            self.assertTrue(index.search("Storage")["candidates"])

    def test_cached_quiet_search_brackets_one_live_transaction_with_two_reads(self):
        self.publish()
        index = self.read()
        reads = []
        original = db._db_fingerprint

        def track(stream, size):
            if Path(stream.name) == Path(index.db_path):
                reads.append(size)
            return original(stream, size)

        with patch.object(db, "_db_fingerprint", track):
            self.assertTrue(index.search("Storage")["candidates"])
        self.assertEqual(reads, [Path(index.db_path).stat().st_size] * 2)
        self.assertFalse(index._conn.in_transaction)
        with patch.object(index, "_same_fts_bytes", return_value=False):
            self.assertNotEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def test_same_stat_change_during_projection_health_rejects_first_search(self):
        from runtime.fts5_discovery import FtsIndexNotReadyError, FtsReadOnlyError
        self.publish()
        index = self.read()
        path = Path(index.db_path)
        original = index._projection.health

        def change():
            stamp = path.stat()
            with path.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                byte = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([byte[0] ^ 1]))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return original()

        with patch.object(index._projection, "health", side_effect=change):
            with self.assertRaises((FtsIndexNotReadyError, FtsReadOnlyError)):
                index.search("Storage")
        self.assertTrue(index._conn is None or not index._conn.in_transaction)

    def test_file_change_between_health_and_search_cannot_be_the_baseline(self):
        from runtime.fts5_discovery import FtsIndexNotReadyError
        self.publish()
        index = self.read()
        path = Path(index.db_path)
        original = index.health

        def change():
            result = original()
            self.assertEqual(result, FTS_HEALTH_CURRENT_AT_PROJECTION)
            stamp = path.stat()
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
            return result

        with patch.object(index, "health", side_effect=change):
            with self.assertRaises(FtsIndexNotReadyError):
                index.search("Storage")
        self.assertTrue(index._conn is None or not index._conn.in_transaction)

    def test_preexisting_external_transaction_is_not_released(self):
        from runtime.fts5_discovery import FtsIndexNotReadyError
        self.publish()
        index = self.read()
        index.open()
        index._conn.execute("BEGIN")
        with self.assertRaises(FtsIndexNotReadyError):
            index.search("Storage")
        self.assertTrue(index._conn.in_transaction)

    def test_same_length_edit_after_close_destroys_proof(self):
        self.publish()
        p = Path(self.idx.db_path)
        before = p.stat()
        offset = p.read_bytes().index(b"Storage test")
        with p.open("r+b") as stream:
            stream.seek(offset)
            stream.write(b"Changed test")
        os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertNotEqual(self.read().health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def test_changed_non_digest_column_never_inherits_index_proof(self):
        self.publish()
        self.f.update("UPDATE canonical_entities SET created_sequence=created_sequence+1 WHERE rowid=1")
        index = self.read()
        with patch.object(index, "verify", wraps=index.verify) as verify:
            self.assertEqual(index.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
            verify.assert_called_once()

    def test_corrupt_membership_at_write_never_seeds_a_good_result(self):
        self.idx._conn.execute("UPDATE search_document_rooms SET room_id='offline' WHERE rowid=1")
        self.assertNotEqual(self.idx.health_after_sync(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.idx.close()
        self.writer.close()
        self.assertNotEqual(self.read().health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
