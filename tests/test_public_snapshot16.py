"""Only an exact, independent digest check can complete speculative indexing."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

from runtime import journal, replay_snapshot as disk, state, state_commitment as proof
from runtime.jcs import canonical_json


class SnapshotPieces(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(disk, "_PIECE_MIN", 1, create=True))
        self.enterContext(patch.object(os, "cpu_count", return_value=12))
        self.rows = {}
        for i in range(18):
            key = "MEM-" + str(i).zfill(26)
            entity = {"memory_id": key, "claim": "中文" if i == 3 else "a\\n",
                      "counter": i, "room_id": "local", "status": "ACTIVE"}
            entity["entity_digest"] = state.entity_digest_of(entity).hex()
            self.rows[key] = ["MEMORY", entity]
        self.raw = canonical_json(self.rows)

    def test_parallel_matches_serial_and_checks_three_parts(self):
        with patch.object(disk, "_piece_count", wraps=disk._piece_count) as check:
            verified = disk._prepare_rows(self.raw)
        self.assertEqual(check.call_count, 3)
        self.assertEqual(verified, proof._index_rows(self.raw, False))
        self.assertEqual(len(verified), 18)

    def test_actual_piece_path_does_not_need_serial_retry(self):
        self.assertEqual(disk._parallel_rows(self.raw, disk._cuts(self.raw)),
                         proof._index_rows(self.raw, False))

    def test_overlong_piece_rejected_before_slice(self):
        class NoSlice(str):
            def __getitem__(self, key):
                raise AssertionError("overlong slice")

        self.assertEqual(disk._piece_count(None, NoSlice(), 1, (64 << 20) + 2), 0)

    def test_stale_digest_rejected_in_every_third(self):
        for i in (0, 9, 17):
            bad = self.raw.replace('"counter":%d,' % i, '"counter":42,')
            self.assertNotEqual(self.raw, bad)
            with self.subTest(index=i), self.assertRaises(ValueError):
                disk._prepare_rows(bad)

    def test_worker_preserves_numeric_and_duplicate_key_rules(self):
        first = next(iter(self.rows))
        entry = json.dumps(first) + ":" + canonical_json(self.rows[first])
        self.assertEqual(proof._verify_piece(entry.encode()), 1)
        for replacement in ['"counter":0,"counter":0', '"counter":0.0',
                            '"counter":9007199254740992']:
            with self.subTest(replacement=replacement), self.assertRaises((ValueError, proof._UseReference)):
                proof._verify_piece(entry.replace('"counter":0', replacement).encode())

    def test_cut_in_nested_content_takes_normal_path(self):
        key = next(iter(self.rows))
        item = self.rows[key][1]
        item["items"] = [{"inner": 1}]
        item["entity_digest"] = state.entity_digest_of(item).hex()
        raw = canonical_json(self.rows)
        false_cut = raw.index('}],"', raw.index('"items":')) + 2
        end = raw.rindex('}],"') + 2
        with patch.object(disk, "_cuts", return_value=(0, false_cut, end, len(raw)-1)):
            self.assertEqual(disk._prepare_rows(raw), proof._index_rows(raw, False))

    def test_bad_reply_cannot_skip_validation(self):
        first = self.raw.replace('"counter":0,', '"counter":1,')
        for bad in [None, b"ok", hashlib.sha256(b"wrong").digest() + b"\0\0\0\6"]:
            with self.subTest(reply=bad), patch.object(journal, "_request", return_value=bad):
                with self.assertRaises(ValueError):
                    disk._prepare_rows(first)

    def test_total_count_and_actual_boundaries_must_agree(self):
        with patch.object(disk, "_piece_count", return_value=1), patch.object(
                proof, "_index_rows", wraps=proof._index_rows) as index:
            self.assertEqual(len(disk._prepare_rows(self.raw)), 18)
            self.assertIs(index.call_args.args[1], False)

    def test_duplicate_across_pieces_fails(self):
        keys = list(self.rows)
        first = self.raw.replace(keys[-1], keys[0])
        with self.assertRaises(ValueError):
            disk._prepare_rows(first)

    def test_unavailable_pool_uses_complete_validation(self):
        with patch.object(disk.ThreadPoolExecutor, "submit", side_effect=RuntimeError):
            self.assertEqual(disk._prepare_rows(self.raw), proof._index_rows(self.raw, False))
            with self.assertRaises(ValueError):
                disk._prepare_rows(self.raw.replace('"counter":0,', '"counter":1,'))
