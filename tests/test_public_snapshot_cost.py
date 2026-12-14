"""Snapshot reads must verify the current proof without expanding unrelated rows."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from ingestion.projection_restore import open_canonical
from runtime import state_commitment as proof
from runtime.engine import JournalEngine, StateMismatchError
from runtime.state import CanonicalState, entity_digest_of
import test_public_replay_snapshot as fixtures


class SnapshotCostTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(proof, "_proven_snapshot_cache", {}))
        state = CanonicalState()
        self.gate = state._schema_gate
        for i in range(520):
            item = {"title": "工程😀", "nested": [i, True, {"x": None}]}
            item["entity_digest"] = entity_digest_of(item).hex()
            state.restore_entity(str(i), "ROOM" if i == 2 else "MEMORY", item)
        self.digest = state.aggregate_digest()
        self.base = proof.snapshot(state, 2)
        self.payload = dict(proof_version=1, prefix_sequence=1, prefix_event_digest="0"*64,
                            genesis_event_digest="0"*64, state_digest=self.digest,
                            scope_digest=proof.scope_digest(state))
        self.events = [dict(event_digest="0"*64),
                       dict(event_type=proof.COMMITMENT_EVENT, sequence_number=2,
                            previous_event_digest="0"*64, payload=self.payload)]

    def restore(self, raw=None):
        base = self.base if raw is None else (2, raw)
        return proof.restore_proven_snapshot(base, self.events, self.gate)[0]

    def test_read_cost_and_detachment(self):
        cold = self.restore()
        self.assertEqual(cold.aggregate_digest(), self.digest)
        with patch("runtime.state.entity_digest_of", wraps=entity_digest_of) as digest, \
                patch.object(json, "loads", wraps=json.loads) as load:
            state = self.restore()
            self.assertEqual(set(state.room_entities()), {"2"})
            self.assertEqual(state.entity_count(), 520)
            self.assertTrue(state.has("1"))
            self.assertEqual(state.aggregate_digest(), self.digest)
            self.assertLessEqual(digest.call_count, 2)
            self.assertTrue(all(len(call.args[0]) < 1024 for call in load.call_args_list))
        handle = state._entities["1"][1]
        handle["nested"][2]["x"] = "changed"
        self.assertNotEqual(state.aggregate_digest(), self.digest)
        self.assertEqual(cold.aggregate_digest(), self.digest)
        self.assertEqual(self.restore().aggregate_digest(), self.digest)
        self.assertEqual(proof.snapshot(cold, 2), self.base)

    def test_bounds_and_failed_proofs_do_not_publish_an_index(self):
        with patch.dict(self.payload, state_digest="f"*64), self.assertRaises(ValueError):
            self.restore()
        self.assertFalse(proof._proven_snapshot_cache)
        for bound in ("_INDEX_MAX_ROWS", "_INDEX_MAX_BYTES"):
            with self.subTest(bound=bound), patch.object(proof, bound, 3):
                self.assertEqual(self.restore().aggregate_digest(), self.digest)
                self.assertEqual(list(proof._proven_snapshot_cache.values()), [True])
        self.restore()
        self.restore(self.base[1].replace("工程", r"\u5de5\u7a0b"))
        self.assertEqual(sum(v is not True for v in proof._proven_snapshot_cache.values()), 1)

    def test_rebind_proof_and_validate_every_changed_byte(self):
        self.restore()
        with patch.dict(self.payload, scope_digest="f"*64), self.assertRaises(ValueError):
            self.restore()
        raw = self.base[1]
        for invalid in (raw.replace("工程", "工厂", 1),
                        raw.replace('"title":', '"title":"x","title":', 1),
                        '{"0":["ROOM",{}],' + raw[1:],
                        raw[:-1] + ",}", raw + "x"):
            with self.assertRaises(ValueError):
                self.restore(invalid)
        self.assertEqual(self.restore("  " + raw).aggregate_digest(), self.digest)
        self.assertEqual(self.restore().aggregate_digest(), self.digest)

    def test_overlay_after_replay_and_eviction(self):
        state = self.restore()
        state.enable_replay_digest_cache()
        state.restore_entity("0", "ROOM", {"new": True})
        state.restore_entity("888", "ROOM", {"new": False})
        state.disable_replay_digest_cache()
        self.assertEqual(set(state.room_entities()), {"0", "2", "888"})
        self.assertNotEqual(state.aggregate_digest(), self.digest)
        del state._entities["888"]
        self.assertFalse(state.has("888"))
        self.restore(self.base[1].replace("工程", r"\u5de5\u7a0b"))
        self.assertTrue(state.get("0")[1]["new"])
        self.assertEqual(self.restore().aggregate_digest(), self.digest)

    def test_index_preserves_tail_drift_detection_and_writer_publication(self):
        fixture = fixtures.PublicReplaySnapshotTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch.object(proof, "_INDEX_MIN_BYTES", 0):
            tip = fixture.append_tail()
            apply = CanonicalState.apply_event
            def inject(state, kind, payload):
                apply(state, kind, payload)
                state._entities[payload["entity_id"]][1]["title"] = "changed"
            with closing(JournalEngine(fixture.root)) as reader:
                with patch.object(CanonicalState, "apply_event", inject), \
                        self.assertRaisesRegex(StateMismatchError, "CHECKPOINT_FINAL_STATE_MISMATCH"):
                    open_canonical(reader, read_only=True)
            with closing(JournalEngine(fixture.root)) as writer:
                open_canonical(writer)
                self.assertEqual(writer.state.aggregate_digest(), tip["state_digest"])
                writer.publish_state_commitment()
                cp = writer.create_checkpoint()
                self.assertEqual(cp["state_digest"], tip["state_digest"])


if __name__ == "__main__":
    unittest.main()
