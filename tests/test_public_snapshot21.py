"""Bound the lifetime of immutable snapshot inputs without trusting a worker."""
import hashlib
import io
import json
import types
import unittest
import weakref
from unittest.mock import patch

from runtime import journal, replay_snapshot as disk, state, state_commitment as proof


def document():
    rows = {}
    for i in range(12):
        key = "memory-" + str(i)
        entity = dict(memory_id=key, room_id="共同的房间", memory_type="FACT",
                      status="ACTIVE", freshness_status="KNOWN", claim="中文 😀",
                      provenance_refs=["source-" + str(i)], nested={"a": 0})
        entity["entity_digest"] = state.entity_digest_of(entity).hex()
        rows[key] = ["MEMORY", entity]
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


class SnapshotLifetime(unittest.TestCase):
    def test_private_labels_preserve_exact_fields_and_references(self):
        raw = document()
        rows = proof._index_rows(raw, False)
        first, second = rows["memory-0"], rows["memory-1"]
        self.assertIs(first.kind, second.kind)
        self.assertEqual(first.summary, ("共同的房间", "FACT", "ACTIVE", "KNOWN",
                                         ("source-0",), None))
        for i in range(4):
            self.assertIs(first.summary[i], second.summary[i])
        self.assertEqual(second.summary[4], ("source-1",))
        other = proof._index_rows(raw, True)
        self.assertEqual(rows, other)
        self.assertIsNot(first.summary[0], other["memory-0"].summary[0])

    def test_label_table_has_length_and_cardinality_limits(self):
        share = proof._index_labels()
        def fresh(value):
            return value.encode().decode()
        long = "x" * 65
        self.assertIsNot(share(fresh(long)), share(fresh(long)))
        labels = ["name-" + str(i) for i in range(256)]
        for label in labels:
            self.assertIs(share(label), share(fresh(label)))
        self.assertIsNot(share(fresh("next")), share(fresh("next")))
        self.assertIs(share(fresh(labels[0])), labels[0])

    def test_worker_releases_frame_before_check_and_binds_original_bytes(self):
        class Frame(bytearray):
            pass

        raw = document()[1:-1].encode("utf-8")
        output = io.BytesIO()
        refs = []
        verify = proof._verify_piece_text
        def read(stream, limit):
            stream.read()
            frame = Frame(raw)
            refs.append(weakref.ref(frame))
            return frame

        def check(text):
            self.assertIsNone(refs[0]())
            return verify(text)

        source = io.BufferedReader(io.BytesIO(b"1"))
        with patch.object(proof.sys, "stdin", types.SimpleNamespace(buffer=source)), \
                patch.object(proof.sys, "stdout", types.SimpleNamespace(buffer=output)), \
                patch.object(journal, "_read_frame", read), \
                patch.object(proof, "_verify_piece_text", check):
            proof._serve_pieces()
        output.seek(0)
        self.assertEqual(journal._read_frame(output),
                         hashlib.sha256(raw).digest() + (12).to_bytes(4, "big"))

    def test_even_plausible_piece_counts_cannot_mask_nested_duplicate(self):
        raw = document().replace('"a":0', r'"a":0,"\u0061":0', 1)
        def answer(workers, command, data):
            return (hashlib.sha256(data).digest()
                    + bytes(data).count(b'"memory_id":').to_bytes(4, "big"))
        with patch.object(journal, "_request", answer):
            with self.assertRaisesRegex(ValueError, "DUPLICATE_KEY"):
                disk._parallel_rows(raw, disk._cuts(raw))
