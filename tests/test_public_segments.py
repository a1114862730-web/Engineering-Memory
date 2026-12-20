"""Isolated journal layout, replay and publication failure checks."""
import os
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runtime import replay_snapshot, segments
from runtime.engine import EngineError, JournalEngine
from runtime.journal import CorruptionError, JournalStore
from runtime.segments import SegmentError, create_layout, journal_files
from test_public_storage import append_room


class PublicSegmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "legacy"
        self.target = self.root / "target"
        self.original = self.source / "events.jsonl"
        self.marker = self.target / "journal-layout.json"

    def convert(self, count=13):
        with closing(JournalEngine(self.source)) as writer:
            writer.open()
            self.events = [append_room(writer, n) for n in range(1, count + 1)]
            self.checkpoint = writer.create_checkpoint()
        shutil.copytree(self.source, self.target, ignore=shutil.ignore_patterns("events.jsonl"))
        return create_layout(self.target, self.original, 4096)

    def test_rewritten_files_keep_a_consistent_identity_across_apis(self):
        paths = self.convert()
        snapshot = self.root / "replay-snapshot.json"
        snapshot.write_bytes(b"first")
        snapshot.write_bytes(b"again")
        for path in paths:
            path.write_bytes(path.read_bytes())
        # On Windows a path query can still report creation time as ctime
        # after a write, while a handle reports the metadata change time.
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            append_room(writer, 14)
        self.assertEqual(len(JournalStore(self.target).load(read_only=True)[0]), 14)
        with snapshot.open("rb") as stream:
            baseline = replay_snapshot._ordinary_file(snapshot), os.fstat(stream.fileno())
            replay_snapshot._same_file(snapshot, stream, baseline)
        good = self.original.read_bytes()
        self.original.write_bytes(good + b'{"unfinished":')
        JournalStore(self.source).load()
        self.assertEqual(self.original.read_bytes(), good)

    def test_path_and_handle_clocks_are_checked_independently(self):
        path = self.root / "sample"
        path.write_bytes(b"sample")

        def metadata(**changes):
            fields = dict(st_mode=path.stat().st_mode, st_nlink=1, st_dev=1, st_ino=2,
                          st_size=6, st_mtime_ns=30, st_ctime_ns=10, st_birthtime_ns=10)
            return SimpleNamespace(**{**fields, **changes})

        first = metadata()
        handle = metadata(st_ctime_ns=40)
        with patch.object(segments, "_WINDOWS_FILE_TIMES", True), \
                patch.object(Path, "lstat", return_value=first), \
                patch.object(os, "fstat", return_value=handle):
            self.assertEqual(segments._file_identity(path).st_ctime_ns, 40)
        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_birthtime_ns",
                      "st_nlink", "st_ctime_ns", "st_file_attributes"):
            other = metadata(**{field: segments.stat.FILE_ATTRIBUTE_REPARSE_POINT
                                if field == "st_file_attributes" else 99})
            with self.subTest(changed=field), patch.object(segments, "_WINDOWS_FILE_TIMES", True), \
                    patch.object(Path, "lstat", side_effect=[first, other]), \
                    patch.object(os, "fstat", return_value=handle), self.assertRaises(SegmentError):
                segments._file_identity(path)
            if field != "st_ctime_ns":
                with self.subTest(handle=field), patch.object(segments, "_WINDOWS_FILE_TIMES", True), \
                        patch.object(Path, "lstat", return_value=first), \
                        patch.object(os, "fstat", return_value=other), self.assertRaises(SegmentError):
                    segments._file_identity(path)

    def test_same_size_and_mtime_cannot_hide_a_changed_handle_stamp(self):
        path = self.root / "sample"
        path.write_bytes(b"sample")
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            shifted = SimpleNamespace(**{k: getattr(before, k) for k in dir(before) if k.startswith("st_")})
            shifted.st_ctime_ns += 1
            with patch.object(os, "fstat", return_value=shifted), self.assertRaises(
                    replay_snapshot.SnapshotRejected):
                replay_snapshot._same_file(path, stream, (path.lstat(), before))

    def test_reopen_append_and_checkpoints_preserve_logical_offsets(self):
        paths = self.convert()
        self.assertGreaterEqual(len(paths), 3)
        self.assertEqual(journal_files(self.source), [self.original])
        self.assertEqual(journal_files(self.target), paths)
        # A legacy opener must not see an empty stream it could overwrite.
        for mode in ("rb", "a+b"):
            with self.subTest(mode=mode), self.assertRaises(OSError):
                with (self.target / "events.jsonl").open(mode):
                    pass
        raw = self.original.read_bytes()
        self.assertEqual(b"".join(p.read_bytes() for p in paths), raw)
        sealed = {p: p.read_bytes() for p in paths[:-1]}
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            self.assertEqual(writer.state.aggregate_digest(), self.checkpoint["state_digest"])
            self.assertEqual(writer.journal.events, self.events)
            for name in ("journal_head.json", "checkpoint_head.json"):
                self.assertEqual((self.target / name).read_bytes(), (self.source / name).read_bytes())
            self.events.extend(append_room(writer, n) for n in range(14, 31))
            checkpoint = writer.create_checkpoint()
        after = journal_files(self.target)
        self.assertGreater(len(after), len(paths))
        self.assertEqual(after[:len(paths)], paths)
        self.assertTrue(all(0 < p.stat().st_size <= 4096 for p in after))
        self.assertEqual(sealed, {p: p.read_bytes() for p in sealed})
        self.assertEqual(self.original.read_bytes(), raw)
        with closing(JournalEngine(self.target)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.journal.events, self.events)
            self.assertEqual(reader.state.aggregate_digest(), checkpoint["state_digest"])
            self.assertEqual(reader.journal.head["active_segment"], "events.jsonl")
            self.assertEqual(reader.journal.head["byte_offset"], sum(p.stat().st_size for p in after))

    def test_empty_layout_and_thresholds_are_explicit(self):
        self.source.mkdir()
        self.original.touch()
        self.target.mkdir()
        for value in (4095, 1 << 31, (1 << 30) + 1, 4096.0, True, None, "4096"):
            with self.subTest(value=value), self.assertRaises(SegmentError):
                create_layout(self.target, self.original, value)
            self.assertEqual(list(self.target.iterdir()), [])
        paths = create_layout(self.target, self.original, 1 << 30)
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0].read_bytes(), b"")
        with self.assertRaises(SegmentError):
            create_layout(self.target, self.original, 4096)
        with self.assertRaises(SegmentError):
            create_layout(self.source, self.original, 4096)
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            event = append_room(writer)
        self.assertEqual(JournalStore(self.target).load(read_only=True)[0], [event])
        self.assertEqual(self.original.read_bytes(), b"")

    def test_oversized_and_unterminated_lines_keep_exact_bytes(self):
        with closing(JournalEngine(self.source)) as writer:
            writer.open()
            events = [append_room(writer, i) for i in range(1, 4)]
        one, two, three = self.original.read_bytes().splitlines()
        lines = [one + b"\r\n", b" " * 4200 + two + b"\n", b"\t" * 4300 + three]
        self.original.write_bytes(b"".join(lines))
        self.target.mkdir()
        paths = create_layout(self.target, self.original, 4096)
        self.assertEqual([p.read_bytes() for p in paths], lines)
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            self.assertEqual(writer.journal.events, events)
            # Appending need not load or hash all sealed segments a second time.
            with patch("runtime.segments._inspect", side_effect=AssertionError("unnecessary history scan")):
                events.append(append_room(writer, 4))
        self.assertEqual(len(journal_files(self.target)), 4)
        self.assertEqual([p.read_bytes() for p in paths], lines[:2] + [lines[-1] + b"\n"])
        self.assertEqual(JournalStore(self.target).load(read_only=True)[0], events)
        self.assertEqual(self.original.read_bytes(), b"".join(lines))

    def assert_refused(self):
        for read_only in (True, False):
            with self.subTest(read_only=read_only), self.assertRaises(CorruptionError):
                JournalStore(self.target).load(read_only=read_only)

    def test_missing_unexpected_and_reordered_segments_fail_closed(self):
        paths = self.convert()
        for path in (paths[0], paths[1], paths[-1], self.marker, self.target / "events.jsonl"):
            with self.subTest(missing=path.name):
                moved = path.rename(self.root / "moved")
                self.assert_refused()
                moved.rename(path)
        unexpected = paths[-1].parent / "old.tmp"
        unexpected.write_bytes(b"do not replace")
        self.assert_refused()
        self.assertEqual(unexpected.read_bytes(), b"do not replace")
        unexpected.unlink()
        a, b = (p.read_bytes() for p in paths[:2])
        paths[0].write_bytes(b)
        paths[1].write_bytes(a)
        self.assert_refused()
        paths[0].write_bytes(a.replace(b"Storage", b"storage", 1))
        paths[1].write_bytes(b)
        self.assert_refused()

    def test_hard_links_and_tampered_marker_fail_closed(self):
        paths = self.convert()
        for path in (self.marker, paths[0], paths[-1]):
            with self.subTest(link=path.name):
                alias = self.root / "alias"
                os.link(path, alias)
                self.assert_refused()
                alias.unlink()
        raw = self.marker.read_bytes()
        self.assertIn(b"4096", raw)
        self.marker.write_bytes(raw.replace(b"4096", b"8192"))
        self.assert_refused()

    def test_accurate_segment_digests_do_not_replace_chain_verification(self):
        self.convert()
        self.target = self.root / "reordered"
        self.target.mkdir()
        reordered = self.root / "reordered.jsonl"
        lines = self.original.read_bytes().splitlines(keepends=True)
        reordered.write_bytes(b"".join(lines[1:] + lines[:1]))
        create_layout(self.target, reordered, 4096)
        self.assert_refused()

    def test_open_writer_refuses_same_length_change_to_sealed_history(self):
        paths = self.convert()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            self.assert_segment_change_rejected(writer, paths[0], 14)

    def test_open_writer_refuses_same_length_change_to_active_segment(self):
        paths = self.convert()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            self.assert_segment_change_rejected(writer, paths[-1], 14)

    def test_checkpoint_checks_sealed_file_identity_even_with_matching_timestamp(self):
        paths = self.convert()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            old = paths[0]
            previous = old.stat()
            replacement = self.root / "replacement"
            replacement.write_bytes(old.read_bytes())
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            os.replace(replacement, old)
            self.assertFalse(os.path.samestat(previous, old.stat()))
            with self.assertRaises(OSError):
                writer.create_checkpoint()

    def test_writer_tracks_segments_sealed_after_open(self):
        paths = self.convert()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            for n in range(14, 25):
                append_room(writer, n)
            self.assertGreater(len(journal_files(self.target)), len(paths))
            self.assert_segment_change_rejected(writer, paths[-1], 25)

    def assert_segment_change_rejected(self, writer, segment, number):
        raw = segment.read_bytes()
        changed = raw.replace(b"Storage test", b"Changed test", 1)
        self.assertEqual(len(changed), len(raw))
        self.assertNotEqual(changed, raw)
        before = segment.stat()
        segment.write_bytes(changed)
        if segment.stat().st_mtime_ns == before.st_mtime_ns:
            # Allow for coarse timestamp resolution on the test volume.
            os.utime(segment, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        tracked = [self.marker, self.target / "checkpoint_head.json", self.target / "journal_head.json",
                   *journal_files(self.target)]
        snapshot = [p.read_bytes() for p in tracked]
        checkpoints = set((self.target / "checkpoints").iterdir())
        with self.assertRaises(OSError):
            writer.create_checkpoint()
        with self.assertRaises(OSError):
            append_room(writer, number)
        with self.assertRaises(EngineError):
            writer.create_checkpoint()
        self.assertEqual(journal_files(self.target), tracked[3:])
        self.assertEqual(set((self.target / "checkpoints").iterdir()), checkpoints)
        self.assertEqual([p.read_bytes() for p in tracked], snapshot)

    def test_truncated_or_partial_tail_is_never_repaired(self):
        paths = self.convert(15)
        path = paths[-1]
        original = path.read_bytes()
        shortened = b"".join(original.splitlines(keepends=True)[:-1])
        for bad in (shortened, original[:-5], original + b'{"partial":'):
            with self.subTest(size=len(bad)):
                path.write_bytes(bad)
                self.assert_refused()
                self.assertEqual(path.read_bytes(), bad)
        # Even an accurate physical marker cannot bless a malformed source.
        self.target = self.root / "malformed"
        self.target.mkdir()
        out = create_layout(self.target, path, 4096)
        self.assert_refused()
        self.assertEqual(b"".join(p.read_bytes() for p in out), bad)

    def test_publish_failure_requires_reconciliation_and_never_trims(self):
        paths = self.convert()
        before = self.marker.read_bytes()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            with patch("runtime.segments.replace_synced_file", side_effect=OSError("injected")), \
                    self.assertRaises(OSError) as failed:
                append_room(writer, 14)
            self.assertEqual(failed.exception.uncertain_journal_event_id, "EVT-" + "%026d" % 14)
            with self.assertRaises(EngineError):
                append_room(writer, 15)
        self.assertEqual(self.marker.read_bytes(), before)
        written = b"".join(p.read_bytes() for p in sorted(paths[-1].parent.iterdir()))
        self.assertTrue(written.startswith(self.original.read_bytes()))
        self.assertIn(b"EVT-00000000000000000000000014", written)
        self.assert_refused()
        self.assertEqual(b"".join(p.read_bytes() for p in sorted(paths[-1].parent.iterdir())), written)

    def test_roll_never_overwrites_pre_existing_file(self):
        with closing(JournalEngine(self.source)) as writer:
            writer.open()
            append_room(writer)
        self.original.write_bytes(b" " * 4200 + self.original.read_bytes())
        self.target.mkdir()
        paths = create_layout(self.target, self.original, 4096)
        next_file = paths[0].with_name("0000000000000002.jsonl")
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            next_file.write_bytes(b"pre-existing")
            with self.assertRaises(OSError):
                append_room(writer, 2)
        self.assertEqual(next_file.read_bytes(), b"pre-existing")
        self.assertEqual(paths[0].read_bytes(), self.original.read_bytes())
        self.assert_refused()

    def test_roll_directory_sync_failure_preserves_prior_metadata(self):
        with closing(JournalEngine(self.source)) as writer:
            writer.open()
            append_room(writer)
        self.original.write_bytes(b" " * 4200 + self.original.read_bytes())
        self.target.mkdir()
        paths = create_layout(self.target, self.original, 4096)
        before = self.marker.read_bytes()
        with closing(JournalEngine(self.target)) as writer:
            writer.open()
            with patch("runtime.segments.sync_directory", side_effect=OSError("injected")), \
                    self.assertRaises(OSError) as failed:
                append_room(writer, 2)
            self.assertEqual(failed.exception.uncertain_journal_event_id, "EVT-" + "%026d" % 2)
        self.assertEqual(self.marker.read_bytes(), before)
        self.assertEqual(paths[0].read_bytes(), self.original.read_bytes())
        self.assertEqual(len(list(paths[0].parent.iterdir())), 2)
        self.assert_refused()
