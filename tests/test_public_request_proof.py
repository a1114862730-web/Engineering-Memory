"""Full volatile DB fingerprints and per-request journal change detection."""
from contextlib import closing
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime import sqlite_projection as db
from runtime.segments import create_layout
from runtime.engine import JournalEngine
from test_public_storage import append_room
if sys.flags.isolated:
    from console_runtime import canonical as api
else:
    with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "console"), *sys.path]):
        from console_runtime import canonical as api


class RequestProofTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_ordered_full_content_key_and_short_reads(self):
        width = 1 << 20
        data = b"a" * width + b"b" * width + b"c" * width * 14 + b"tail"
        path = self.root / "sample.sqlite3"
        path.write_bytes(data)
        expected = hashlib.sha256(b"EMH-DB-BLOCKS-v1\0" + len(data).to_bytes(8, "big"))
        for i in range(0, len(data), width):
            expected.update(hashlib.sha256(data[i:i + width]).digest())
        key = "blocks-v1:" + expected.hexdigest()
        self.assertEqual(db._file_generation(path)[2], key)
        self.assertEqual(db._full_db_wal_signature(str(path))[1], key)
        with self.assertRaises(OSError):
            db._db_fingerprint(io.BytesIO(data[:-1]), len(data))
        with self.assertRaises(OSError):
            db._db_fingerprint(io.BytesIO(data + b"!"), len(data))

    def test_blocks_with_timestamp_restored_and_wal(self):
        path = self.root / "sample.sqlite3"
        data = b"0" * (16 << 20) + b"1"
        path.write_bytes(data)
        old = path.stat()
        sig = db._full_db_wal_signature(str(path))
        for at in [0, (1 << 20) - 1, 1 << 20, 9 << 20, len(data) - 1]:
            with path.open("r+b") as f:
                f.seek(at)
                f.write(b"X")
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
            self.assertNotEqual(db._full_db_wal_signature(str(path))[1], sig[1])
            with path.open("r+b") as f:
                f.seek(at)
                f.write(data[at:at + 1])
        wal = Path(str(path) + "-wal")
        wal.write_bytes(b"frame")
        self.assertEqual(db._full_db_wal_signature(str(path))[1:3],
                         (sig[1], hashlib.sha256(b"frame").hexdigest()))
        wal.write_bytes(b"Frame")
        self.assertNotEqual(db._full_db_wal_signature(str(path))[2],
                            hashlib.sha256(b"frame").hexdigest())

    def test_worker_failure_cannot_publish_a_signature(self):
        path = self.root / "sample.sqlite3"
        path.write_bytes(b"0" * (16 << 20))
        with patch.object(db, "_block_sha256", side_effect=OSError("block failure")):
            self.assertIsNone(db._full_db_wal_signature(str(path)))
            with self.assertRaises(OSError):
                db._file_generation(path)

    def segmented(self):
        original = self.root / "raw"
        with closing(JournalEngine(original)) as engine:
            engine.open()
            for i in range(1, 24):
                append_room(engine, i)
            cp = engine.create_checkpoint()
            with closing(db.SQLiteProjection(original)) as writer:
                writer.rebuild(engine.journal.events, cp)
        source = original / "events.jsonl"
        archived = self.root / "input"
        source.rename(archived)
        create_layout(original, archived, 4096)
        return original, sorted(source.iterdir())

    def test_request_reuses_validated_segment_bytes_only_on_entry(self):
        root, parts = self.segmented()
        self.assertGreater(len(parts), 1)
        seen = []
        read = api._file_sha256_or_none
        def track(p):
            if p in parts:
                seen.append(p)
            return read(p)
        with patch.object(api, "_file_sha256_or_none", track):
            with api.bootstrap_read_scope(root, "one", actor_id="A"):
                with api.CanonicalSession(root) as first, api.CanonicalSession(root) as second:
                    self.assertIs(first._engine, second._engine)
                self.assertFalse(seen)
        self.assertCountEqual(parts, seen)

    def test_request_rejects_equal_length_external_segment_edits(self):
        root, parts = self.segmented()
        for part in (parts[0], parts[-1]):
            raw = part.read_bytes()
            old = part.stat()
            with self.assertRaises(api.CanonicalReadConflict):
                with api.bootstrap_read_scope(root, "one", actor_id="A"):
                    with api.CanonicalSession(root):
                        part.write_bytes(raw[:-1] + b"!")
                        os.utime(part, ns=(old.st_atime_ns, old.st_mtime_ns))
            part.write_bytes(raw)

    def test_layout_changed_at_open_never_lends_the_view(self):
        root, parts = self.segmented()
        read = api._file_sha256_or_none

        def changed(path):
            if path.name == "journal-layout.json":
                return b"x" * 32
            return read(path)

        with api.bootstrap_read_scope(root, "one", actor_id="A") as view:
            with patch.object(api, "_file_sha256_or_none", changed):
                with self.assertRaises(api.CanonicalReadConflict):
                    with api.CanonicalSession(root):
                        self.fail("mismatched layout reached borrower")
            self.assertIsNone(view.session)
            self.assertIsNone(view.generation)
            with api.CanonicalSession(root) as reader:
                self.assertEqual(reader._engine.journal._segments.files, parts)

    def test_nested_actor_uses_separate_generation(self):
        root, _ = self.segmented()
        with api.bootstrap_read_scope(root, "one", actor_id="A"):
            with api.CanonicalSession(root) as outer:
                with api.bootstrap_read_scope(root, "one", actor_id="B"):
                    with api.CanonicalSession(root) as inner:
                        self.assertIsNot(inner._projection._conn, outer._projection._conn)
                        self.assertIsNot(inner._engine, outer._engine)
                with api.CanonicalSession(root) as again:
                    self.assertIs(again._engine, outer._engine)

    def changed_database(self, use_index):
        root, _ = self.segmented()
        if use_index:
            with closing(db.SQLiteProjection(root)) as writer, closing(
                    api.Fts5DiscoveryIndex(root, writer)) as index:
                index.rebuild()
        with self.assertRaises(api.CanonicalReadConflict):
            with api.bootstrap_read_scope(root, "one", actor_id="A"):
                with api.CanonicalSession(root) as reader:
                    target = reader.fts if use_index else reader.projection
                    target.open()
                    path = Path(target.db_path)
                    before = db._full_db_wal_signature(str(path))
                stamp = path.stat()
                with path.open("r+b") as stream:
                    stream.seek(-1, os.SEEK_END)
                    byte = stream.read(1)
                    stream.seek(-1, os.SEEK_END)
                    stream.write(bytes((byte[0] ^ 1,)))
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                after = db._full_db_wal_signature(str(path))
                self.assertNotEqual(before[1], after[1])

    def test_projection_same_size_edit_at_exit_is_a_conflict(self):
        self.changed_database(False)

    def test_index_same_size_edit_at_exit_is_a_conflict(self):
        self.changed_database(True)

    def test_unavailable_exit_witness_never_borrows_previous_success(self):
        root, _ = self.segmented()
        with self.assertRaises(api.CanonicalReadConflict):
            with api.bootstrap_read_scope(root, "one", actor_id="A") as view:
                with api.CanonicalSession(root) as reader:
                    self.assertIsNotNone(reader.projection._ro_pin_signature)
                with patch.object(api, "_full_db_wal_signature", return_value=None):
                    view.check_current()

    def test_committed_wal_change_during_request_is_rejected(self):
        root, _ = self.segmented()
        with closing(db.SQLiteProjection(root)) as writer:
            writer.open()
            writer._conn.execute("CREATE TABLE witness_test (x INTEGER)")
            with self.assertRaises(api.CanonicalReadConflict):
                with api.bootstrap_read_scope(root, "one", actor_id="A"):
                    with api.CanonicalSession(root) as reader:
                        self.assertIsNotNone(reader.projection._ro_pin_signature[2])
                    writer._conn.execute("INSERT INTO witness_test VALUES (1)")
                    writer._conn.commit()

    def test_single_file_still_hashes_at_entry_and_exit(self):
        with closing(JournalEngine(self.root)) as engine:
            engine.open()
            append_room(engine, 1)
            cp = engine.create_checkpoint()
            with closing(db.SQLiteProjection(self.root)) as writer:
                writer.rebuild(engine.journal.events, cp)
        with patch.object(api, "_file_sha256_or_none", wraps=api._file_sha256_or_none) as reads:
            with api.bootstrap_read_scope(self.root, "one", actor_id="A"):
                with api.CanonicalSession(self.root):
                    pass
        self.assertGreaterEqual(sum(c.args[0].name == "events.jsonl" for c in reads.call_args_list), 2)
