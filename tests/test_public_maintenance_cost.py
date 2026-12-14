"""Proof publication may reuse verification, never a caller's mutable mirror."""
from contextlib import closing
import io
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from ingestion.projection_restore import open_canonical
from runtime import journal, replay_snapshot, state_commitment
from runtime.engine import JournalEngine, StateMismatchError
from runtime.jcs import canonical_json
from runtime.state import CanonicalState, entity_digest_frame, entity_digest_of
from runtime.segments import journal_files, create_layout
import test_public_replay_snapshot as existing
from test_public_storage import append_room


class MaintenanceCostTests(unittest.TestCase):
    def setUp(self):
        self.fixture = existing.PublicReplaySnapshotTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.cache = self.fixture.path

    def test_fresh_mirror_and_only_identical_sealed_prefix_reuses_validation(self):
        paths = journal_files(self.root)
        prior = sum(len(p.read_bytes().splitlines()) for p in paths[:-1])
        self.assertGreater(prior, 0)
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            writer.journal.events[0]["payload"]["entity"]["title"] = "stale mirror"
            for i in range(7, 15):
                append_room(writer, i)
            self.assertGreater(len(journal_files(self.root)), len(paths))
            count = len(writer.journal.events)
            with patch.object(journal, "jcs_sha256_hex", wraps=journal.jcs_sha256_hex) as check:
                writer.publish_state_commitment()
                self.assertEqual(check.call_count, count - prior)
            self.assertEqual(writer.journal.events[0]["payload"]["entity"]["title"], "Storage test")
            writer.create_checkpoint()
        with closing(JournalEngine(self.root)) as reader:
            with patch.object(journal, "jcs_sha256_hex", wraps=journal.jcs_sha256_hex) as check:
                reader.open(read_only=True)
                self.assertEqual(check.call_count, count + 1)

    def test_equal_length_rewrite_with_new_accurate_layout_cannot_bypass_proof(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            append_room(writer, 7)
            original = b"".join(p.read_bytes() for p in journal_files(self.root))
            changed = original.replace(b"Storage test", b"St0rage test", 1)
            self.assertNotEqual(changed, original)
            self.assertEqual(len(changed), len(original))
            # Simulate a replacement with accurate physical hashes but stale event digests.
            replacement = self.root.parent / "changed.jsonl"
            replacement.write_bytes(changed)
            (self.root / "events.jsonl").rename(self.root.parent / "saved-segments")
            (self.root / "journal-layout.json").rename(self.root.parent / "saved-layout")
            create_layout(self.root, replacement, 4096)
            with self.assertRaises(journal.CorruptionError):
                writer.publish_state_commitment()
            self.assertEqual(writer.checkpoints.latest, self.fixture.proof)
            self.assertEqual(b"".join(p.read_bytes() for p in journal_files(self.root)), changed)

    def test_caller_state_drift_still_blocks_publication(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            append_room(writer, 7)
            writer.state._entities[writer.state.entity_ids()[0]][1]["title"] = "wrong"
            before = [p.read_bytes() for p in journal_files(self.root)]
            with self.assertRaises(StateMismatchError):
                writer.publish_state_commitment()
            self.assertEqual(before, [p.read_bytes() for p in journal_files(self.root)])

    def test_append_with_id_already_in_a_sealed_segment_is_rejected(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            event = append_room(writer, 7)
            duplicate = dict(event, event_id=writer.journal.events[0]["event_id"],
                             previous_event_digest=event["event_digest"],
                             sequence_number=event["sequence_number"] + 1)
            del duplicate["event_digest"]
            duplicate["event_digest"] = journal.jcs_sha256_hex(duplicate)
            writer.journal.append(duplicate)
            with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
                writer.publish_state_commitment()
            self.assertEqual(writer.checkpoints.latest, self.fixture.proof)

    def test_batch_boundaries_preserve_utf16_json_and_utf8_digest_order(self):
        state = CanonicalState()
        keys = [f"k{i:04d}" for i in reversed(range(1023))] + ["\ue000", "😀", "汉字"]
        frames = {}
        for k in keys:
            entity = {"text": [k, '"\\\n😀', None, True, 42]}
            digest = entity_digest_of(entity)
            entity["entity_digest"] = digest.hex()
            frames[k] = entity_digest_frame("MEMORY", k, digest)
            state.restore_entity(k, "MEMORY", entity, _already_cloned=True)
            if k != "汉字":
                state._canonical_json_by_id[k] = ("MEMORY", canonical_json(entity), digest, entity)
        expected = canonical_json(state._entities)
        for trusted in (True, False):
            self.assertEqual(state_commitment.snapshot(state, 1, _trusted_canonical_json=trusted),
                             (1, expected))
        ordered = sorted(keys, key=lambda k: k.encode("utf-8"))
        reference = hashlib.sha256(b"".join(frames[k] for k in ordered)).hexdigest()
        self.assertEqual(state.aggregate_digest(), reference)
        state.enable_replay_digest_cache()
        self.assertEqual(state.aggregate_digest(), reference)
        self.assertEqual(state_commitment.snapshot(SimpleNamespace(_entities={}), 0), (0, "{}"))

    def test_only_verified_exact_bytes_can_reuse_entity_hashes(self):
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            events = reader.journal.events
            raw = json.loads(self.cache.read_bytes())["state_json"] + " " * 4096
            def restore(text):
                return state_commitment.restore_proven_snapshot(
                    (len(events), text), events, reader._schema_gate)[0]
            with patch.object(state_commitment, "_proven_snapshot_cache", {}):
                state = restore(raw)
                state._entities[state.entity_ids()[0]][1]["title"] = "stale"
                with patch("runtime.state.entity_digest_of", side_effect=AssertionError("rehash")):
                    rebuilt = restore(raw)
                self.assertEqual(rebuilt.aggregate_digest(), self.fixture.proof["state_digest"])
                corrupt = raw.replace("Storage test", "St0rage test", 1)
                with self.assertRaisesRegex(ValueError, "ENTITY_DIGEST_INVALID"):
                    restore(corrupt)
                with self.assertRaisesRegex(ValueError, "ENTITY_DIGEST_INVALID"):
                    restore(corrupt)
                events[-1]["payload"]["scope_digest"] = "0" * 64
                with self.assertRaisesRegex(ValueError, "REPLAY_STATE_MISMATCH"):
                    restore(raw)

    def test_streamed_snapshot_matches_original_jcs_even_across_escape_boundaries(self):
        data = {'format': "EMH_REPLAY_SNAPSHOT_V1", 'sequence': 13, 'checkpoint_digest': '0' * 64}
        raw = '{"汉字😀":"\\\\\\"\\t"}\n\b\r\f\t\x00\x1f' * 2400
        expected = canonical_json(dict(data, state_json=raw)).encode()
        out = io.BytesIO()
        with patch.object(replay_snapshot, "_CHUNK_CHARS", 17):
            replay_snapshot._write_document(out, data["checkpoint_digest"], 13, raw)
        self.assertEqual(out.getvalue(), expected)
        self.assertEqual(json.loads(out.getvalue())["state_json"], raw)

    def test_short_write_preserves_checkpoint_and_old_cache_then_repairs(self):
        old = self.cache.read_bytes()
        real_fdopen = os.fdopen
        def short(fd, mode):
            stream = real_fdopen(fd, mode)
            write = stream.write
            stream.write = lambda data: write(data[:-1])
            return stream
        with closing(JournalEngine(self.root)) as writer, patch("runtime.engine.SNAPSHOT_INTERVAL", 1):
            open_canonical(writer)
            append_room(writer, 7)
            real_write = replay_snapshot.replace_synced_file
            with patch.object(replay_snapshot, "os", wraps=os) as io_os, \
                    patch.object(replay_snapshot, "replace_synced_file", wraps=real_write) as publish:
                io_os.fdopen.side_effect = short
                cp = writer.create_checkpoint()
                self.assertEqual(writer.snapshot_maintenance, "DEFERRED")
                publish.assert_not_called()
            self.assertEqual(cp, writer.checkpoints.latest)
        self.assertEqual(old, self.cache.read_bytes())
        self.assertFalse(list(self.root.glob("replay-snapshot.json.*.tmp")))
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            self.assertEqual(cp, writer.checkpoints.latest)
            append_room(writer, 8)
            writer.create_checkpoint()
            self.assertEqual(writer.snapshot_maintenance, "REBUILT")
            self.assertEqual(json.loads(self.cache.read_bytes())["sequence"], cp["event_count"])
