"""A warm open still proves the exact file and current journal binding."""
from contextlib import closing
import json
import os
import unittest
from unittest.mock import patch

from ingestion.projection_restore import open_canonical
from runtime import replay_snapshot as replay, state_commitment as proof
from runtime.engine import JournalEngine
import test_public_replay_snapshot as fixtures


class ResidentSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(proof, "_proven_snapshot_cache", {}))
        self.enterContext(patch.object(proof, "_INDEX_MIN_BYTES", 1))
        self.fixture = fixtures.PublicReplaySnapshotTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path = self.fixture.path
        self.assertEqual(self.fixture.read()["path"], "DIRECT_RESTORE")

    def test_same_bytes_reuse_text_but_not_mutable_rows(self):
        load = json.loads
        original = self.path.read_text(encoding="utf8")

        def limited(raw, *args, **kwargs):
            self.assertFalse(raw == original, "decoded whole file again")
            return load(raw, *args, **kwargs)
        with patch.object(replay.json, "loads", limited), \
                patch.object(proof, "_snapshot_key", side_effect=AssertionError("rehash")), \
                patch.object(proof, "verify_state", wraps=proof.verify_state) as verify:
            with closing(JournalEngine(self.fixture.root)) as reader:
                open_canonical(reader, read_only=True)
                key = reader.state.entity_ids()[0]
                reader.state._entities[key][1]["title"] = "local mutation"
                self.assertNotEqual(reader.state.aggregate_digest(), self.fixture.proof["state_digest"])
            self.assertEqual(self.fixture.read()["path"], "DIRECT_RESTORE")
            self.assertEqual(verify.call_count, 2)

    def test_same_stamp_edit_then_original_with_tail(self):
        before = self.path.stat()
        original = self.path.read_bytes()
        changed = original.replace(b"Storage test", b"Changed test", 1)
        self.assertNotEqual(original, changed)
        self.assertEqual(len(changed), len(original))
        self.path.write_bytes(changed)
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.fixture.read()["fallback_reason"], "SNAPSHOT_INVALID")
        self.path.write_bytes(original)
        self.fixture.append_tail()
        result = self.fixture.read()
        self.assertEqual(result["path"], "RESTORE_PLUS_TAIL")
        self.assertEqual(result["replay_executed"], 1)

    def test_warm_file_never_overrides_live_scope(self):
        with closing(JournalEngine(self.fixture.root)) as reader:
            reader.open(read_only=True)
            events = reader.journal.events
            events[-1]["payload"]["scope_digest"] = "0" * 64
            with self.assertRaises(replay.SnapshotRejected):
                replay.restore_snapshot(reader, events, lambda *_: True)

    def test_interleaved_change_during_a_cache_hit_falls_back(self):
        check = replay._same_file
        checks = []

        def change(path, stream, info):
            checks.append(info)
            if len(checks) == 2:
                # Change the length after SHA-256, before accepting a cache hit.
                with path.open("ab") as target:
                    target.write(b"!")
            check(path, stream, info)

        with patch.object(replay, "_same_file", change):
            self.assertEqual(self.fixture.read()["fallback_reason"], "SNAPSHOT_INVALID")
        self.assertEqual(len(checks), 2)

    def test_miss_and_eviction_are_bounded_by_verified_content(self):
        original = self.path.read_bytes()
        for n in range(1, 8):
            doc = json.loads(original)
            # Distinct valid representations of the same proved state.
            doc["state_json"] = doc["state_json"].replace('":', '" :', n)
            self.path.write_bytes(json.dumps(doc).encode())
            self.assertEqual(self.fixture.read()["path"], "DIRECT_RESTORE")
            self.assertLessEqual(len(proof._proven_snapshot_cache), 4)
            self.assertLessEqual(sum(v is not True for v in proof._proven_snapshot_cache.values()), 1)
        self.path.write_bytes(original)
        self.assertEqual(self.fixture.read()["path"], "DIRECT_RESTORE")
        self.assertIsNotNone(proof._resident_document(len(original)))
        with patch.object(proof, "_proven_snapshot_cache", {}), \
                patch.object(proof, "_INDEX_MAX_BYTES", 1):
            self.assertEqual(self.fixture.read()["path"], "DIRECT_RESTORE")
            self.assertIsNone(proof._resident_document(len(original)))
