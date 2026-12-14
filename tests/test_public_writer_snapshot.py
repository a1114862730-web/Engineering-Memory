"""Verified segmented writer opens, ownership and continuity after a cold reopen."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from ingestion.projection_restore import open_canonical, measure_restore
from runtime.engine import CheckpointMismatchError, EngineError, JournalEngine, StateMismatchError
from runtime.jcs import jcs_sha256_hex
from runtime.journal import JournalError
from runtime.state import CanonicalState
from runtime.writer_lock import WriterAlreadyActiveError

import test_public_replay_snapshot as replay
from test_public_storage import append_room


class PublicWriterSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = replay.PublicReplaySnapshotTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        self.path = fixture.path

    def assert_exclusive(self, writer):
        self.assertTrue(writer._writer_lock.held)
        with closing(JournalEngine(self.root)) as other:
            with self.assertRaises(WriterAlreadyActiveError):
                open_canonical(other)
            self.assertFalse(other._writer_lock.held)
        self.assertTrue(writer._writer_lock.held)

    def test_verified_writers_do_not_replay_or_reserialize_the_prefix(self):
        initial = self.path.read_bytes()
        doc = json.loads(initial)
        for enabled in (None, True):
            with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
                with patch.object(CanonicalState, "apply_event", side_effect=AssertionError("replay")), \
                        patch("runtime.state_commitment.snapshot", side_effect=AssertionError("serialize")):
                    open_canonical(writer, enabled=enabled)
                self.assertEqual(metrics[-1]["path"], "DIRECT_RESTORE")
                self.assertEqual(metrics[-1]["replay_executed"], 0)
                self.assertEqual(writer._commitment_base, (doc["sequence"], doc["state_json"]))
                self.assertTrue(writer._maintain_snapshot)
                self.assertFalse(writer._state_commitment_on_checkpoint)
                self.assertIsNone(writer.state._replay_digests)
                self.assert_exclusive(writer)
                self.assertEqual(writer.checkpoints.latest, self.fixture.proof)
        self.assertEqual(initial, self.path.read_bytes())

    def test_incremental_writer_commits_and_reopens_with_the_same_state(self):
        previous = self.fixture.append_tail()
        with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
            with patch.object(CanonicalState, "apply_event", autospec=True,
                              side_effect=CanonicalState.apply_event) as apply:
                open_canonical(writer)
            self.assertEqual([call.args[1] for call in apply.call_args_list], ["ENTITY_CREATED"])
            self.assertEqual(metrics[-1]["path"], "RESTORE_PLUS_TAIL")
            self.assertEqual(writer.checkpoints.latest, previous)
            self.assertIsNone(writer.state._replay_digests)
            self.assert_exclusive(writer)
            append_room(writer, 8)
            cp = writer.create_checkpoint()
            self.assertEqual(cp["previous_checkpoint_digest"], previous["checkpoint_digest"])
            self.assertEqual(cp["event_count"], previous["event_count"] + 1)
            events = writer.journal.events
        for enabled in (None, False):
            with closing(JournalEngine(self.root)) as fresh:
                open_canonical(fresh, read_only=True, enabled=enabled)
                self.assertEqual(fresh.journal.events, events)
                self.assertEqual(fresh.checkpoints.latest, cp)
                self.assertEqual(fresh.state.aggregate_digest(), cp["state_digest"])
                self.assertFalse(fresh._maintain_snapshot)

    def test_cache_rejection_replays_under_uninterrupted_writer_ownership(self):
        previous = self.fixture.append_tail()
        self.path.unlink()
        for reason in ("SNAPSHOT_MISSING", "SNAPSHOT_INVALID"):
            if reason == "SNAPSHOT_INVALID":
                self.path.write_bytes(b"{}")
            with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
                lock = writer._writer_lock
                with patch.object(lock, "acquire", wraps=lock.acquire) as acquire, \
                        patch.object(lock, "release", wraps=lock.release) as release, \
                        patch("ingestion.projection_restore._restore", side_effect=AssertionError("SQLite")):
                    open_canonical(writer)
                    acquire.assert_called_once()
                    release.assert_not_called()
                self.assertEqual(metrics[-1]["path"], "FULL_REPLAY")
                self.assertEqual(metrics[-1]["fallback_reason"], reason)
                self.assertEqual(metrics[-1]["replay_executed"], previous["event_count"])
                self.assertEqual(writer.state.aggregate_digest(), previous["state_digest"])
                self.assertEqual(writer._open_stats["events"], previous["event_count"])
                self.assertTrue(writer._maintain_snapshot)
                self.assertFalse(writer._state_commitment_on_checkpoint)
                self.assertIsNone(getattr(writer, "_commitment_base", None))
                self.assert_exclusive(writer)
        self.assertEqual(self.path.read_bytes(), b"{}")

    def test_open_failure_releases_lock_and_does_not_enable_maintenance(self):
        first = self.fixture.files[0]
        initial = first.read_bytes()
        first.write_bytes(initial.replace(b"Storage test", b"Changed test", 1))
        with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
            with self.assertRaises(JournalError):
                open_canonical(writer)
            self.assertFalse(writer._writer_lock.held)
            self.assertFalse(writer._maintain_snapshot)
            self.assertEqual(metrics[-1]["path"], "FAIL_CLOSED")
        first.write_bytes(initial)
        with closing(JournalEngine(self.root)) as fresh:
            open_canonical(fresh)
            self.assert_exclusive(fresh)

    def test_uncheckpointed_proof_does_not_authorize_a_writer(self):
        # Proofs do not change the aggregate. A state digest alone cannot tell
        # whether the previous checkpoint actually covers this extra event.
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            append_room(writer, 7)
            cp = writer.create_checkpoint()
            proof = writer.publish_state_commitment()
            self.assertEqual(cp["state_digest"], proof["payload"]["state_digest"])
        for enabled in (None, False):
            with closing(JournalEngine(self.root)) as fresh:
                with self.assertRaises(CheckpointMismatchError):
                    open_canonical(fresh, enabled=enabled)
                self.assertFalse(fresh._writer_lock.held)
                self.assertFalse(fresh._maintain_snapshot)

    def test_same_engine_never_inherits_the_previous_proof_or_failed_state(self):
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            self.assertEqual(writer._snapshot_sequence, self.fixture.proof["event_count"])
            writer.close()
            self.path.unlink()
            open_canonical(writer)
            self.assertIsNone(writer._snapshot_sequence)
            self.assertIsNone(writer._commitment_base)
            writer.close()
            self.fixture.files[0].unlink()
            with self.assertRaises(JournalError):
                open_canonical(writer)
            self.assertFalse(writer._writer_lock.held)
            self.assertFalse(writer._opened)
            self.assertIsNone(writer.state)

    def test_lock_metadata_failure_cannot_leak_ownership(self):
        with closing(JournalEngine(self.root)) as writer:
            with patch.object(writer._writer_lock, "_write_meta", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    open_canonical(writer)
            self.assertFalse(writer._writer_lock.held)
            open_canonical(writer)
            self.assert_exclusive(writer)

    def test_recomputed_checkpoint_chain_must_match_each_recorded_event(self):
        tip = self.fixture.append_tail()
        parent = dict(self.fixture.proof)
        parent["last_event_id"] = tip["last_event_id"]
        for cp in (parent, tip):
            del cp["checkpoint_digest"]
            cp["checkpoint_digest"] = jcs_sha256_hex(cp)
            path = self.root / "checkpoints" / ("checkpoint-" + cp["checkpoint_id"] + ".json")
            path.write_text(json.dumps(cp), encoding="utf-8")
            if cp is parent:
                tip["previous_checkpoint_digest"] = parent["checkpoint_digest"]
        with closing(JournalEngine(self.root)) as writer:
            with self.assertRaises(CheckpointMismatchError):
                open_canonical(writer)
            self.assertFalse(writer._writer_lock.held)

    def test_mismatched_tip_cannot_accept_a_verified_prefix(self):
        cp = self.fixture.append_tail()
        path = next(self.root.rglob("checkpoint-" + cp["checkpoint_id"] + ".json"))
        cp["state_digest"] = self.fixture.proof["state_digest"]
        del cp["checkpoint_digest"]
        cp["checkpoint_digest"] = jcs_sha256_hex(cp)
        path.write_text(json.dumps(cp), encoding="utf-8")
        with closing(JournalEngine(self.root)) as writer:
            with self.assertRaises(StateMismatchError):
                open_canonical(writer)
            self.assertFalse(writer._writer_lock.held)
            self.assertFalse(writer._maintain_snapshot)
            self.assertIsNone(getattr(writer, "_commitment_base", None))

    def test_writer_still_repairs_advisory_heads_and_cleans_its_temporaries(self):
        heads = self.root / "checkpoint_head.json", self.root / "journal_head.json"
        for path in heads:
            path.unlink()
        temp = next((self.root / "checkpoints").glob("checkpoint-*.json"))
        temp = temp.with_name(temp.name + ".tmp-1234")
        temp.write_bytes(b"partial")
        with closing(JournalEngine(self.root)) as reader:
            open_canonical(reader, read_only=True)
            self.assertTrue(temp.exists())
            self.assertTrue(all(not path.exists() for path in heads))
        with closing(JournalEngine(self.root)) as writer:
            open_canonical(writer)
            self.assertFalse(temp.exists())
            self.assertEqual(json.loads(heads[0].read_bytes())["checkpoint_digest"],
                             self.fixture.proof["checkpoint_digest"])
            self.assertEqual(json.loads(heads[1].read_bytes()), writer.head)
            with self.assertRaises(EngineError):
                open_canonical(writer, read_only=True)
            self.assert_exclusive(writer)
