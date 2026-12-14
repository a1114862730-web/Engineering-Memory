"""A segmented receipt can prove its room is still current without restoring state."""
from contextlib import closing
from contextvars import copy_context
import os
import unittest
from unittest.mock import patch

from ingestion import pipeline
from ingestion.envelope import build_envelope
from ingestion.projection_restore import open_canonical
from runtime.engine import JournalEngine
from runtime.journal import JournalError, JournalStore
from ingestion.receipt import load_receipt
import test_public_storage as storage
from runtime.sqlite_projection import SQLiteProjection
import test_public_replay_snapshot as replay


class AdmissionCostTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = replay.PublicReplaySnapshotTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.db = pipeline.IngestionPipeline(fixture.root)
        self.room = "ROOM-" + "1".zfill(26)
        self.env = build_envelope(b"read", "fixture://read", "TEST_RESULT",
                                  self.room, "INGESTOR", "local-file-adapter-v1", "1", "read.txt")

    def bind(self, root=None):
        with closing(JournalEngine(root or self.fixture.root)) as reader:
            open_canonical(reader, read_only=True)
            pipeline._bind_admission(reader, self.room)
            reader.state._entities[self.room][1].clear()

    def prepare(self):
        return self.db._prepare(self.env, claim_text="read")

    def test_binding_never_materializes_the_journal(self):
        with pipeline._receipt_admission(), closing(JournalEngine(self.fixture.root)) as reader:
            open_canonical(reader, read_only=True)
            def fail_whole_read(_):
                raise AssertionError("room binding expanded the event stream")

            with patch.object(JournalStore, "events", property(fail_whole_read)):
                pipeline._bind_admission(reader, self.room)
                self.assertIsNotNone(pipeline._current_room(self.fixture.root, self.room))

    def test_mismatched_head_digest_cannot_supply_an_admission(self):
        with pipeline._receipt_admission(), closing(JournalEngine(self.fixture.root)) as reader:
            open_canonical(reader, read_only=True)
            with patch.dict(reader.journal._head, last_event_digest="0" * 64):
                pipeline._bind_admission(reader, self.room)
                self.assertIsNone(pipeline._current_room(self.fixture.root, self.room))

    def test_each_check_revalidates_segments_but_avoids_restoring_state(self):
        with pipeline._receipt_admission():
            self.bind()
            with patch.object(self.db, "_readonly_engine", side_effect=AssertionError("reopen")):
                self.prepare()["room"].clear()
                self.assertEqual(self.prepare()["room"]["status"], "ACTIVE")

    def test_dry_run_and_approve_still_open_and_lock_the_real_writer(self):
        with closing(JournalEngine(self.fixture.root)) as reader, closing(
                SQLiteProjection(self.fixture.root)) as db:
            open_canonical(reader, read_only=True)
            db.rebuild(reader.journal.events, reader.checkpoints.latest)
        lock_states = []
        append = JournalEngine.append_event

        def checked_append(engine, **kwargs):
            lock_states.append(engine._writer_lock.held)
            return append(engine, **kwargs)

        with pipeline._receipt_admission():
            self.bind()
            with patch.object(pipeline, "open_canonical", wraps=open_canonical) as opens, \
                    patch.object(JournalEngine, "append_event", checked_append):
                dry = self.db.dry_run(self.env, claim_text="read")
                self.assertEqual(dry["status"], "NOT_COMMITTED")
                self.assertEqual(opens.call_count, 0)
                committed = self.db.approve(self.env, claim_text="read")
                self.assertEqual(committed["status"], "COMMITTED_CHECKPOINTED")
                self.assertEqual(opens.call_count, 1)
                self.assertEqual(lock_states, [True, True])

    def test_room_closed_after_approval_is_rejected_under_writer_lock(self):
        start = self.db._open_write_engine

        def concurrent_close():
            with closing(JournalEngine(self.fixture.root)) as other:
                open_canonical(other)
                other.append_event(
                    event_id="EVT-" + "77".zfill(26), event_type="ENTITY_LIFECYCLE_UPDATED",
                    producer="INGESTOR", payload={"entity_type": "ROOM", "entity_id": self.room,
                                                  "changes": {"status": "CLOSED"}})
                other.create_checkpoint()
            return start()

        with pipeline._receipt_admission():
            self.bind()
            with patch.object(self.db, "_open_write_engine", side_effect=concurrent_close):
                report = self.db.approve(self.env, claim_text="read")
            self.assertEqual(report["status"], "ROOM_ADMISSION_DENIED")
        with closing(JournalEngine(self.fixture.root)) as writer:
            open_canonical(writer)
            self.assertEqual(len(writer.journal.events), self.fixture.proof["event_count"] + 1)
            self.assertEqual(writer.state.get(self.room)[1]["status"], "CLOSED")

    def test_project_with_global_scope_and_retries_recheck_before_new_events(self):
        for mode in ("fresh", "dry", "partial"):
            with self.subTest(mode=mode):
                case = storage.PublicStorageTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                original = JournalEngine.append_event

                def global_scope(engine, **kwargs):
                    kwargs["payload"]["entity"]["authority_scope"] = "GLOBAL"
                    return original(engine, **kwargs)

                with patch.object(JournalEngine, "append_event", global_scope):
                    db, env = case.ingestion_fixture()
                key = env["ingestion_id"]
                if mode == "partial":
                    save = JournalStore._save_head

                    def fail_after_head(store, head):
                        save(store, head)
                        raise OSError("after one event")

                    with patch.object(JournalStore, "_save_head", fail_after_head):
                        self.assertEqual(db.approve(env, claim_text="audit")["status"], "PARTIALLY_COMMITTED")
                elif mode == "dry":
                    self.assertEqual(db.dry_run(env, claim_text="audit")["status"], "NOT_COMMITTED")
                receipt, entry = load_receipt(case.root, key), db.registry.get(key)
                start = db._open_write_engine

                def close_before_lock():
                    with closing(JournalEngine(case.root)) as other:
                        open_canonical(other)
                        other.append_event(
                            event_id="EVT-" + "77".zfill(26), event_type="ENTITY_LIFECYCLE_UPDATED",
                            producer="INGESTOR", payload={"entity_type": "ROOM", "entity_id": self.room,
                                                        "changes": {"status": "CLOSED"}})
                        other.create_checkpoint()
                    return start()

                with patch.object(db, "_open_write_engine", side_effect=close_before_lock):
                    if mode == "fresh":
                        self.assertEqual(db.approve(env, claim_text="audit")["status"], "ROOM_ADMISSION_DENIED")
                    else:
                        with self.assertRaisesRegex(pipeline.PipelineError, "ROOM_ADMISSION_DENIED"):
                            db.retry(key)
                        self.assertEqual(load_receipt(case.root, key), receipt)
                        self.assertEqual(db.registry.get(key), entry)
                with closing(JournalEngine(case.root)) as reader:
                    open_canonical(reader)
                    self.assertEqual(len(reader.journal.events), 3 if mode == "partial" else 2)

    def test_new_checkpoint_between_scan_and_use_invalidates_witness(self):
        with pipeline._receipt_admission():
            self.bind()
            load = pipeline.SegmentedJournal.load

            def advance(*args, **kwargs):
                loaded = load(*args, **kwargs)
                with patch.object(pipeline.SegmentedJournal, "load", load):
                    self.fixture.append_tail()
                return loaded

            with patch.object(pipeline.SegmentedJournal, "load", side_effect=advance):
                self.assertIsNone(pipeline._current_room(self.fixture.root, self.room))

    def test_concurrent_append_requires_new_validation(self):
        with pipeline._receipt_admission():
            self.bind()
            self.fixture.append_tail()
            with patch.object(self.db, "_readonly_engine", wraps=self.db._readonly_engine) as fresh:
                self.assertEqual(self.prepare()["room"]["status"], "ACTIVE")
                fresh.assert_called_once()

    def test_same_length_stamp_preserving_edit_cannot_keep_old_admission(self):
        with pipeline._receipt_admission():
            self.bind()
            self.assertEqual(self.prepare()["room"]["status"], "ACTIVE")
            path = self.fixture.files[0]
            st = path.stat()
            raw = path.read_bytes()
            changed = raw.replace(b"Storage test", b"Storage edit", 1)
            self.assertNotEqual(changed, raw)
            self.assertEqual(len(changed), len(raw))
            path.write_bytes(changed)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            with self.assertRaises(JournalError):
                self.prepare()

    def test_no_reuse_outside_scope_or_across_workspaces(self):
        with pipeline._receipt_admission():
            self.bind()
            copied = copy_context()
            self.assertIsNone(pipeline._current_room(self.fixture.source, self.room))
            self.assertIsNone(pipeline._current_room(self.fixture.root, "another"))
            with pipeline._receipt_admission():
                self.assertIsNone(pipeline._current_room(self.fixture.root, self.room))
        self.assertIsNone(copied.run(pipeline._current_room, self.fixture.root, self.room))

    def test_single_file_does_not_qualify(self):
        with pipeline._receipt_admission():
            self.bind(self.fixture.source)
            self.assertIsNone(pipeline._current_room(self.fixture.source, self.room))
