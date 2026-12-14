"""The speculative workers must validate the same JSON domain as serial replay."""
import hashlib
import json
import unittest
from unittest.mock import patch

from runtime import journal, replay_snapshot as disk, state, state_commitment as proof


class PieceDecoding(unittest.TestCase):
    @staticmethod
    def piece(value):
        entity = {"body": value}
        entity["entity_digest"] = state.entity_digest_of(entity).hex()
        return json.dumps({"id": ["MEMORY", entity]}, separators=(",", ":"),
                          ensure_ascii=False)[1:-1]

    def test_ascii_with_quotes_colons_and_escaped_slashes_uses_whole_piece_proof(self):
        raw = self.piece({"a": ['"key": [1]', "a\\b", "x y", "line\n"]})
        with patch.object(proof, "_ascii_keys", side_effect=AssertionError("redundant")):
            self.assertEqual(proof._verify_piece(raw.encode()), 1)
        self.assertEqual(len(proof._index_rows("{" + raw + "}", False)), 1)

    def test_ascii_pieces_share_one_immutable_encoding_unicode_keeps_offsets(self):
        for value in ("abc", "字😀"):
            member = self.piece(value)
            raw = "{" + ",".join(member.replace('"id"', '"k%d"' % i, 1)
                                 for i in range(15)) + "}"
            frames = []

            def check(workers, command, data):
                frames.append(data)
                count = proof._verify_piece(bytes(data))
                return hashlib.sha256(data).digest() + count.to_bytes(4, "big")

            with self.subTest(value=value), patch.object(journal, "_request", check):
                actual = disk._parallel_rows(raw, disk._cuts(raw))
                self.assertEqual(actual, proof._index_rows(raw, False))
                self.assertEqual(len(frames), 3)
                if raw.isascii():
                    self.assertTrue(all(isinstance(v, memoryview) and v.readonly
                                        and v.obj is frames[0].obj for v in frames))
                    self.assertEqual(frames[0].obj, raw.encode("utf-8"))
                else:
                    self.assertTrue(all(type(v) is bytes for v in frames))

    def test_escaped_and_non_ascii_keys_require_decoded_key_check(self):
        raw = self.piece({"a": "value"})
        escaped = raw.replace('"a":', r'"\u0061":')
        with patch.object(proof, "_ascii_keys", wraps=proof._ascii_keys) as check:
            self.assertEqual(proof._verify_piece(escaped.encode()), 1)
            self.assertTrue(check.called)
        for body in ('"字":', r'"\u5b57":'):
            with self.subTest(body=body), self.assertRaises(proof._UseReference):
                proof._verify_piece(raw.replace('"a":', body).encode())

    def test_worker_rejects_duplicates_numbers_and_malformed_boundaries(self):
        raw = self.piece({"a": 0})
        for token in ('"a":0,"a":0', r'"a":0,"\u0061":0', '"a":0.0',
                      '"a":NaN', '"a":9007199254740992', '"a" :1'):
            with self.subTest(token=token), self.assertRaises((ValueError, proof._UseReference)):
                proof._verify_piece(raw.replace('"a":0', token).encode())
        for bad in (raw.replace('":[', '" :['), raw + ",", raw + " ", raw[1:]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                proof._verify_piece(bad.encode())
