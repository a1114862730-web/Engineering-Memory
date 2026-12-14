"""Bounded cold scans, mixed generations and unchanged chain checks."""
import unittest
from unittest.mock import patch

from runtime import journal, segments
from runtime.jcs import jcs_sha256_hex
import test_public_resident_journal as fixtures


class SwitchingJournals(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ResidentJournalTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(segments, "_COLD_MIN_BYTES", 1))
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1))
        self.check = self.enterContext(patch.object(
            journal, "_cold_check", wraps=journal._cold_check))
        self.cut = len(segments.journal_files(self.f.main)[0].read_bytes().splitlines())

    def chain(self, n=32, *, start=0, duplicate=False):
        rows = list(self.f.events[:start])
        for i in range(start, n):
            event = dict(self.f.events[i % 32], actor="other", sequence_number=i+1,
                         event_id="EVT-" + str(0 if duplicate and i == start else i).zfill(26),
                         previous_event_digest=rows[-1]["event_digest"] if rows else None)
            del event["event_digest"]
            event["event_digest"] = jcs_sha256_hex(event)
            rows.append(event)
        return rows

    def test_switch_and_return_never_use_the_other_identity(self):
        first = self.f.load(self.f.main)
        self.check.assert_not_called()
        other = self.chain()
        path = self.f.layout("other", other)
        for root, events in [(path, other), (self.f.main, self.f.events)]:
            self.check.reset_mock()
            read = self.f.load(root)
            self.assertEqual(read.events, events)
            self.assertCountEqual([args.args[0] for args in self.check.call_args_list],
                                  [p.read_bytes() for p in segments.journal_files(root)[:-1]])
            self.check.reset_mock()
            self.assertEqual(self.f.load(root).events, events)
            self.check.assert_not_called()
        self.assertEqual(first.events, self.f.events)

    def test_long_switch_checks_every_sealed_block_after_shared_prefix(self):
        rows = self.chain(108, start=self.cut)
        path = self.f.layout("longer", rows)
        parts = segments.journal_files(path)
        self.assertGreater(len(parts), 18)
        self.assertEqual(self.f.load(path).events, rows)
        self.assertCountEqual([args.args[0] for args in self.check.call_args_list],
                              [p.read_bytes() for p in parts[1:-1]])

    def test_duplicate_across_shared_prefix_still_rejected(self):
        old = journal._segment_index
        rows = self.chain(start=self.cut, duplicate=True)
        with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
            self.f.load(self.f.layout("duplicate", rows))
        self.assertTrue(self.check.called)
        self.assertIs(old, journal._segment_index)

    def test_valid_worker_result_for_wrong_predecessor_is_rejected(self):
        old = journal._segment_index
        rows = self.f.events[:self.cut] + self.chain()[self.cut:]
        with self.assertRaisesRegex(journal.CorruptionError, "previous_event_digest"):
            self.f.load(self.f.layout("fork", rows))
        self.assertIs(old, journal._segment_index)

    def test_switch_with_worker_failure_still_verifies_the_tail(self):
        self.check.side_effect = lambda *a, **kw: None
        rows = self.chain(start=self.cut)
        self.assertEqual(self.f.load(self.f.layout("ok", rows)).events, rows)
        old = journal._segment_index
        rows[-5]["actor"] = "wrong"
        with self.assertRaises(journal.CorruptionError):
            self.f.load(self.f.layout("damaged", rows))
        self.assertIs(old, journal._segment_index)

    def test_worker_slices_keep_exact_byte_offsets_and_actors(self):
        events = self.chain(6)
        events[-1]["actor"] = "不同的参与者"
        del events[-1]["event_digest"]
        events[-1]["event_digest"] = jcs_sha256_hex(events[-1])
        lines = [(journal.canonical_json(e) + "\r\n").encode() for e in events]
        data = b"".join(lines)
        expected = [(e["event_id"], e["event_digest"], e["actor"], sum(map(len, lines[:i])))
                    for i, e in enumerate(events)]
        for target in (1, len(lines[0]), len(lines[0]) + 1, len(data) * 2):
            self.assertEqual(journal._sealed_rows(data, target), (0, None, expected))
        self.assertIsNone(journal._sealed_rows(data + b"not valid\n", 1))

    def test_worker_checks_links_and_duplicates_across_slices(self):
        rows = self.chain(start=1, duplicate=True)
        with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
            journal._sealed_rows(b"\n".join(journal.canonical_json(e).encode() for e in rows), 1)
        fork = self.f.events[:1] + self.chain()[1:]
        with self.assertRaisesRegex(journal.CorruptionError, "previous_event_digest"):
            journal._sealed_rows(b"\n".join(journal.canonical_json(e).encode() for e in fork), 1)
