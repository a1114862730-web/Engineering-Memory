"""Checkpoint-bound maintenance without changing receipt identities."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from ingestion.projection_restore import measure_restore, open_canonical
from runtime.engine import JournalEngine
from runtime.segments import journal_files
from test_public_storage import append_room
import test_public_replay_snapshot as existing


class SnapshotMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = existing.PublicReplaySnapshotTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.cache = self.fixture.path

    def history(self):
        return b"".join(p.read_bytes() for p in journal_files(self.root))

    def check_state(self, expected, path, replayed):
        with closing(JournalEngine(self.root)) as baseline:
            baseline.open(read_only=True)
            self.assertEqual(baseline.checkpoints.latest, expected)
            self.assertEqual(baseline.state.aggregate_digest(), expected["state_digest"])
        result = self.fixture.read()
        self.assertEqual(result["path"], path)
        self.assertEqual(result["replay_executed"], replayed)
        self.assertEqual(result["canonical_revision"], "journal:" + expected["checkpoint_digest"])

    def test_128_events_across_reopen_then_only_one_new_proof(self):
        initial = self.cache.read_bytes()
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            for i in range(7, 134):
                append_room(writer, i)
            previous = writer.create_checkpoint()
            self.assertEqual(self.cache.read_bytes(), initial)
        prefix = self.history()
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            event = append_room(writer, 134)
            cp = writer.create_checkpoint()
            self.assertEqual(cp["event_count"], previous["event_count"] + 2)
            self.assertEqual(cp["previous_checkpoint_digest"], previous["checkpoint_digest"])
            self.assertEqual(writer.last_event["event_type"], "STATE_COMMITMENT")
            self.assertEqual(writer.last_event["previous_event_digest"], event["event_digest"])
            self.assertEqual(writer.last_event["payload"]["state_digest"], cp["state_digest"])
            self.assertEqual(json.loads(self.cache.read_bytes())["sequence"], cp["event_count"])
        self.assertTrue(self.history().startswith(prefix))
        self.check_state(cp, "DIRECT_RESTORE", 0)
        before = self.cache.read_bytes()
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            append_room(writer, 135)
            end = writer.create_checkpoint()
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertEqual(end["event_count"], cp["event_count"] + 1)
        self.check_state(end, "RESTORE_PLUS_TAIL", 1)

    def test_independent_proof_uses_actual_sequence_and_encodes_once(self):
        with closing(JournalEngine(self.root)) as writer, patch("runtime.engine.SNAPSHOT_INTERVAL", 1):
            open_canonical(writer)
            append_room(writer, 7)
            with patch("runtime.replay_snapshot.snapshot", side_effect=AssertionError("encoded twice")):
                cp = writer.create_checkpoint()
            self.assertEqual(writer._commitment_base[0], cp["event_count"])
            self.assertEqual(writer._commitment_base[1], json.loads(self.cache.read_bytes())["state_json"])
        self.check_state(cp, "DIRECT_RESTORE", 0)

    def test_interrupted_cache_replace_preserves_durable_checkpoint_and_retries(self):
        old = self.cache.read_bytes()
        with patch("runtime.engine.SNAPSHOT_INTERVAL", 2):
            with closing(JournalEngine(self.root)) as writer:
                open_canonical(writer)
                append_room(writer, 7)
                append_room(writer, 8)
                with patch("runtime.replay_snapshot.replace_synced_file",
                           side_effect=OSError("cache unavailable")) as replace:
                    cp = writer.create_checkpoint()
                replace.assert_called_once()
                self.assertEqual(writer.snapshot_maintenance, "DEFERRED")
            self.assertEqual(self.cache.read_bytes(), old)
            self.check_state(cp, "RESTORE_PLUS_TAIL", 3)
            with closing(JournalEngine(self.root)) as writer:
                open_canonical(writer)
                append_room(writer, 9)
                updated = writer.create_checkpoint()
                self.assertEqual(writer.snapshot_maintenance, "REBUILT")
            self.assertEqual(updated["event_count"], cp["event_count"] + 1)
            self.assertEqual(json.loads(self.cache.read_bytes())["sequence"], cp["event_count"])
            self.check_state(updated, "RESTORE_PLUS_TAIL", 1)

    def test_no_cache_publication_if_checkpoint_fails(self):
        original = self.cache.read_bytes()
        with closing(JournalEngine(self.root)) as writer, patch("runtime.engine.SNAPSHOT_INTERVAL", 1):
            open_canonical(writer)
            append_room(writer, 7)
            with patch.object(writer.checkpoints, "create", side_effect=OSError("simulated CP error")):
                with self.assertRaises(OSError):
                    writer.create_checkpoint()
            self.assertEqual(self.cache.read_bytes(), original)
            self.assertEqual(writer.checkpoints.latest, self.fixture.proof)
            self.assertEqual(writer.last_event["event_type"], "STATE_COMMITMENT")

    def test_missing_and_malformed_cache_rebuilt_after_business_write(self):
        for i, content in enumerate((None, b"bad JSON"), 7):
            if content is None:
                self.cache.unlink()
            else:
                self.cache.write_bytes(content)
            before = self.history()
            with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
                open_canonical(writer)
                self.assertEqual(metrics[-1]["path"], "FULL_REPLAY")
                self.assertEqual(self.history(), before)
                self.assertEqual(self.cache.read_bytes() if self.cache.exists() else None, content)
                append_room(writer, i)
                cp = writer.create_checkpoint()
                self.assertEqual(writer.last_event["event_type"], "ENTITY_CREATED")
            self.assertEqual(json.loads(self.cache.read_bytes())["sequence"], self.fixture.proof["event_count"])
            self.check_state(cp, "RESTORE_PLUS_TAIL", i - 6)

    def test_no_implicit_conversion_on_disabled_or_legacy_writer(self):
        for root, enabled in ((self.fixture.source, None), (self.root, False)):
            with closing(JournalEngine(root)) as writer, patch("runtime.engine.SNAPSHOT_INTERVAL", 1):
                open_canonical(writer, enabled=enabled)
                append_room(writer, 7)
                cp = writer.create_checkpoint()
                self.assertEqual(cp["event_count"], self.fixture.proof["event_count"] + 1)
                self.assertEqual(writer.last_event["event_type"], "ENTITY_CREATED")
