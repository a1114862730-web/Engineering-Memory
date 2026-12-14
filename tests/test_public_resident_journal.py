"""Segment offsets survive an open only when the same bytes were re-verified."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import journal, segments
from runtime.jcs import jcs_sha256_hex
from runtime.segments import create_layout, journal_files
from test_public_cold_cost import event


class ResidentJournalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(journal, "_segment_index", ()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.events = []
        for n in range(32):
            item = event({"counter": n, "description": "x" * 500})
            item.update(sequence_number=n + 1, event_id="EVT-" + str(n).zfill(26),
                        previous_event_digest=self.events[-1]["event_digest"] if n else None)
            del item["event_digest"]
            item["event_digest"] = jcs_sha256_hex(item)
            self.events.append(item)
        self.main = self.layout("original", self.events)
        self.load(self.main)

    def layout(self, key, events, suffix=b"\n"):
        target = self.root / key
        target.mkdir()
        data = b"\n".join(journal.canonical_json(e).encode() for e in events)
        source = target / "plain"
        source.write_bytes(data + suffix)
        create_layout(target, source, 4096)
        return target

    def load(self, root):
        store = journal.JournalStore(root)
        store.load(read_only=True, _indexed=True)
        return store

    def test_exact_reopen_uses_verified_offsets_and_immutable_identity(self):
        class NoSplit(bytes):
            def split(self, *args, **kwargs):
                raise AssertionError("warm replay split the full segment")

        read = segments._HashedReader.read
        reads = []

        def checked(reader, size):
            data = read(reader, size)
            reads.append(len(data))
            return NoSplit(data)

        saved = journal._segment_index
        with patch.object(segments._HashedReader, "read", checked), patch.object(
                journal._ReplayEvents, "_decode_batch", side_effect=AssertionError("decode")):
            a = self.load(self.main)
            b = self.load(self.main)
        self.assertEqual(reads, [path.stat().st_size for path in journal_files(self.main)] * 2)
        self.assertGreater(len(saved), 2)
        self.assertTrue(all(x is y for x, y in zip(saved, journal._segment_index)))
        with self.assertRaises(TypeError):
            saved[0].ids[self.events[0]["event_id"]] = "changed"
        self.assertTrue(all(r is None for r in a._events._rows[:-1]))
        self.assertTrue(a.has_event(self.events[0]["event_id"]))
        self.assertFalse(b.has_event("unknown"))
        a._events[0]["payload"].clear()
        self.assertEqual(b.events, self.events)
        self.assertFalse(b._events._blocks)
        self.assertEqual(b._events[::-2], self.events[::-2])
        with self.assertRaises(IndexError):
            a._events[-len(self.events)-1]

    def test_prefix_duplicates_and_partial_tail_rejected_without_cache_poisoning(self):
        first = journal._segment_index
        duplicate = dict(self.events[-1], event_id=self.events[0]["event_id"])
        del duplicate["event_digest"]
        duplicate["event_digest"] = jcs_sha256_hex(duplicate)
        bad = self.layout("duplicate", self.events[:-1] + [duplicate])
        with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
            self.load(bad)
        self.assertIs(journal._segment_index, first)
        with self.assertRaises(journal.CorruptionError):
            self.load(self.layout("partial", self.events, b"\n{"))
        self.assertIs(journal._segment_index, first)
        self.assertEqual(self.load(self.main).events, self.events)

    def test_tightened_limit_and_generation_change_keep_old_view_private(self):
        old = self.load(self.main)
        with patch.object(journal, "_INDEX_MAX_EVENTS", 2):
            limited = self.load(self.main)
            self.assertEqual(limited.events, self.events)
            self.assertLessEqual(sum(len(block.ids) for block in journal._segment_index), 2)
        replacement = self.layout("replacement", self.events[:-1], b"")
        current = self.load(replacement)
        self.assertEqual(current.events, self.events[:-1])
        self.assertFalse(current.has_event(self.events[-1]["event_id"]))
        self.assertEqual(old.events, self.events)

    def test_equal_length_last_file_edit_still_requires_full_read(self):
        last = journal_files(self.main)[-1]
        blob = last.read_bytes()
        changed = blob.replace(b"xxx", b"xxa", 1)
        self.assertNotEqual(changed, blob)
        last.write_bytes(changed)
        with self.assertRaises(journal.CorruptionError):
            self.load(self.main)
