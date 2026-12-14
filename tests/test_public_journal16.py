"""Worker lifetimes, framed IPC and ordered segment integrity."""
import hashlib
import io
import subprocess
import threading
import unittest
from unittest.mock import patch

from runtime import journal, segments
import test_public_resident_journal as fixtures


class JournalScanPool(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ResidentJournalTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(journal, "_segment_index", ()))
        self.enterContext(patch.object(segments, "_COLD_MIN_BYTES", 1))
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1))
        self.parts = [p.read_bytes() for p in segments.journal_files(self.f.main)]
        launch = subprocess.Popen
        self.children = []

        def track(*args, **kwargs):
            child = launch(*args, **kwargs)
            self.children.append(child)
            return child

        self.enterContext(patch.object(subprocess, "Popen", track))

    def assert_retired(self):
        for p in self.children:
            self.assertIsNotNone(p.poll())
            self.assertTrue(p.stdin.closed and p.stdout.closed)

    def test_workers_are_reused_only_within_one_scan(self):
        self.assertGreater(len(self.parts) - 1, 3)
        self.assertEqual(self.f.load(self.f.main).events, self.f.events)
        self.assertGreater(len(self.children), 0)
        self.assertLessEqual(len(self.children), 3)
        self.assert_retired()
        count = len(self.children)
        self.assertEqual(self.f.load(self.f.main).events, self.f.events)
        self.assertEqual(len(self.children), count)
        with patch.object(journal, "_segment_index", ()):
            self.assertEqual(self.f.load(self.f.main).events, self.f.events)
        self.assertGreater(len(self.children), count)
        self.assert_retired()

    def test_partial_pool_submission_reverts_without_skipping_records(self):
        submit = segments.ThreadPoolExecutor.submit
        tries = []

        def scarce(pool, *args):
            tries.append(args)
            if len(tries) == 2:
                raise RuntimeError("thread unavailable")
            return submit(pool, *args)

        with patch.object(segments.ThreadPoolExecutor, "submit", scarce):
            self.assertEqual(self.f.load(self.f.main).events, self.f.events)
        self.assertEqual(len(tries), 2)
        self.assert_retired()

    def test_partial_pool_fallback_still_detects_bad_chain(self):
        rows = list(self.f.events)
        rows[10] = dict(rows[10], actor="changed")
        with patch.object(segments.ThreadPoolExecutor, "submit", side_effect=RuntimeError):
            with self.assertRaises(journal.CorruptionError):
                self.f.load(self.f.layout("broken", rows))
        self.assertEqual(journal._segment_index, ())

    def test_bad_or_truncated_reply_length_fails_closed(self):
        for prefix in (b"", b"\0\x01", b"\0\0\0\0", b"\xff" * 4, b"\0\0\0\x03xy"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                journal._read_frame(io.BytesIO(prefix))

    def test_one_child_two_segments_and_wrong_digest(self):
        with journal._ScanWorkers() as workers:
            for data in self.parts[:2]:
                result = workers.check(data, hashlib.sha256(data).digest())
                self.assertIsNotNone(result)
                self.assertEqual(result[2].token[0], len(data))
            self.assertIsNone(workers.check(self.parts[1], hashlib.sha256(self.parts[0]).digest()))
        self.assertEqual(len(self.children), 1)
        self.assert_retired()

    def test_abort_closes_workers_and_releases_slots(self):
        slots = threading.BoundedSemaphore(1)
        with patch.object(journal, "_cold_slots", slots):
            with self.assertRaises(KeyboardInterrupt), journal._ScanWorkers() as workers:
                data = self.parts[0]
                self.assertIsNotNone(workers.check(data, hashlib.sha256(data).digest()))
                raise KeyboardInterrupt
            self.assertTrue(slots.acquire(False))
        self.assert_retired()

    def test_late_start_is_reaped_after_interrupted_shutdown(self):
        started = threading.Event()
        resume = threading.Event()
        real = subprocess.Popen
        results = []

        def delay(*args, **kwargs):
            started.set()
            resume.wait(5)
            return real(*args, **kwargs)

        def request():
            results.append(workers.check(self.parts[0], b""))

        with patch.object(subprocess, "Popen", delay):
            with journal._ScanWorkers() as workers:
                thread = threading.Thread(target=request)
                thread.start()
                self.assertTrue(started.wait(3))
            resume.set()
            thread.join(4)
        self.assertEqual(results, [None])
        self.assertEqual(len(self.children), 1)
        self.assert_retired()

    def test_invalid_response_disables_channel(self):
        with journal._ScanWorkers() as workers:
            data = self.parts[0]
            self.assertIsNone(workers.check(data, b"wrong"))
            self.assertIsNone(workers.check(data, hashlib.sha256(data).digest()))
        self.assertEqual(len(self.children), 1)
        self.assert_retired()

    def test_blocked_second_request_reaps_worker_and_disables_reuse(self):
        code = ("from runtime.journal import _verify_sealed; _verify_sealed()")
        code = ("import sys,time;sys.path.append(sys.argv[1]);" + code + ";time.sleep(5)")
        data = self.parts[0]
        with patch.object(journal, "_worker_code", code), journal._ScanWorkers() as workers:
            self.assertIsNotNone(workers.check(data, hashlib.sha256(data).digest()))
            with patch.object(journal, "_COLD_TIMEOUT", .2):
                self.assertIsNone(workers.check(b"x" * (4 << 20), b""))
                self.assertIsNone(workers.check(data, hashlib.sha256(data).digest()))
        self.assertEqual(len(self.children), 1)
        self.assert_retired()
