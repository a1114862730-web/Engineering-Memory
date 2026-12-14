"""A full restore must not pay for an abandoned index or bypass validation."""
import json
import unittest
from unittest.mock import patch

from runtime import replay_snapshot as disk, state, state_commitment as proof


class SnapshotCapacity(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(proof, "_proven_snapshot_cache", {}))
        self.enterContext(patch.object(proof, "_INDEX_MIN_BYTES", 0))
        self.enterContext(patch.object(proof, "_INDEX_MAX_ROWS", 4))
        self.original = state.CanonicalState()
        for k in "abcde":
            obj = {"body": {"counter": 1, "text": k}, "nested": [None, True, {}]}
            obj["entity_digest"] = state.entity_digest_of(obj).hex()
            self.original.restore_entity(k, "ROOM" if k == "b" else "MEMORY", obj)
        self.raw, self.events = self.fixture(self.original)

    @staticmethod
    def fixture(source):
        payload = dict(proof_version=1, prefix_sequence=1, prefix_event_digest="0"*64,
                       genesis_event_digest="0"*64, state_digest=source.aggregate_digest(),
                       scope_digest=proof.scope_digest(source))
        return proof.snapshot(source, 2)[1], [
            dict(event_digest="0"*64), dict(event_type=proof.COMMITMENT_EVENT, sequence_number=2,
                                           previous_event_digest="0"*64, payload=payload)]

    def restore(self, raw=None, keep=False):
        return proof.restore_proven_snapshot(
            (2, self.raw if raw is None else raw), self.events,
            self.original._schema_gate, keep_replay_digests=keep)[0]

    def test_one_pass_over_bound_no_partial_index_or_second_object_tree(self):
        for rows, size in ((4, len(self.raw)), (5, len(self.raw) - 1)):
            with self.subTest(rows=rows), patch.object(proof, "_INDEX_MAX_ROWS", rows), \
                    patch.object(proof, "_INDEX_MAX_BYTES", size):
                proof._proven_snapshot_cache.clear()
                with patch.object(proof, "_verified_frame", wraps=proof._verified_frame) as frame, \
                        patch.object(state, "_SnapshotRow", wraps=state._SnapshotRow) as indexed, \
                        patch.object(json, "loads", wraps=json.loads) as loads:
                    restored = self.restore()
                self.assertEqual([c.args[0] for c in frame.call_args_list], list("abcde"))
                self.assertFalse(indexed.called)
                self.assertFalse(loads.called)
                self.assertIsInstance(restored._entities, dict)
                self.assertEqual(restored._entities, self.original._entities)
                self.assertEqual(list(proof._proven_snapshot_cache.values()), [True])
                restored._entities["a"][1]["body"].clear()
                self.assertNotEqual(restored.aggregate_digest(), self.original.aggregate_digest())
                self.assertEqual(self.restore()._entities, self.original._entities)

    def test_no_speculative_index_or_workers_for_oversize_document(self):
        doc = proof._Document(len(self.raw), b"x"*32, "0"*64, 2, self.raw)
        with patch.object(disk, "_read", return_value=doc), \
                patch.object(disk, "_prepare_rows", wraps=disk._prepare_rows) as build:
            self.assertIsNone(disk._prepare_index(None, len(self.raw)))
            self.assertFalse(build.called)
        self.assertFalse(proof._proven_snapshot_cache)

    def test_scheduling_hint_never_relaxes_the_actual_row_limit(self):
        doc = proof._Document(len(self.raw), b"x"*32, "0"*64, 2, self.raw)
        with patch.object(disk, "_read", return_value=doc), \
                patch.object(proof, "_over_row_budget", side_effect=AssertionError("extra pass")):
            # Even an underestimated event count cannot admit five rows.
            self.assertIsNone(disk._prepare_index(None, len(self.raw), committed=4))

    def test_row_hint_is_never_a_witness(self):
        # Escaping a field can undercount the rows, and nested keys may
        # overcount them. Neither affects the reconstructed facts.
        escaped = self.raw.replace('"entity_digest":', r'"\u0065ntity_digest":')
        self.assertEqual(self.restore(escaped)._entities, self.original._entities)
        with self.assertRaises(ValueError):
            self.restore(escaped.replace('"text":"e"', '"text":"d"'))
        del self.original._entities["e"]
        item = {"body": {"entity_digest": "nested"}}
        item["entity_digest"] = state.entity_digest_of(item).hex()
        self.original.restore_entity("c", "MEMORY", item)
        self.raw, self.events = self.fixture(self.original)
        # A nested digest alone must not demote this at-limit snapshot.
        restored = self.restore()
        self.assertIsInstance(restored._entities, state._SnapshotEntities)
        self.assertEqual(restored._entities, self.original._entities)
        with self.assertRaises(ValueError):
            self.restore(self.raw.replace("nested", "edited"))
        item = {"body": [{"entity_digest": "nested"}], "other": 1}
        item["entity_digest"] = state.entity_digest_of(item).hex()
        self.original.restore_entity("c", "MEMORY", item)
        self.raw, self.events = self.fixture(self.original)
        self.assertEqual(self.restore()._entities, self.original._entities)
        with self.assertRaises(ValueError):
            self.restore(self.raw.replace("nested", "edited"))

    def test_at_bound_keeps_the_existing_index(self):
        del self.original._entities["e"]
        self.raw, self.events = self.fixture(self.original)
        with patch.object(proof, "_INDEX_MAX_BYTES", len(self.raw)):
            restored = self.restore()
        self.assertIsInstance(restored._entities, state._SnapshotEntities)
        self.assertEqual(restored.aggregate_digest(), self.original.aggregate_digest())

    def test_last_row_damage_invalid_numbers_and_duplicate_keys_remain_fatal(self):
        for token in ('"counter":0', '"counter":1.0', '"counter":NaN', '"counter":9007199254740992',
                      r'"counter":1,"\u0063ounter":1'):
            pos = self.raw.rindex('"counter":1')
            bad = self.raw[:pos] + self.raw[pos:].replace('"counter":1', token)
            with self.subTest(token=token), self.assertRaises(ValueError):
                self.restore(bad)
        for bad in (self.raw.replace('"e":[', r'"\u0061":['), self.raw[:-1] + ",}",
                    self.raw + "{}", self.raw[:-2] + "}", self.raw.replace('"e":[', '"e":{')):
            with self.subTest(tail=bad[-16:]), self.assertRaises(ValueError):
                self.restore(bad)
        self.assertFalse(proof._proven_snapshot_cache)

    def test_tail_cache_and_room_proof_rebind_after_a_full_restore(self):
        restored = self.restore(keep=True)
        self.assertEqual(restored.aggregate_digest(), self.original.aggregate_digest())
        restored.restore_entity("f", "ROOM", {"name": "added"})
        self.original.restore_entity("f", "ROOM", {"name": "added"})
        self.assertEqual(restored.aggregate_digest(), self.original.aggregate_digest())
        for key in ("state_digest", "scope_digest", "prefix_event_digest"):
            with self.subTest(key=key), patch.dict(self.events[1]["payload"], {key: "f"*64}), \
                    self.assertRaises(ValueError):
                self.restore()

    def test_whitespace_reordering_escaped_keys_and_unicode_match_reference(self):
        obj = {"字": [{"\U00010000": True, "\ue000": "😀"}]}
        obj["entity_digest"] = state.entity_digest_of(obj).hex()
        self.original.restore_entity("c", "MEMORY", obj)
        self.raw, self.events = self.fixture(self.original)
        reverse = dict(reversed(list(self.original._entities.items())))
        for raw in (self.raw, json.dumps(reverse, indent=2), json.dumps(reverse, separators=(",", ":")),
                    self.raw.replace('"c":[', r'"\u0063":['), self.raw.replace('"e":[', '"e": [')):
            with self.subTest(raw=raw[:10]):
                restored = self.restore(raw)
                self.assertEqual(restored._entities, self.original._entities)
                self.assertEqual(restored.aggregate_digest(), self.original.aggregate_digest())
