"""Speculative work can never replace an authoritative byte read."""
import hashlib
import json
import os
import threading
import unittest
from unittest.mock import patch

from runtime import journal, segments, replay_snapshot as disk, state_commitment as proof
from runtime.jcs import canonical_json, jcs_sha256_hex
import test_public_resident_journal as fixtures
import test_public_snapshot16 as snapshot


class ActiveCandidate(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ResidentJournalTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(journal, "_segment_index", ()))
        self.enterContext(patch.object(segments, "_COLD_MIN_BYTES", 1))
        self.enterContext(patch.object(segments, "_ACTIVE_MIN_BYTES", 1, create=True))
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1))
        self.paths = segments.journal_files(self.f.main)
        self.path = self.paths[-1]
        self.raw = self.path.read_bytes()

    def test_final_read_still_uses_active_handle_and_chain(self):
        calls = []
        check = journal._cold_check
        owner = threading.get_ident()

        def observe(raw, digest, **kwargs):
            result = check(raw, digest, **kwargs)
            if raw == self.raw:
                calls.append((threading.get_ident() != owner, result is not None))
            return result

        with patch.object(journal, "_cold_check", observe), patch.object(
                journal._ReplayEvents, "_decode_batch", side_effect=AssertionError("parent decode")):
            store = self.f.load(self.f.main)
        self.assertEqual(calls, [(True, True)])
        self.assertEqual(store.events, self.f.events)
        self.assertEqual(len(store._segments.scanned_sealed), len(self.paths) - 1)
        self.assertEqual(store._segments.active.digest(), hashlib.sha256(self.raw).digest())
        store._segments.verify_sealed_segments()

    def test_equal_size_restored_time_edit_after_probe_rejected(self):
        check = journal._cold_check
        edits = []

        def race(raw, digest, **kwargs):
            result = check(raw, digest, **kwargs)
            if raw == self.raw:
                info = self.path.stat()
                changed = raw.replace(b"xxx", b"xyx", 1)
                self.assertNotEqual(raw, changed)
                self.path.write_bytes(changed)
                os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))
                edits.append(self.path.stat().st_size)
            return result

        with patch.object(journal, "_cold_check", race), self.assertRaises(journal.CorruptionError):
            self.f.load(self.f.main)
        self.assertEqual(edits, [len(self.raw)])
        self.assertEqual(journal._segment_index, ())

    def test_no_final_lf_preserves_append_separator(self):
        root = self.f.layout("no-newline", self.f.events, suffix=b"")
        store = self.f.load(root)
        self.assertEqual(store.events, self.f.events)
        self.assertEqual(store._segments.separator, b"\n")
        store._segments.append(b"\n")
        self.assertEqual(self.f.load(root).events, self.f.events)

    def test_wrong_result_rechecks_tail(self):
        check = journal._cold_check
        probes = []

        def stale(raw, digest, **kwargs):
            if raw == self.raw:
                probes.append(len(raw))
                return check(self.paths[0].read_bytes(), hashlib.sha256(
                    self.paths[0].read_bytes()).digest(), **kwargs)
            return check(raw, digest, **kwargs)

        with patch.object(journal, "_cold_check", stale), patch.object(
                journal._ReplayEvents, "_decode_batch", wraps=journal._ReplayEvents._decode_batch) as decode:
            self.assertEqual(self.f.load(self.f.main).events, self.f.events)
            self.assertEqual(probes, [len(self.raw)])
            self.assertEqual([call.args[0] for call in decode.call_args_list], [self.raw])

    def test_early_short_read_growth_and_missing_lf_decline_before_dispatch(self):
        def fail(*args):
            self.fail("attempted a check on an unstable or incomplete tail")
        self.assertIsNone(segments._active_candidate(self.path, len(self.raw) + 1, fail))
        self.assertIsNone(segments._active_candidate(self.path, self.raw.index(b"\n") + 1, fail))
        self.path.write_bytes(self.raw[:-1])
        self.assertIsNone(segments._active_candidate(self.path, len(self.raw) - 1, fail))

    def test_partial_tail_cannot_use_an_intact_prefix(self):
        root = self.f.layout("partial", self.f.events, suffix=b'\n{"sequence_number":')
        with self.assertRaises(journal.CorruptionError):
            self.f.load(root)
        self.assertEqual(journal._segment_index, ())

    def test_unavailable_executor_uses_streaming_path(self):
        with patch.object(segments, "ThreadPoolExecutor", side_effect=RuntimeError("no threads")):
            self.assertEqual(self.f.load(self.f.main).events, self.f.events)

    def test_failed_active_future_does_not_hide_fresh_read_errors(self):
        with patch.object(segments, "_active_candidate", side_effect=RuntimeError("worker")) as task:
            self.assertEqual(self.f.load(self.f.main).events, self.f.events)
            journal._segment_index = ()
            with patch.object(segments, "_ordinary_reader", side_effect=OSError("read failed")):
                with self.assertRaisesRegex(journal.CorruptionError, "read failed"):
                    self.f.load(self.f.main)
            self.assertEqual(task.call_count, 2)

    def test_active_probe_skips_warm_and_undersize_input(self):
        with patch.object(segments, "_active_candidate", wraps=segments._active_candidate) as task:
            for _ in range(2):
                self.assertEqual(self.f.load(self.f.main).events, self.f.events)
            task.assert_called_once()
            journal._segment_index = ()
            with patch.object(segments, "_ACTIVE_MIN_BYTES", len(self.raw) + 1):
                self.assertEqual(self.f.load(self.f.main).events, self.f.events)
            task.assert_called_once()

    def test_request_digest_from_a_and_valid_reply_from_b_never_mix(self):
        # Same layout, predecessor and offset. Only the last event changes.
        lines = self.raw.splitlines(keepends=True)
        last = json.loads(lines[-1])
        last["event_id"] = "EVT-" + "7" * 26
        del last["event_digest"]
        last["event_digest"] = jcs_sha256_hex(last)
        other = b"".join(lines[:-1]) + canonical_json(last).encode() + b"\n"
        self.assertEqual(len(other), len(self.raw))
        request = journal._request
        mixed = []

        def splice(workers, code, data):
            if data != self.raw:
                return request(workers, code, data)
            reply = request(workers, code, other)
            self.assertEqual(reply[:32], hashlib.sha256(other).digest())
            mixed.append(True)
            return hashlib.sha256(data).digest() + reply[32:]

        with patch.object(journal, "_request", splice):
            store = self.f.load(self.f.main)
        self.assertEqual(mixed, [True])
        self.assertEqual(store.events, self.f.events)
        self.assertTrue(store.has_event(self.f.events[-1]["event_id"]))
        self.assertFalse(store.has_event(last["event_id"]))
        self.assertEqual(self.f.load(self.f.main)._by_id, store._by_id)


class SnapshotKey(unittest.TestCase):
    def setUp(self):
        self.f = snapshot.SnapshotPieces()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(proof, "_INDEX_MIN_BYTES", 1))
        self.raw = self.f.raw.encode("ascii", "backslashreplace").decode("ascii")

    def prepare(self, raw):
        doc = proof._Document(len(raw.encode()), b"x"*32, "0"*64, 2, raw)
        with patch.object(disk, "_read", return_value=doc):
            return disk._prepare_index(None, len(raw))

    def test_ascii_key_covers_whole_text_and_avoids_second_encoding(self):
        raw = self.raw
        expected = proof._snapshot_key(raw)
        with patch.object(proof, "_snapshot_key", side_effect=AssertionError("second pass")):
            key, prepared = self.prepare(raw)
        self.assertEqual(key, expected)
        self.assertEqual(prepared.rows, proof._index_rows(raw, False))

    def test_unicode_and_declined_piece_keep_reference_key(self):
        for raw in (self.f.raw, self.raw):
            with self.subTest(ascii=raw.isascii()), patch.object(disk, "_piece_count", return_value=0):
                key, prepared = self.prepare(raw)
                self.assertEqual(key, proof._snapshot_key(raw))
                self.assertEqual(prepared.rows, proof._index_rows(raw, False))

    def test_same_length_change_rejected_despite_new_fingerprint(self):
        changed = self.raw.replace('"counter":0', '"counter":1', 1)
        with self.assertRaisesRegex(ValueError, "DIGEST_INVALID"):
            self.prepare(changed)

    def test_unavailable_hash_task_repeats_only_fingerprint(self):
        submit = disk.ThreadPoolExecutor.submit
        digest = proof._snapshot_key(self.raw)
        for launch in (True, False):
            def scarce(pool, fn, *args):
                if fn is hashlib.sha256:
                    if launch:
                        raise MemoryError("hash task unavailable")
                    def fn(*args):
                        raise MemoryError("hash failed")
                return submit(pool, fn, *args)

            with self.subTest(launch=launch), patch.object(disk.ThreadPoolExecutor, "submit", scarce), \
                    patch.object(proof, "_index_rows", wraps=proof._index_rows) as build:
                key, prepared = self.prepare(self.raw)
                self.assertEqual(key, digest)
                self.assertEqual(len(prepared.rows), 18)
                self.assertEqual(build.call_count, 1)

    def test_non_ascii_byte_budget_stops_before_indexing(self):
        text = self.f.raw
        self.assertGreater(len(text.encode("utf-8")), len(text))
        with patch.object(proof, "_INDEX_MAX_BYTES", len(text)), \
                patch.object(disk, "_prepare_rows", side_effect=AssertionError("oversize")):
            self.assertIsNone(self.prepare(text))

    def test_cleanup_failure_discards_speculative_key(self):
        close = journal._ScanWorkers.__exit__

        def fail(group, *args):
            close(group, *args)
            raise RuntimeError("pool exit")

        with patch.object(journal._ScanWorkers, "__exit__", fail), \
                patch.object(proof, "_snapshot_key", wraps=proof._snapshot_key) as serial:
            key, prepared = self.prepare(self.raw)
            serial.assert_called_once_with(self.raw)
            self.assertEqual(key, proof._snapshot_key(self.raw))
            self.assertEqual(prepared.rows, proof._index_rows(self.raw, False))
