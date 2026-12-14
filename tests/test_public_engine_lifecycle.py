"""Close must retire one generation without invalidating detached results."""
from contextlib import closing
import gc
import os
from unittest.mock import patch
import unittest
import weakref

from ingestion.projection_restore import open_canonical, measure_restore
from runtime.engine import EngineError, JournalEngine, StateMismatchError
from runtime.journal import JournalError
from runtime.state import CanonicalState
from runtime.writer_lock import WriterAlreadyActiveError
from test_public_storage import append_room
import test_public_replay_snapshot as existing


class PublicEngineLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = existing.PublicReplaySnapshotTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root

    def retired(self, engine):
        self.assertFalse(engine._writer_lock.held)
        self.assertFalse(engine._opened)
        self.assertFalse(engine._write_mode)
        self.assertIsNone(engine.state)
        self.assertIsNone(engine.canonical_revision())
        self.assertIsNone(engine.last_event)
        self.assertEqual(engine.journal.events, [])
        self.assertEqual(engine.checkpoints.all_checkpoints, [])
        self.assertFalse(engine._open_stats)
        self.assertIsNone(engine._commitment_base)
        self.assertIsNone(engine._snapshot_sequence)
        self.assertFalse(engine._maintain_snapshot)
        self.assertFalse(engine.partial_tail_detected)
        with self.assertRaises(EngineError):
            engine.create_checkpoint()

    def test_closed_engines_do_not_retain_prior_generations(self):
        engines, refs = [], []
        for i in range(16):
            engine = JournalEngine(self.root)
            engines.append(engine)
            open_canonical(engine, read_only=bool(i % 2))
            refs.extend(weakref.ref(obj) for obj in
                        (engine.state, engine.journal, engine.checkpoints, engine._schema_gate))
            engine.close()
            engine.close()
        gc.collect()
        self.assertEqual(len(engines), 16)
        self.assertEqual(sum(ref() is not None for ref in refs), 0)
        for engine in engines:
            self.retired(engine)

    @unittest.skipUnless(os.name == "nt", "Windows process handle accounting")
    def test_closed_engines_do_not_retain_one_handle_per_instance(self):
        import ctypes

        def handles():
            gc.collect()
            count = ctypes.c_ulong()
            self.assertTrue(ctypes.windll.kernel32.GetProcessHandleCount(
                ctypes.c_void_p(-1), ctypes.byref(count)))
            return count.value

        with closing(JournalEngine(self.root)) as warmup:
            warmup.open(read_only=True)
        baseline = handles()
        engines = [JournalEngine(self.root) for _ in range(32)]
        for engine in engines:
            with closing(engine):
                engine.open(read_only=True)
        # Allow a few process-wide handles, but never one per closed wrapper.
        self.assertLessEqual(handles() - baseline, 4)

    def test_close_preserves_exported_state_index_and_events(self):
        with closing(JournalEngine(self.root)) as engine:
            stats = open_canonical(engine)
            state, index, events = engine.state, engine.checkpoints, engine.journal.events
            cp = index.latest
        self.retired(engine)
        self.assertEqual(cp["event_count"], stats["events"])
        self.assertEqual(state.aggregate_digest(), cp["state_digest"])
        self.assertEqual(index.get_by_digest(cp["checkpoint_digest"]), cp)
        self.assertEqual(events[-1]["event_id"], cp["last_event_id"])
        with closing(engine):
            open_canonical(engine)
            append_room(engine, 7)
            latest = engine.create_checkpoint()
            self.assertEqual(latest["previous_checkpoint_digest"], cp["checkpoint_digest"])
            self.assertEqual(index.latest, cp)
            self.assertEqual(state.entity_count(), 6)
            self.assertEqual(len(events), cp["event_count"])

    def test_all_open_paths_refuse_active_writer_before_changing_state(self):
        for root in (self.root, self.fixture.source):
            with self.subTest(root=root), closing(JournalEngine(root)) as writer:
                open_canonical(writer)
                prior = (writer.state, writer.journal, writer.checkpoints, writer._commitment_base)
                for read_only in (True, False):
                    for method in (writer.open,
                                   lambda **args: open_canonical(writer, **args),
                                   lambda **args: open_canonical(writer, enabled=False, **args)):
                        with self.assertRaises(EngineError):
                            method(read_only=read_only)
                        self.assertEqual((writer.state, writer.journal, writer.checkpoints,
                                          writer._commitment_base), prior)
                        self.assertTrue(writer._write_mode and writer._writer_lock.held)
                with closing(JournalEngine(root)) as other:
                    with self.assertRaises(WriterAlreadyActiveError):
                        other.open()
                append_room(writer, 7)
                writer.create_checkpoint()

    def test_nested_open_during_acquisition_cannot_steal_the_session(self):
        with closing(JournalEngine(self.root)) as engine:
            prepare = engine._writer_lock._ensure_nonempty
            def during_acquire(fd):
                prepare(fd)
                with closing(JournalEngine(self.root)) as independent:
                    independent.open(read_only=True)
                    self.assertEqual(independent.state.entity_count(), 6)
                with self.assertRaises(EngineError):
                    open_canonical(engine, read_only=True)
                with self.assertRaises(EngineError):
                    engine.open()
                with self.assertRaises(EngineError):
                    engine.close()
            with patch.object(engine._writer_lock, "_ensure_nonempty", side_effect=during_acquire):
                engine.open()
            self.assertTrue(engine._writer_lock.held and engine._write_mode)
            self.assertEqual(engine.state.aggregate_digest(), self.fixture.proof["state_digest"])

    def test_unlock_failure_retires_session_and_allows_another_writer(self):
        with closing(JournalEngine(self.root)) as engine:
            open_canonical(engine)
            with patch.object(engine._writer_lock, "_platform_unlock", side_effect=OSError("unlock")):
                with self.assertRaises(OSError):
                    engine.close()
            self.retired(engine)
            with closing(JournalEngine(self.root)) as other:
                open_canonical(other)
                engine.close()
                self.assertTrue(other._writer_lock.held)

    def test_rejected_scan_cannot_hide_old_checkpoint_or_bad_journal(self):
        self.fixture.path.write_bytes(b"{}")
        with closing(JournalEngine(self.root)) as engine:
            open_canonical(engine, read_only=True)
            old = weakref.ref(engine.state)
            with patch("runtime.checkpoint.CheckpointStore._save_head", side_effect=AssertionError("head write")):
                segment = self.fixture.files[0]
                original = segment.read_bytes()
                try:
                    segment.write_bytes(original.replace(b"Storage test", b"Changed test", 1))
                    with self.assertRaises(JournalError):
                        open_canonical(engine, read_only=True)
                finally:
                    segment.write_bytes(original)
            self.retired(engine)
            self.assertIsNone(old())

    def test_failed_refresh_forgets_stale_state_and_reopens(self):
        for root, journal in ((self.root, self.fixture.files[0]),
                              (self.fixture.source, self.fixture.source / "events.jsonl")):
            for adapter in (False, True):
                with self.subTest(adapter=adapter, root=root), closing(JournalEngine(root)) as engine:
                    def read():
                        if adapter:
                            return open_canonical(engine, read_only=True)
                        return engine.open(read_only=True)
                    read()
                    state = weakref.ref(engine.state)
                    data = journal.read_bytes()
                    try:
                        journal.write_bytes(data.replace(b"Storage test", b"Changed test", 1))
                        with self.assertRaises(JournalError):
                            read()
                    finally:
                        journal.write_bytes(data)
                    self.retired(engine)
                    self.assertIsNone(state())
                    self.assertEqual(read()["events"], self.fixture.proof["event_count"])

    def test_bad_or_absent_cache_falls_back_with_one_verified_scan(self):
        for reason in ("SNAPSHOT_INVALID", "SNAPSHOT_MISSING"):
            if reason == "SNAPSHOT_INVALID":
                self.fixture.path.write_bytes(b"{}")
            else:
                self.fixture.path.unlink()
            with self.subTest(reason=reason), closing(JournalEngine(self.root)) as reader, \
                    patch.object(reader.journal, "load", wraps=reader.journal.load) as scan, \
                    patch.object(reader.checkpoints, "load", wraps=reader.checkpoints.load) as cps, \
                    measure_restore() as metrics:
                opened = open_canonical(reader, read_only=True)
                self.assertEqual(metrics[0]["fallback_reason"], reason)
                self.assertEqual(metrics[0]["replay_executed"], opened["events"])
                self.assertEqual(reader.state.aggregate_digest(), self.fixture.proof["state_digest"])
                scan.assert_called_once()
                cps.assert_called_once()
                self.assertTrue(scan.call_args.kwargs["read_only"])
                self.assertTrue(cps.call_args.kwargs["read_only"])
                self.assertFalse(reader._maintain_snapshot)
                self.assertFalse(reader._writer_lock.held)

    def test_refresh_after_observing_checkpoint_publication_preserves_continuity(self):
        # The writer publishes a checkpoint between the first verified scan
        # and the read-only retry. Retiring a failed open must not lose the witness.
        for root in (self.root, self.fixture.source):
            with self.subTest(root=root), closing(JournalEngine(root)) as writer, \
                    closing(JournalEngine(root)) as reader:
                writer.open()
                append_room(writer, 7)
                observed = []
                load = reader.checkpoints.load
                def interleave(*args, **kwargs):
                    prior = load(*args, **kwargs)
                    if not observed:
                        observed.append(writer.create_checkpoint())
                    return prior
                with patch.object(reader.checkpoints, "load", side_effect=interleave), measure_restore() as metrics:
                    open_canonical(reader, read_only=True)
                self.assertEqual(len(metrics), 2)
                self.assertEqual(metrics[0]["path"], "FAIL_CLOSED")
                self.assertEqual(reader.checkpoints.latest, observed[0])
                self.assertEqual(reader.state.aggregate_digest(), observed[0]["state_digest"])
                self.assertTrue(writer._writer_lock.held)

    def test_failed_checkpoint_validation_drops_all_unverified_bytes(self):
        with closing(JournalEngine(self.root)) as writer:
            writer.open()
            append_room(writer, 7)
        for adapter in (False, True):
            with self.subTest(adapter=adapter), closing(JournalEngine(self.root)) as reader:
                with self.assertRaises(StateMismatchError):
                    if adapter:
                        open_canonical(reader, read_only=True)
                    else:
                        reader.open(read_only=True)
                self.retired(reader)

    def test_replay_cannot_certify_drift_with_its_own_cached_digest(self):
        tip = self.fixture.append_tail()
        apply = CanonicalState.apply_event
        cached = []
        def drift(state, kind, payload):
            apply(state, kind, payload)
            state._entities[payload["entity_id"]][1]["title"] = "injected drift"
            cached.append(state.aggregate_digest())
        with closing(JournalEngine(self.root)) as reader:
            with patch.object(CanonicalState, "apply_event", drift):
                with self.assertRaisesRegex(StateMismatchError, "CHECKPOINT_FINAL_STATE_MISMATCH"):
                    open_canonical(reader, read_only=True)
            self.assertEqual(cached, [tip["state_digest"]])
            self.retired(reader)
            open_canonical(reader, read_only=True)
            self.assertEqual(reader.state.aggregate_digest(), tip["state_digest"])

    def test_lock_metadata_failure_releases_every_writer_entry(self):
        for root in (self.root, self.fixture.source):
            for mode in ("direct", "canonical", "enabled"):
                with self.subTest(root=root, mode=mode), closing(JournalEngine(root)) as engine:
                    with patch.object(engine._writer_lock, "_write_meta", side_effect=OSError("metadata")):
                        with self.assertRaisesRegex(OSError, "metadata"):
                            if mode == "direct":
                                engine.open()
                            else:
                                open_canonical(engine, enabled=mode == "enabled")
                    self.retired(engine)
                    with closing(JournalEngine(root)) as other:
                        other.open()
                        self.assertTrue(other._writer_lock.held)

    def test_uncertain_checkpoint_sync_is_not_forgotten_on_close(self):
        with closing(JournalEngine(self.root)) as engine:
            open_canonical(engine)
            append_room(engine, 7)
            from runtime import checkpoint as cp
            save = cp._atomic_write
            def uncertain(path, data):
                save(path, data)
                raise OSError("failure after record publication")
            with patch.object(cp, "_atomic_write", side_effect=uncertain):
                with self.assertRaises(OSError):
                    engine.create_checkpoint()
            self.assertTrue(engine.checkpoints._record_write_uncertain)
            engine.close()
            self.retired(engine)
            open_canonical(engine)
            previous = engine.checkpoints.latest
            with patch.object(cp, "sync_directory", side_effect=OSError("retry required")):
                with self.assertRaises(OSError):
                    engine.create_checkpoint()
            self.assertTrue(engine.checkpoints._record_write_uncertain)
            self.assertEqual(engine.create_checkpoint()["previous_checkpoint_digest"],
                             previous["checkpoint_digest"])

    def test_reopen_uses_original_schema_directory(self):
        engine = JournalEngine(self.root)
        with closing(engine):
            open_canonical(engine, read_only=True)
            original = engine._schema_gate.schema_dir
        with patch.dict(os.environ, {"EMH_RESOURCE_ROOT": str(self.root / "unknown")}), closing(engine):
            open_canonical(engine, read_only=True)
            self.assertEqual(original, engine._schema_gate.schema_dir)
            self.assertEqual(engine.state.entity_count(), 6)
