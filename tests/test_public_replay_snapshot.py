"""Proof-bound replay snapshots on disposable, real segmented journals."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ingestion.projection_restore import measure_restore, open_canonical, restore_mode
from runtime.engine import EngineError, JournalEngine, StateMismatchError
from runtime.jcs import jcs_sha256_hex
from runtime.journal import JournalError
from runtime.replay_snapshot import (SNAPSHOT_FILENAME, SnapshotRejected,
                                     rebuild_snapshot, write_snapshot)
from runtime.segments import create_layout
from runtime.state import CanonicalState, entity_digest_of
from test_public_storage import append_room


class PublicReplaySnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "single"
        self.root = Path(temp.name) / "segmented"
        self.path = self.root / SNAPSHOT_FILENAME
        with closing(JournalEngine(self.source)) as writer:
            writer.open()
            for n in range(1, 7):
                append_room(writer, n, project_id="project:demo")
            writer.publish_state_commitment()
            self.proof = writer.create_checkpoint()
        shutil.copytree(self.source, self.root, ignore=shutil.ignore_patterns("events.jsonl"))
        self.files = create_layout(self.root, self.source / "events.jsonl", 4096)
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            write_snapshot(reader)

    def read(self, **kwargs):
        with closing(JournalEngine(self.root)) as reader, measure_restore() as metrics:
            stats = open_canonical(reader, read_only=True, **kwargs)
            self.assertEqual(stats["events"], len(reader.journal.events))
            self.assertIsNone(reader.state._replay_digests)
            self.assertEqual(reader.state.aggregate_digest(),
                             reader.checkpoints.latest["state_digest"])
            return metrics[-1]

    def append_tail(self, proof=False):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            append_room(writer, 7)
            if proof:
                writer.publish_state_commitment()
            return writer.create_checkpoint()

    def test_direct_restore_and_actual_tail_only(self):
        with patch.object(CanonicalState, "apply_event", side_effect=AssertionError("replay")):
            direct = self.read()
        self.assertEqual(direct["restore_source"], "REPLAY_SNAPSHOT")
        self.assertEqual(direct["path"], "DIRECT_RESTORE")
        self.assertEqual(direct["replay_executed"], 0)
        self.assertEqual(direct["identity"]["project_ids"], ["project:demo"])
        self.assertEqual(len(direct["identity"]["room_ids"]), 6)
        cp = self.append_tail(proof=True)
        with patch.object(CanonicalState, "apply_event", autospec=True,
                          side_effect=CanonicalState.apply_event) as apply:
            result = self.read()
        self.assertEqual([call.args[1] for call in apply.call_args_list],
                         ["ENTITY_CREATED", "STATE_COMMITMENT"])
        self.assertEqual(result["path"], "RESTORE_PLUS_TAIL")
        self.assertEqual(result["identity"]["checkpoint_id"], self.proof["checkpoint_id"])
        self.assertEqual(result["checkpoint_id"], cp["checkpoint_id"])
        self.assertEqual(result["canonical_revision"], "journal:" + cp["checkpoint_digest"])
        self.assertEqual(result["tail_events"], 2)
        self.assertEqual(result["replay_executed"], 2)

    def test_writer_and_explicit_full_replay_and_legacy_default(self):
        with restore_mode(True):
            self.assertEqual(self.read(enabled=False)["path"], "FULL_REPLAY")
            with closing(JournalEngine(self.root)) as writer, measure_restore() as metrics:
                open_canonical(writer, enabled=False)
                self.assertEqual(metrics[-1]["path"], "FULL_REPLAY")
                self.assertFalse(writer._maintain_snapshot)
                with self.assertRaises(EngineError):
                    write_snapshot(writer)
        shutil.copyfile(self.path, self.source / SNAPSHOT_FILENAME)
        with closing(JournalEngine(self.source)) as legacy, measure_restore() as metrics:
            open_canonical(legacy, read_only=True)
            self.assertEqual(metrics[-1]["path"], "FULL_REPLAY")
        with closing(JournalEngine(self.root)) as reader:
            open_canonical(reader, read_only=True)
            with self.assertRaises(EngineError):
                write_snapshot(reader)
            with self.assertRaises(EngineError):
                rebuild_snapshot(reader)

    def test_missing_or_invalid_snapshot_never_uses_sqlite_or_rewrites_file(self):
        original = self.path.read_text(encoding="utf-8")
        doc = json.loads(original)
        raw = doc["state_json"]
        with patch("ingestion.projection_restore._restore", side_effect=AssertionError("SQLite")):
            self.path.unlink()
            self.assertEqual(self.read(enabled=True)["fallback_reason"], "SNAPSHOT_MISSING")
            self.assertFalse(self.path.exists())
            for invalid in (
                    "{", "[" * 2000 + "]" * 2000, '{"sequence":7,' + original[1:],
                    json.dumps(dict(doc, checkpoint_digest="0" * 64)),
                    json.dumps(dict(doc, sequence=True)), json.dumps(dict(doc, sequence=8)),
                    json.dumps(dict(doc, state_json='{"entity":[{},null]}')),
                    json.dumps(dict(doc, state_json="[" * 2000 + "]" * 2000)),
                    json.dumps(dict(doc, state_json=raw.replace("Storage test", "tampered"))),
                    json.dumps(dict(doc, state_json=raw.replace(
                        '"title":', '"title":"ignored duplicate","title":', 1)))):
                with self.subTest(invalid=invalid[:60]):
                    self.path.write_text(invalid, encoding="utf-8")
                    result = self.read(enabled=True)
                    self.assertEqual(result["path"], "FULL_REPLAY")
                    self.assertEqual(result["fallback_reason"], "SNAPSHOT_INVALID")
                    self.assertEqual(result["replay_executed"], 7)
                    self.assertEqual(self.path.read_text(encoding="utf-8"), invalid)

    def test_cache_cannot_hide_corrupt_journal_prefix(self):
        self.assertGreater(len(self.files), 1)
        first = self.files[0]
        first.write_bytes(first.read_bytes().replace(b"Storage test", b"Changed test", 1))
        with self.assertRaises(JournalError):
            self.read()

    def test_recomputed_entity_digest_still_requires_matching_journal_proof(self):
        doc = json.loads(self.path.read_bytes())
        entities = json.loads(doc["state_json"])
        room = next(iter(entities.values()))[1]
        room["title"] = "tampered"
        room["entity_digest"] = entity_digest_of(room).hex()
        doc["state_json"] = json.dumps(entities)
        self.path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.read()["fallback_reason"], "SNAPSHOT_INVALID")

    def test_oversized_cache_rejected_before_opening_contents(self):
        original = self.path.read_bytes()
        self.path.write_bytes(original + b" " * 100000)
        self.assertEqual(self.read()["fallback_reason"], "SNAPSHOT_INVALID")

    def test_closed_writer_cannot_publish_appends_as_independent_replay(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            append_room(writer, 7)
            writer.publish_state_commitment()
            writer.create_checkpoint()
        with self.assertRaises(EngineError):
            write_snapshot(writer)

    def test_tail_must_match_actual_final_checkpoint_state(self):
        cp = self.append_tail()
        path = next(self.root.rglob("checkpoint-" + cp["checkpoint_id"] + ".json"))
        cp["state_digest"] = self.proof["state_digest"]
        del cp["checkpoint_digest"]
        cp["checkpoint_digest"] = jcs_sha256_hex(cp)
        path.write_text(json.dumps(cp), encoding="utf-8")
        with self.assertRaises(StateMismatchError):
            self.read()

    def test_rebuild_from_nearest_proven_ancestor_without_old_snapshot(self):
        old = self.path.read_bytes()
        self.append_tail()
        self.path.unlink()
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            with self.assertRaises(EngineError):
                write_snapshot(reader)
            self.assertTrue(rebuild_snapshot(reader))
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(self.read()["replay_executed"], 1)

    def test_no_proof_is_not_a_snapshot(self):
        root = self.root.parent / "ordinary"
        with closing(JournalEngine(root)) as writer:
            writer.open()
            append_room(writer)
            writer.create_checkpoint()
        with closing(JournalEngine(root)) as reader:
            reader.open(read_only=True)
            self.assertFalse(rebuild_snapshot(reader))
            with self.assertRaises(EngineError):
                write_snapshot(reader)
        self.assertFalse((root / SNAPSHOT_FILENAME).exists())

    def test_atomic_replace_failure_keeps_previous_file(self):
        previous = self.path.read_bytes()
        self.append_tail(proof=True)
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            with patch("runtime.replay_snapshot.replace_synced_file", side_effect=OSError):
                with self.assertRaises(OSError):
                    write_snapshot(reader)
        self.assertEqual(previous, self.path.read_bytes())
        self.assertFalse(list(self.root.glob(SNAPSHOT_FILENAME + ".*.tmp")))

    def test_linked_snapshot_cannot_be_used_or_replaced(self):
        target = self.root.parent / "linked"
        os.link(self.path, target)
        self.assertEqual(self.read()["fallback_reason"], "SNAPSHOT_INVALID")
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            with self.assertRaises(SnapshotRejected):
                write_snapshot(reader)
        self.assertTrue(self.path.samefile(target))
