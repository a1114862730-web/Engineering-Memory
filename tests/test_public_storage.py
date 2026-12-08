"""Public regression tests for journal recovery and checkpoint publication."""
import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ingestion.envelope import build_envelope
from ingestion.pipeline import IngestionPipeline, PipelineError
from ingestion.receipt import load_receipt
from runtime import atomic_files, checkpoint as checkpoint_module
from runtime.checkpoint import CorruptionError
from runtime.engine import EngineError, JournalEngine, StateMismatchError
from runtime.journal import JournalStore
from runtime.sqlite_projection import SQLiteProjection
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock


def append_room(engine, number=1, project_id=None):
    ulid = "%026d" % number
    room = {
        "room_id": "ROOM-" + ulid,
        "room_type": "PROJECT",
        "title": "Storage test",
        "description": "Journal recovery fixture",
        "status": "ACTIVE",
        "created_at": "2026-01-01T00:00:00Z",
        "default_detail_search": True,
        "catalog_discoverable": True,
        "summary_readable": True,
        "sensitivity_class": "PUBLIC",
        "authority_scope": "ROOM",
        "schema_version": "0.1",
    }
    if project_id:
        room["project_id"] = project_id
    return engine.append_event(
        event_id="EVT-" + ulid, event_type="ENTITY_CREATED", producer="INGESTOR",
        recorded_at=room["created_at"],
        payload={"entity_type": "ROOM", "entity_id": room["room_id"], "entity": room},
    )


class PublicStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_writer_only_removes_its_checkpoint_temporaries(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            checkpoint = writer.create_checkpoint()
        directory = self.root / "checkpoints"
        prefix = "checkpoint-%s.json.tmp-" % checkpoint["checkpoint_id"]
        orphan = directory / (prefix + "123")
        unrelated = [directory / name for name in (
            "notes.tmp.txt", "checkpoint-foreign.json.tmp-123", prefix + "123.bak",
        )]
        for path in [orphan, *unrelated]:
            path.write_bytes(b"preserved bytes")

        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.checkpoints.latest, checkpoint)
            self.assertTrue(orphan.is_file())
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            self.assertEqual(writer.checkpoints.latest, checkpoint)
        self.assertFalse(orphan.exists())
        for path in unrelated:
            self.assertEqual(path.read_bytes(), b"preserved bytes")

    def test_json_with_tmp_in_name_is_still_validated(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
        candidate = self.root / "checkpoints" / "import.tmp.json"
        candidate.write_bytes(b"{")
        with closing(JournalEngine(self.root)) as writer:
            with self.assertRaises(CorruptionError):
                writer.open()
        self.assertEqual(candidate.read_bytes(), b"{")

    def test_checkpoint_replay_writer_lock_and_projection_rebuild(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            event = append_room(writer)
            checkpoint = writer.create_checkpoint()
            with closing(JournalEngine(self.root)) as second:
                with self.assertRaises(WriterAlreadyActiveError):
                    second.open()
            with closing(JournalEngine(self.root)) as reader:
                reader.open(read_only=True)
                self.assertEqual(reader.last_event, event)

        segment = self.root / "events.jsonl"
        original = segment.read_bytes()
        (self.root / "journal_head.json").unlink()
        (self.root / "checkpoint_head.json").unlink()
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.head["last_event_digest"], event["event_digest"])
            self.assertEqual(reader.canonical_revision(), "journal:" + checkpoint["checkpoint_digest"])
            self.assertFalse((self.root / "journal_head.json").exists())
            self.assertFalse((self.root / "checkpoint_head.json").exists())
            with closing(SQLiteProjection(self.root)) as projection:
                for _ in range(2):
                    projection.rebuild(reader.journal.events, reader.checkpoints.latest)
                    self.assertEqual(projection.state_digest(), checkpoint["state_digest"])
                    room_id = event["payload"]["entity_id"]
                    row = projection.get_entity(room_id)
                    self.assertEqual(json.loads(row["canonical_json"]), reader.state.get(room_id)[1])
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            self.assertEqual(writer.checkpoints.latest, checkpoint)
            self.assertEqual(json.loads((self.root / "journal_head.json").read_bytes()), writer.head)
            head = json.loads((self.root / "checkpoint_head.json").read_bytes())
            self.assertEqual(head["checkpoint_digest"], checkpoint["checkpoint_digest"])
        self.assertEqual(segment.read_bytes(), original)

    def test_first_segment_directory_sync_failure_leaves_no_event_to_replay(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            with patch("runtime.journal.sync_directory", side_effect=OSError(errno.EIO, "sync")):
                with self.assertRaises(OSError):
                    append_room(writer)
            self.assertEqual((self.root / "events.jsonl").read_bytes(), b"")
            writer.close()
            writer.open()
            event = append_room(writer)
            with patch("runtime.journal.sync_directory") as sync_directory:
                second = append_room(writer, 2)
                sync_directory.assert_not_called()
            self.assertEqual(event["sequence_number"], 1)
            self.assertEqual(second["previous_event_digest"], event["event_digest"])

    def test_new_state_is_visible_on_reopen_after_its_checkpoint(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            append_room(writer)
            first = writer.create_checkpoint()
            second_event = append_room(writer, 2)
            with closing(JournalEngine(self.root)) as reader:
                with self.assertRaises(StateMismatchError):
                    reader.open(read_only=True)
            second = writer.create_checkpoint()
            self.assertEqual(second["previous_checkpoint_digest"], first["checkpoint_digest"])
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.last_event, second_event)
            self.assertEqual(reader.state.aggregate_digest(), second["state_digest"])

    def test_first_checkpoint_persists_its_directory_before_its_record(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            with patch("runtime.checkpoint.sync_directory", side_effect=OSError(errno.EIO, "sync")):
                with self.assertRaises(OSError):
                    writer.create_checkpoint()
            self.assertIsNone(writer.checkpoints.latest)
            self.assertEqual(list((self.root / "checkpoints").iterdir()), [])
            self.assertIsNone(writer.create_checkpoint()["previous_checkpoint_digest"])

    def test_next_checkpoint_reloads_after_uncertain_record_publication(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            original = writer.create_checkpoint()
            write_file = checkpoint_module._atomic_write

            def fail_after_replace(path, data):
                write_file(path, data)
                raise OSError(errno.EIO, "sync after replace")

            with patch.object(checkpoint_module, "_atomic_write", side_effect=fail_after_replace):
                with self.assertRaises(OSError):
                    writer.create_checkpoint()
            following = writer.create_checkpoint()
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.checkpoints.latest, following)
            recovered = reader.checkpoints.get_by_digest(following["previous_checkpoint_digest"])
            self.assertEqual(recovered["previous_checkpoint_digest"], original["checkpoint_digest"])

    def test_uncertain_append_cannot_checkpoint_stale_state(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            save_head = writer.journal._save_head

            def fail_after_head(head):
                save_head(head)
                raise OSError(errno.EIO, "sync after head replace")

            with patch.object(writer.journal, "_save_head", side_effect=fail_after_head):
                with self.assertRaises(OSError):
                    append_room(writer)
            with self.assertRaises(EngineError):
                writer.create_checkpoint()
            with self.assertRaises(EngineError):
                append_room(writer, 2)
            with self.assertRaises(EngineError):
                writer.open(read_only=True)
            with closing(JournalEngine(self.root)) as competing:
                with self.assertRaises(WriterAlreadyActiveError):
                    competing.open()
            writer.close()
            with closing(JournalEngine(self.root)) as recovered:
                recovered.open()
                writer.close()
                with closing(JournalEngine(self.root)) as third:
                    with self.assertRaises(WriterAlreadyActiveError):
                        third.open()
                self.assertEqual(recovered.state.entity_count(), 1)
                self.assertEqual(recovered.create_checkpoint()["event_count"], 1)
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.state.entity_count(), 1)

    def test_rejected_payload_leaves_writer_usable(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            with self.assertRaises(ValueError):
                writer.append_event("bad-id", "ENTITY_CREATED", {}, "INGESTOR")
            event = append_room(writer)
            self.assertEqual(event["sequence_number"], 1)
            self.assertEqual(writer.create_checkpoint()["last_event_id"], event["event_id"])

    def ingestion_fixture(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            room = append_room(writer, project_id="project:storage")
            checkpoint = writer.create_checkpoint()
            with closing(SQLiteProjection(self.root)) as projection:
                projection.rebuild(writer.journal.events, checkpoint)
        return IngestionPipeline(self.root), build_envelope(
            b"storage regression passed", "file:///fixture.txt", "TEST_RESULT",
            room["payload"]["entity_id"], "INGESTOR", "local-file-adapter-v1", "0.1.0", "fixture.txt")

    def test_ingestion_counts_exact_durable_event_on_head_failure(self):
        pipeline, envelope = self.ingestion_fixture()
        save_head = JournalStore._save_head

        def fail_after_head(store, head):
            save_head(store, head)
            raise OSError(errno.EIO, "head replacement")

        with patch.object(JournalStore, "_save_head", fail_after_head):
            report = pipeline.approve(envelope, claim_text="storage test")
        events = JournalStore(self.root).load(read_only=True)[0]
        first = events[-1]["event_id"]
        self.assertEqual(report["status"], "PARTIALLY_COMMITTED")
        self.assertEqual(report["journal_effects"]["new_event_ids"], [first])
        resumed = IngestionPipeline(self.root).retry(envelope["ingestion_id"])
        self.assertEqual(resumed["status"], "COMMITTED_CHECKPOINTED")
        self.assertEqual(resumed["journal_effects"]["events_appended"], 1)
        final_ids = IngestionPipeline(self.root).registry.get(envelope["ingestion_id"])["committed_event_ids"]
        self.assertEqual(final_ids, [first, *resumed["journal_effects"]["new_event_ids"]])

    def test_final_durable_event_on_head_failure_resumes_without_new_events(self):
        pipeline, envelope = self.ingestion_fixture()
        save_head = JournalStore._save_head

        def fail_after_last_head(store, head):
            save_head(store, head)
            if head["last_event_sequence"] == 3:
                raise OSError(errno.EIO, "last head replacement")

        with patch.object(JournalStore, "_save_head", fail_after_last_head):
            report = pipeline.approve(envelope, claim_text="storage test")
        self.assertEqual(report["status"], "COMMITTED_UNCHECKPOINTED")
        self.assertEqual(report["journal_effects"]["events_appended"], 2)
        original = (self.root / "events.jsonl").read_bytes()
        resumed = IngestionPipeline(self.root).retry(envelope["ingestion_id"])
        self.assertEqual(resumed["status"], "COMMITTED_CHECKPOINTED")
        self.assertEqual(resumed["journal_effects"]["events_appended"], 0)
        self.assertEqual((self.root / "events.jsonl").read_bytes(), original)

    def test_failure_before_segment_write_remains_not_committed(self):
        pipeline, envelope = self.ingestion_fixture()
        original = (self.root / "events.jsonl").read_bytes()
        with patch.object(JournalStore, "append", side_effect=PermissionError(errno.EACCES, "open")):
            report = pipeline.approve(envelope, claim_text="storage test")
        self.assertEqual(report["status"], "NOT_COMMITTED")
        self.assertEqual(report["journal_effects"]["events_appended"], 0)
        self.assertEqual((self.root / "events.jsonl").read_bytes(), original)

    def test_unknown_segment_sync_blocks_retries_and_aliases(self):
        pipeline, envelope = self.ingestion_fixture()
        waiting = IngestionPipeline(self.root)
        other = build_envelope(b"another source", "file:///other.txt", "TEST_RESULT",
                               envelope["requested_room_id"], "INGESTOR", "local-file-adapter-v1",
                               "0.1.0", "other.txt")
        waiting.dry_run(other, claim_text="independent work")
        original_append = JournalStore.append
        record = pipeline.registry.record

        def record_while_locked(*args, **kwargs):
            with self.assertRaises(WriterAlreadyActiveError):
                WriterLock(self.root).acquire()
            return record(*args, **kwargs)

        def fail_segment_sync(store, event):
            with patch("runtime.journal.os.fsync", side_effect=OSError(errno.EIO, "segment sync")):
                return original_append(store, event)

        with patch.object(JournalStore, "append", fail_segment_sync), \
                patch.object(pipeline.registry, "record", record_while_locked):
            report = pipeline.approve(envelope, claim_text="storage test")
        physical = JournalStore(self.root).load(read_only=True)[0][-1]
        uncertain = report["journal_effects"]["uncertain_event_id"]
        self.assertEqual(physical["event_id"], uncertain)
        self.assertEqual(report["status"], "UNKNOWN_REQUIRES_RECONCILIATION")
        self.assertIsNone(report["journal_effects"]["events_appended"])
        receipt = load_receipt(self.root, envelope["ingestion_id"])
        self.assertEqual(receipt["journal"]["uncertain_event_id"], uncertain)
        self.assertIsNone(receipt["journal"]["events_appended"])
        baseline = (self.root / "events.jsonl").read_bytes()
        retry = IngestionPipeline(self.root)
        alias = dict(envelope, ingestion_id="ING-00000000000000000000000001")
        for result in (retry.retry(envelope["ingestion_id"]),
                       retry.approve(envelope, claim_text="storage test"),
                       retry.dry_run(alias, claim_text="storage test"),
                       waiting.approve(alias, claim_text="storage test")):
            self.assertEqual(result["status"], report["status"])
            self.assertEqual(result["unresolved_ingestion_id"], envelope["ingestion_id"])
            self.assertEqual(result["journal_effects"]["uncertain_event_id"], uncertain)
        self.assertEqual((self.root / "events.jsonl").read_bytes(), baseline)
        self.assertIsNone(retry.registry.get(alias["ingestion_id"]))
        checkpoint_before = (self.root / "checkpoint_head.json").read_bytes()
        with self.assertRaisesRegex(PipelineError, "unresolved"):
            waiting.retry(other["ingestion_id"])
        self.assertEqual((self.root / "checkpoint_head.json").read_bytes(), checkpoint_before)

    def run_child(self, code, envelope):
        return subprocess.run([sys.executable, "-B", "-c", code, str(self.root)],
                              input=json.dumps(envelope), capture_output=True, text=True, timeout=30)

    def test_process_exit_after_append_preserves_intent_and_binds_every_planned_id(self):
        pipeline, envelope = self.ingestion_fixture()
        pipeline.dry_run(envelope, claim_text="storage test")
        child = self.run_child("""
import json, os, sys
from ingestion.pipeline import IngestionPipeline
from runtime.journal import JournalStore
original = JournalStore.append
def stop_after_append(store, event):
    original(store, event)
    os._exit(57)
JournalStore.append = stop_after_append
IngestionPipeline(sys.argv[1]).approve(json.load(sys.stdin), claim_text="storage test")
""", envelope)
        self.assertEqual(child.returncode, 57, child.stderr)
        reopened = IngestionPipeline(self.root)
        entry = reopened.registry.get(envelope["ingestion_id"])
        receipt = load_receipt(self.root, envelope["ingestion_id"])
        self.assertEqual(entry["status"], "UNKNOWN_REQUIRES_RECONCILIATION")
        self.assertEqual(receipt["status"], entry["status"])
        pending = entry["pending_event_ids"]
        self.assertEqual(len(pending), 2)
        self.assertEqual(receipt["journal"]["pending_event_ids"], pending)
        self.assertEqual(JournalStore(self.root).load(read_only=True)[0][-1]["event_id"], pending[0])
        segment = (self.root / "events.jsonl").read_bytes()
        self.assertEqual(reopened.retry(envelope["ingestion_id"])["status"], entry["status"])
        self.assertEqual((self.root / "events.jsonl").read_bytes(), segment)

    def test_final_registry_failure_leaves_original_durable_intent(self):
        pipeline, envelope = self.ingestion_fixture()
        append = JournalStore.append
        record = pipeline.registry.record
        def fail_segment(store, event):
            with patch("runtime.journal.os.fsync", side_effect=OSError(errno.EIO, "segment")):
                return append(store, event)
        def fail_final(*args, **kwargs):
            if kwargs.get("resolves_pending_ids"):
                raise OSError(errno.EIO, "final registry")
            return record(*args, **kwargs)
        with patch.object(JournalStore, "append", fail_segment), \
                patch.object(pipeline.registry, "record", fail_final):
            with self.assertRaisesRegex(OSError, "final registry"):
                pipeline.approve(envelope, claim_text="storage test")
        reopened = IngestionPipeline(self.root)
        entry = reopened.registry.get(envelope["ingestion_id"])
        receipt = load_receipt(self.root, envelope["ingestion_id"])
        self.assertEqual(entry["status"], receipt["status"])
        self.assertIn(receipt["journal"]["uncertain_event_id"], entry["pending_event_ids"])
        alias = dict(envelope, ingestion_id="ING-00000000000000000000000002")
        self.assertEqual(reopened.approve(alias, claim_text="storage test")["status"],
                         "UNKNOWN_REQUIRES_RECONCILIATION")

    def test_intent_fsync_error_prevents_the_first_journal_append(self):
        pipeline, envelope = self.ingestion_fixture()
        registry = Path(pipeline.registry.path)
        segment = self.root / "events.jsonl"
        baseline = segment.read_bytes()
        fsync = os.fsync

        def refuse_registry_sync(fd):
            if registry.exists() and os.path.samestat(registry.stat(), os.fstat(fd)):
                raise OSError(errno.EIO, "intent sync")
            return fsync(fd)

        with patch("ingestion.registry.os.fsync", side_effect=refuse_registry_sync):
            with self.assertRaisesRegex(OSError, "intent sync"):
                pipeline.approve(envelope, claim_text="storage test")
        self.assertEqual(segment.read_bytes(), baseline)

    def test_stale_dry_run_cannot_overwrite_another_process_unknown_outcome(self):
        pipeline, envelope = self.ingestion_fixture()
        prepare = pipeline._prepare
        def prepared_before_failure(*args, **kwargs):
            result = prepare(*args, **kwargs)
            child = self.run_child("""
import errno, json, sys
from unittest.mock import patch
from ingestion.pipeline import IngestionPipeline
from runtime.journal import JournalStore
original = JournalStore.append
def fail(store, event):
    with patch("runtime.journal.os.fsync", side_effect=OSError(errno.EIO, "segment")):
        return original(store, event)
with patch.object(JournalStore, "append", fail):
    result = IngestionPipeline(sys.argv[1]).approve(json.load(sys.stdin), claim_text="storage test")
assert result["status"] == "UNKNOWN_REQUIRES_RECONCILIATION"
""", envelope)
            self.assertEqual(child.returncode, 0, child.stderr)
            return result
        with patch.object(pipeline, "_prepare", prepared_before_failure):
            report = pipeline.dry_run(envelope, claim_text="storage test")
        self.assertEqual(report["status"], "UNKNOWN_REQUIRES_RECONCILIATION")
        entry = IngestionPipeline(self.root).registry.get(envelope["ingestion_id"])
        self.assertEqual(entry["status"], report["status"])
        self.assertEqual(load_receipt(self.root, envelope["ingestion_id"])["status"], report["status"])

    @unittest.skipUnless(os.name == "posix", "POSIX directory file descriptors")
    def test_rename_precedes_directory_sync_and_io_errors_propagate(self):
        source, destination = self.root / "new", self.root / "head"
        source.write_bytes(b"new bytes")

        def check_directory(fd):
            self.assertTrue(os.path.samestat(os.fstat(fd), self.root.stat()))
            self.assertEqual(destination.read_bytes(), b"new bytes")
            self.assertFalse(source.exists())
            raise OSError(errno.EIO, "sync")

        with patch.object(atomic_files.os, "fsync", side_effect=check_directory):
            with self.assertRaises(OSError) as raised:
                atomic_files.replace_synced_file(source, destination)
        self.assertEqual(raised.exception.errno, errno.EIO)

    @unittest.skipUnless(os.name == "posix", "POSIX directory file descriptors")
    def test_filesystem_without_directory_sync_reports_unavailable(self):
        with patch.object(atomic_files.os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
            with closing(JournalEngine(self.root)) as engine:
                report = engine.durability_report()
            self.assertEqual(report["directory_fsync"], "NOT_AVAILABLE_ON_THIS_PLATFORM")
            self.assertEqual(report["power_loss_durability"], "BEST_EFFORT_NOT_PROVEN")
            source, destination = self.root / "new", self.root / "head"
            source.write_bytes(b"new bytes")
            atomic_files.replace_synced_file(source, destination)
            self.assertEqual(destination.read_bytes(), b"new bytes")
