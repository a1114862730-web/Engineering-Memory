"""Verify cold/warm journal equivalence with concurrent sealed reads."""
import os
import threading
from unittest.mock import patch
import unittest

from runtime import journal, segments
from runtime.jcs import jcs_sha256_hex
import test_public_resident_journal as fixtures


class OrderedSegmentTests(unittest.TestCase):
    def setUp(self):
        # Use the same canonical history as the cold/warm equivalence suite.
        self.fixture = fixtures.ResidentJournalTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.main
        self.paths = segments.journal_files(self.root)
        self.assertGreater(len(self.paths), 3)
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1, create=True))

    def test_parallel_hashing_keeps_exact_order_and_active_writer_witness(self):
        read = segments._HashedReader.read
        barrier = threading.Barrier(2, timeout=2)
        owner = threading.get_ident()
        workers = set()
        calls = []
        lock = threading.Lock()

        def observed(stream, size):
            path = stream.stream.name
            data = read(stream, size)
            with lock:
                calls.append((path, len(data)))
                if threading.get_ident() != owner:
                    workers.add(threading.get_ident())
            if path in [str(p) for p in self.paths[:2]] and threading.get_ident() != owner:
                barrier.wait()
            return data

        with patch.object(segments._HashedReader, "read", observed):
            loaded = self.fixture.load(self.root)
        self.assertIn(len(workers), (2, 3))
        self.assertCountEqual(calls, [(str(p), p.stat().st_size) for p in self.paths])
        self.assertEqual(loaded.events, self.fixture.events)
        layout = loaded._segments
        self.assertEqual(layout._marker(), (self.root / "journal-layout.json").read_bytes())
        self.assertEqual(len(layout.scanned_sealed), len(self.paths) - 1)

    def test_worker_error_cannot_publish_an_incomplete_prefix(self):
        read = segments._HashedReader.read
        saved = journal._segment_index
        owner = threading.get_ident()

        def unreadable(stream, size):
            if threading.get_ident() != owner:
                raise OSError("cannot read sealed file")
            return read(stream, size)

        with patch.object(segments._HashedReader, "read", unreadable):
            with self.assertRaises(journal.CorruptionError):
                self.fixture.load(self.root)
        self.assertIs(saved, journal._segment_index)
        self.assertEqual(self.fixture.load(self.root).events, self.fixture.events)

    def test_middle_edit_with_restored_stamp_never_reuses_unchanged_tail(self):
        path = self.paths[1]
        st = path.stat()
        data = path.read_bytes()
        changed = data.replace(b"xxx", b"xyz", 1)
        self.assertNotEqual(data, changed)
        path.write_bytes(changed)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaises(journal.CorruptionError):
            self.fixture.load(self.root)

    def test_shorter_generation_and_smaller_read_cap(self):
        old = self.fixture.load(self.root)
        other = self.fixture.layout("shorter", self.fixture.events[:-5])
        with patch.object(journal, "_INDEX_MAX_BATCH", 1):
            loaded = self.fixture.load(other)
        self.assertEqual(loaded.events, self.fixture.events[:-5])
        self.assertEqual(old.events, self.fixture.events)

    def test_resigned_segment_cannot_borrow_an_unchanged_successor(self):
        first_end = len(journal._segment_index[0].ids)
        rows = self.fixture.events.copy()
        row = rows[first_end - 1].copy()
        row["actor"] = "x" * len(row["actor"])
        del row["event_digest"]
        row["event_digest"] = jcs_sha256_hex(row)
        rows[first_end - 1] = row
        target = self.fixture.layout("resigned", rows)
        self.assertEqual(self.paths[1].read_bytes(),
                         segments.journal_files(target)[1].read_bytes())
        with self.assertRaisesRegex(journal.CorruptionError, "previous_event_digest"):
            self.fixture.load(target)

    def test_short_worker_read_is_never_decoded(self):
        read = segments._HashedReader.read
        owner = threading.get_ident()

        def short(stream, size):
            buf = read(stream, size)
            return buf[:-1] if threading.get_ident() != owner else buf

        with patch.object(segments._HashedReader, "read", short):
            with self.assertRaisesRegex(journal.CorruptionError, "Short sealed"):
                self.fixture.load(self.root)


if __name__ == "__main__":
    unittest.main()
