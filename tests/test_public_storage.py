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
from runtime import journal as journal_module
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

    def test_stream_decoder_preserves_legacy_lines_and_offsets(self):
        normal = '{"text":"记忆"}\n'.encode("utf-8")
        with patch.object(journal_module.json, "loads", side_effect=AssertionError("generic parser")):
            self.assertEqual(JournalStore._scan_bytes(normal), ([{"text": "记忆"}], len(normal), None))
        # Bytes accepted by the existing byte decoder include a leading BOM,
        # unusual outer whitespace and an unterminated final object.
        lines = [normal, b'\xef\xbb\xbf{"bom":true}\n', b' \t\r\n',
                 b'{"v":1}\v\f\n', b'{"v":2}\r\n', b'{"v":3}']
        raw = b"".join(lines)
        expected = [json.loads(line.strip()) for line in lines if line.strip()]
        self.assertEqual(JournalStore._scan_bytes(raw, 17), (expected, 17 + len(raw), None))
        tail = b'{"incomplete":}\n'
        end = 17 + len(raw) + 1
        self.assertEqual(JournalStore._scan_bytes(raw + b"\n" + tail + normal, 17),
                         (expected, end, (end, tail)))

    def test_scan_reuses_field_names_without_sharing_mutable_values(self):
        line = '{"record":{"原文😀":[1],"record":null,"record":2}}\n'.encode()
        rows, end, partial = JournalStore._scan_bytes(line * 2)
        self.assertEqual((rows, end, partial), ([json.loads(line)] * 2, 2 * len(line), None))
        self.assertIs(next(iter(rows[0])), next(iter(rows[1])))
        self.assertIs(next(iter(rows[0]["record"])), next(iter(rows[1]["record"])))
        rows[0]["record"]["原文😀"].append(3)
        self.assertEqual(rows[1], json.loads(line))

    def test_scan_key_pool_is_bounded_and_local(self):
        keys = ["long_" * 256] + ["extension_%04d" % i for i in range(300)]
        block = b"".join(('{"%s":true}\n' % k).encode() for k in keys)
        rows, end, partial = JournalStore._scan_bytes(block * 2)
        names = [next(iter(row)) for row in rows]
        self.assertEqual((names, end, partial), (keys * 2, 2 * len(block), None))
        shared = sum(a is b for a, b in zip(names, names[len(keys):]))
        self.assertGreater(shared, 0)
        self.assertLessEqual(shared, 256)
        self.assertIsNot(names[0], names[len(keys)])
        again, _, _ = JournalStore._scan_bytes(block)
        self.assertIsNot(names[1], next(iter(again[1])))

    def test_duplicate_sequence_and_gap_after_verified_prefix(self):
        head = self.root / "journal_head.json"
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            first, second = [append_room(writer, n) for n in (1, 2)]
            prefix_head = head.read_bytes()
            third = append_room(writer, 3)
        path = self.root / "events.jsonl"
        prefix = b"".join(path.read_bytes().splitlines(keepends=True)[:2])
        path.write_bytes(prefix)
        with self.assertRaises(journal_module.CorruptionError):
            JournalStore(self.root).load(read_only=True)
        self.assertEqual(path.read_bytes(), prefix)
        head.write_bytes(prefix_head)
        with patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MIN_BYTES", 1):
            self.assertEqual(JournalStore(self.root).load(read_only=True)[0], [first, second])
            for number, error in ((1, journal_module.RejectedError), (2, journal_module.RejectedError),
                                  (4, journal_module.CorruptionError)):
                event = dict(third, sequence_number=number)
                del event["event_digest"]
                event["event_digest"] = journal_module.jcs_sha256_hex(event)
                with self.subTest(sequence=number):
                    with self.assertRaises(error):
                        JournalStore.validate_chain([first, second, event])
                    raw = prefix + json.dumps(event).encode() + b"\n"
                    path.write_bytes(raw)
                    with self.assertRaises(error):
                        JournalStore(self.root).load(read_only=True)
                    self.assertEqual(path.read_bytes(), raw)
            self.assertNotIn("seen_seqs", journal_module._JOURNAL_PREFIX_CACHE[os.path.abspath(path)])

    def test_streamed_segment_crosses_cache_limit_and_verifies_all_records(self):
        path = self.root / "events.jsonl"
        key = os.path.abspath(path)
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            first = append_room(writer)
            bound = path.stat().st_size
            with patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MIN_BYTES", 1), \
                    patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", bound):
                self.assertEqual(JournalStore(self.root).load(read_only=True)[0], [first])
                cached = journal_module._JOURNAL_PREFIX_CACHE[key]
                second = append_room(writer, 2)
                checkpoint = writer.create_checkpoint()
                with patch.object(JournalStore, "_scan_bytes", side_effect=AssertionError("whole file")), \
                        patch.object(journal_module, "_copy_decoded_json", side_effect=AssertionError("copy")):
                    with closing(JournalEngine(self.root)) as reader:
                        reader.open(read_only=True)
                        self.assertEqual(reader.journal.events, [first, second])
                        self.assertEqual(reader.state.aggregate_digest(), checkpoint["state_digest"])
                self.assertNotIn(key, journal_module._JOURNAL_PREFIX_CACHE)
                # A slow cache publisher that saw the old length cannot repopulate it.
                journal_module._publish_verified_prefix(key, None, cached)
                self.assertNotIn(key, journal_module._JOURNAL_PREFIX_CACHE)
        raw = path.read_bytes()
        damaged = raw.replace(b"Storage test", b"storage test", 1)
        self.assertNotEqual(raw, damaged)
        path.write_bytes(damaged)
        with patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", 1), \
                self.assertRaises(journal_module.CorruptionError):
            JournalStore(self.root).load(read_only=True)

    def test_streamed_segment_preserves_offsets_and_tail_policy(self):
        path = self.root / "events.jsonl"
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            first = append_room(writer)
            second = append_room(writer, 2)
        (self.root / "journal_head.json").unlink()
        one, two = path.read_bytes().splitlines()
        complete = b" \n" + one + b"\r\n\t \r\n" + two
        tail = complete + b"\n \n"
        with patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", 1):
            for raw in (complete, tail, tail + b'{"missing":'):
                with self.subTest(last_bytes=raw[-8:]):
                    path.write_bytes(raw)
                    streamed = JournalStore(self.root).load(2, read_only=True)
                    with patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", len(raw)):
                        self.assertEqual(streamed, JournalStore(self.root).load(2, read_only=True))
                    self.assertEqual(streamed[0], [first, second])
                    self.assertEqual(streamed[1]["byte_offset"], min(len(raw), len(tail)))
                    self.assertEqual(bool(streamed[2].get("partial_detected")), len(raw) > len(tail))
                    self.assertEqual(path.read_bytes(), raw)
            with self.assertRaises(journal_module.CorruptionError):
                JournalStore(self.root).load(3)
            self.assertEqual(path.read_bytes(), tail + b'{"missing":')
            self.assertFalse((self.root / "journal_head.json").exists())
            self.assertTrue(JournalStore(self.root).load(2)[2]["partial_recovered"])
            self.assertEqual(path.read_bytes(), tail)

    def test_append_after_complete_unterminated_event_survives_reopen(self):
        for limit in (1, 65536):
            for checkpoint in (False, True):
                root = self.root / f"append-{limit}-{checkpoint}"
                with self.subTest(limit=limit, checkpoint=checkpoint), \
                        patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", limit):
                    with closing(JournalEngine(root)) as writer:
                        writer.open()
                        first = append_room(writer)
                        if checkpoint:
                            writer.create_checkpoint()
                    path = root / "events.jsonl"
                    original = path.read_bytes()
                    self.assertTrue(original.endswith(b"\n"))
                    path.write_bytes(original[:-1])
                    with closing(JournalEngine(root)) as writer:
                        writer.open()
                        self.assertEqual(path.read_bytes(), original[:-1])
                        second = append_room(writer, 2)
                        if checkpoint:
                            writer.create_checkpoint()
                    with closing(JournalEngine(root)) as reader:
                        reader.open()
                        self.assertEqual(reader.journal.events, [first, second])
                        self.assertEqual(reader.head["byte_offset"], path.stat().st_size)
                    self.assertTrue(path.read_bytes().startswith(original))

    def test_segment_read_uses_open_handle_size_and_rejects_early_eof(self):
        from types import SimpleNamespace
        path = self.root / "events.jsonl"
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            first = append_room(writer)
            size = path.stat().st_size
            append_room(writer, 2)
        raw = path.read_bytes()
        (self.root / "journal_head.json").unlink()
        for limit in (1, 2 * len(raw)):
            with self.subTest(limit=limit), \
                    patch.object(journal_module, "_JOURNAL_PREFIX_CACHE_MAX_BYTES", limit):
                with patch.object(journal_module.os, "fstat", return_value=SimpleNamespace(st_size=size)):
                    self.assertEqual(JournalStore(self.root).load(read_only=True)[0], [first])
                for truncated in (raw, raw[:-8], raw + b'{"missing":' + b"\n"):
                    path.write_bytes(truncated)
                    with patch.object(journal_module.os, "fstat",
                                      return_value=SimpleNamespace(st_size=len(truncated) + 1)):
                        with self.assertRaises(journal_module.CorruptionError):
                            JournalStore(self.root).load()
                    self.assertEqual(path.read_bytes(), truncated)
                    self.assertFalse((self.root / "journal_head.json").exists())
                path.write_bytes(raw)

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
        self.assertEqual(load_receipt(self.root, envelope["ingestion_id"])["journal"]["event_ids"],
                         final_ids)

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
        self.assertEqual(load_receipt(self.root, envelope["ingestion_id"])["journal"]["event_ids"],
                         report["journal_effects"]["new_event_ids"])

    def test_retry_and_replay_keep_original_commit_evidence(self):
        pipe, env = self.ingestion_fixture()
        key = env["ingestion_id"]
        self.assertEqual(pipe.approve(env, claim_text="storage test")["status"], "COMMITTED_CHECKPOINTED")
        original = load_receipt(self.root, key)
        events = (self.root / "events.jsonl").read_bytes()
        seq = original["audit"]["attempt_seq"]
        for replay in (lambda: pipe.retry(key), lambda: pipe.approve(env, claim_text="storage test")):
            self.assertEqual(replay()["status"], "IDEMPOTENT_REPLAY")
            seq += 1
            receipt = load_receipt(self.root, key)
            self.assertEqual(receipt["status"], "COMMITTED_CHECKPOINTED")
            for field in ("checkpoint", "journal", "envelope", "evidence", "approval"):
                self.assertEqual(receipt[field], original[field])
            self.assertEqual(receipt["audit"]["attempt_status"], "IDEMPOTENT_REPLAY")
            self.assertEqual(receipt["audit"]["attempt_seq"], seq)
            self.assertEqual((self.root / "events.jsonl").read_bytes(), events)
        self.assertEqual(receipt["audit"]["attempt_history"][-1]["status"], "IDEMPOTENT_REPLAY")

    def test_segmented_retry_after_automatic_proof_preserves_business_ids(self):
        from runtime.replay_snapshot import write_snapshot
        from runtime.segments import create_layout, journal_files

        pipeline, envelope = self.ingestion_fixture()
        raw = (self.root / "events.jsonl").rename(self.root / "legacy")
        create_layout(self.root, raw, 4096)
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            writer.publish_state_commitment()
            writer.create_checkpoint()
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            write_snapshot(reader)
        with patch("runtime.engine.SNAPSHOT_INTERVAL", 2), patch.object(
                checkpoint_module.CheckpointStore, "create", side_effect=OSError("checkpoint failed")):
            report = pipeline.approve(envelope, claim_text="segmented storage")
        self.assertEqual(report["status"], "COMMITTED_UNCHECKPOINTED")
        events = JournalStore(self.root).load(read_only=True)[0]
        self.assertEqual(events[-1]["event_type"], "STATE_COMMITMENT")
        ids = [event["event_id"] for event in events[2:-1]]
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids, report["journal_effects"]["new_event_ids"])
        before = [p.read_bytes() for p in journal_files(self.root)]
        retry = IngestionPipeline(self.root)
        resumed = retry.retry(envelope["ingestion_id"])
        self.assertEqual(resumed["status"], "COMMITTED_CHECKPOINTED")
        self.assertEqual(resumed["journal_effects"]["events_appended"], 0)
        self.assertEqual([p.read_bytes() for p in journal_files(self.root)], before)
        receipt = load_receipt(self.root, envelope["ingestion_id"])
        self.assertEqual(receipt["journal"]["event_ids"], ids)
        self.assertEqual(retry.registry.get(envelope["ingestion_id"])["committed_event_ids"], ids)
        with closing(JournalEngine(self.root)) as reader:
            reader.open(read_only=True)
            self.assertEqual(reader.checkpoints.latest["event_schema_version"], "0.2")
            self.assertEqual(reader.canonical_revision(), resumed["checkpoint"]["canonical_revision"])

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
