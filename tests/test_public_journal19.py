"""Batch classification must preserve the digest domain of every event."""
import json
import unittest
from unittest.mock import patch

from runtime import journal
from test_public_cold_cost import event


class SegmentClassificationTests(unittest.TestCase):
    def test_plain_segment_needs_no_general_decoder_and_checks_each_digest(self):
        ev = event({"z": "plain", "a": [True, -1, 0, None]})
        line = json.dumps(ev).encode("ascii")
        with patch.object(journal, "_digest_decoder", side_effect=AssertionError("mixed")):
            rows, offsets, flags = journal._ReplayEvents._decode_batch(
                b"\n" + line + b"\r\n" + line)
            self.assertEqual(rows, [ev, ev])
            self.assertEqual(offsets, (1, len(line) + 3, 2 * len(line) + 3))
            self.assertEqual(list(flags), [1, 1])
            rows, _, flags = journal._ReplayEvents._decode_batch(line.replace(b"plain", b"stale"))
            with self.assertRaises(journal.CorruptionError):
                journal.JournalStore._validate_events(rows, enumerate(rows), {}, {}, ascii_rows=flags)

    def test_tail_requires_per_line_checks_even_after_plain_rows(self):
        plain = b'{"k":"v"}\n'
        for last in (b'{"k":"\\u007f"}', b'{"k":"\x7f"}', '{"k":"中文"}'.encode()):
            raw = plain * 5 + last
            rows, offsets, flags = journal._ReplayEvents._decode_batch(raw)
            self.assertEqual(list(flags), [1] * 5 + [0])
            self.assertEqual(rows[-1], json.loads(last))
            self.assertEqual(offsets[-2:], (len(plain) * 5, len(raw)))
        for last in (b'{"n":9007199254740992}', b'{"n":1.0}', b'{"n":0}{}'):
            self.assertIsNone(journal._ReplayEvents._decode_batch(plain * 5 + last))
