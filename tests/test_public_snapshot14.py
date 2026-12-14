"""Incremental H4 framing must match full replay for every exposed or changed row."""
import hashlib
import io
import json
import random
import unittest
from unittest.mock import patch

from runtime import replay_snapshot as disk, state, state_commitment as proof
import test_public_snapshot_cost as fixtures


class Snapshot14(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.SnapshotCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def test_reuse_frames_without_reusing_mutable_rows(self):
        a = self.f.restore()
        with patch.object(state._SnapshotEntities, "frame", autospec=True,
                          side_effect=state._SnapshotEntities.frame) as frames:
            b = self.f.restore()
            self.assertEqual(b.aggregate_digest(), self.f.digest)
            self.assertLess(frames.call_count, 400)
        b._entities["5"][1]["nested"][2]["x"] = "changed"
        self.assertNotEqual(b.aggregate_digest(), self.f.digest)
        self.assertEqual(a.aggregate_digest(), self.f.digest)
        self.assertEqual(self.f.restore().aggregate_digest(), self.f.digest)

    def test_insert_replace_delete_on_both_sides_of_block_boundaries(self):
        current = self.f.restore()
        plain = json.loads(self.f.base[1])
        keys = sorted(plain)
        for key in ("", keys[255], keys[255] + "a", keys[256], "zzz", "记忆😀"):
            current.restore_entity(key, "ROOM", {"title": key})
            plain[key] = ["ROOM", {"title": key}]
            self.assertEqual(current.aggregate_digest(), state.aggregate_digest_of(plain))
        for key in (keys[511], keys[255], "", "记忆😀"):
            del current._entities[key]
            del plain[key]
            self.assertEqual(current.aggregate_digest(), state.aggregate_digest_of(plain))
        self.assertEqual(set(current.room_entities()), {k for k, v in plain.items() if v[0] == "ROOM"})

    def test_tail_cache_cannot_mask_a_mutated_reference(self):
        current, _ = proof.restore_proven_snapshot(
            self.f.base, self.f.events, self.f.gate, keep_replay_digests=True)
        current._entities["22"][1]["nested"][2]["x"] = "changed during replay"
        self.assertNotEqual(current.aggregate_digest(), self.f.digest)
        current.disable_replay_digest_cache()
        self.assertNotEqual(current.aggregate_digest(), self.f.digest)

    def test_arbitrary_key_order_and_large_overlay_match_reference(self):
        raw = json.loads(self.f.base[1])
        keys = list(raw)
        rng = random.Random(14)
        rng.shuffle(keys)
        text = json.dumps({key: raw[key] for key in keys}, separators=(",", ":"))
        current = self.f.restore(text)
        for i, key in enumerate(keys[:300]):
            if i % 3:
                current._entities[key][1]["title"] = f"item-{i}"
                raw[key][1]["title"] = f"item-{i}"
            else:
                del current._entities[key]
                del raw[key]
            if i in (0, 1, 25, 260, 299):
                self.assertEqual(current.aggregate_digest(), state.aggregate_digest_of(raw))

    def test_resident_large_document_still_checks_every_block_and_size(self):
        payload = b"a" * (16 << 20) + b"tail"
        stamp = disk._document_digest(io.BytesIO(payload), len(payload))
        for pos in (0, (1 << 20) - 1, 1 << 20, len(payload) - 1):
            changed = payload[:pos] + b"B" + payload[pos + 1:]
            self.assertNotEqual(stamp, disk._document_digest(io.BytesIO(changed), len(payload)))
        with self.assertRaises(OSError):
            disk._document_digest(io.BytesIO(payload[:-1]), len(payload))
        self.assertEqual(disk._document_digest(io.BytesIO(b"small"), 5),
                         hashlib.sha256(b"small").digest())

    def test_ascii_snapshot_uses_whole_document_key_proof_only_when_safe(self):
        item = {"a": [1, 2, True], "s": "ascii"}
        item["entity_digest"] = state.entity_digest_of(item).hex()
        raw = json.dumps({"a": ["MEMORY", item]}, separators=(",", ":"))
        with patch.object(proof, "_ascii_keys", wraps=proof._ascii_keys) as checked:
            original = proof._index_rows(raw, False)
            self.assertEqual(checked.call_count, 0)
            escaped = proof._index_rows(raw.replace('"s":', r'"\u0073":'), False)
            self.assertGreater(checked.call_count, 0)
            self.assertEqual(original["a"].frame, escaped["a"].frame)
        with self.assertRaises(ValueError):
            proof._index_rows(raw.replace('"s":', '"s":1,"s":'), False)

    def test_failed_scope_or_state_does_not_publish_prepared_blocks(self):
        for k in ("state_digest", "scope_digest"):
            with patch.dict(self.f.payload, {k: "0" * 64}), self.assertRaises(ValueError):
                self.f.restore()
            self.assertFalse(proof._proven_snapshot_cache)
        self.assertEqual(self.f.restore().aggregate_digest(), self.f.digest)
