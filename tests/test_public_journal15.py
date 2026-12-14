"""A speculative segment result may accelerate a cold open but never authorize it alone."""
import sys
import hashlib
import threading
import time
import subprocess
import unittest
from unittest.mock import patch

from runtime import journal, segments
from runtime.jcs import jcs_sha256_hex
import test_public_resident_journal as fixtures


class JournalColdWorkers(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ResidentJournalTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(journal, "_segment_index", ()))
        self.enterContext(patch.object(segments, "_COLD_MIN_BYTES", 1, create=True))
        self.enterContext(patch.object(segments, "_PARALLEL_MIN_BYTES", 1))
        self.root = self.f.main
        self.first = segments.journal_files(self.root)[0].read_bytes()

    def test_parallel_index_matches_full_scan(self):
        with patch.object(journal._ReplayEvents, "_decode_batch",
                          wraps=journal._ReplayEvents._decode_batch) as decode:
            store = self.f.load(self.root)
        self.assertEqual(store.events, self.f.events)
        self.assertEqual(decode.call_count, 1)
        self.assertEqual(list(store.events_for_actor("demo", 32)), self.f.events)
        self.assertTrue(all(store.has_event(e["event_id"]) for e in self.f.events))

    def test_direct_interpreter_timeout_owns_verifier_and_filters_environment(self):
        with patch.dict("os.environ", {"EMH_TEST_SECRET": "test-only"}), patch.object(
                journal, "_run_cold_worker", side_effect=OSError("sandbox")) as invoke:
            self.assertIsNone(journal._cold_check(self.first, b""))
        cmd = invoke.call_args.args[0]
        self.assertEqual(cmd[0], getattr(sys, "_base_executable", sys.executable))
        self.assertNotIn("EMH_TEST_SECRET", invoke.call_args.kwargs["env"])
        self.assertIn("-ISB", cmd)
        self.assertTrue(invoke.call_args.kwargs["close_fds"])
        self.assertGreater(invoke.call_args.kwargs["timeout"], 0)

    def test_timeout_and_truncated_response_fall_back_to_full_validation(self):
        for failure in [subprocess.TimeoutExpired("worker", 1), OSError("unavailable"),
                        subprocess.CompletedProcess([], 0, stdout=b"[]")]:
            with self.subTest(error=type(failure).__name__), patch.object(
                    journal, "_segment_index", ()), patch.object(journal, "_run_cold_worker") as invoke:
                if isinstance(failure, Exception):
                    invoke.side_effect = failure
                else:
                    invoke.return_value = failure
                self.assertEqual(self.f.load(self.root).events, self.f.events)
                self.assertTrue(invoke.called)

    def test_locally_valid_chain_with_wrong_predecessor_is_rejected(self):
        rows = self.f.events.copy()
        last = len(self.first.splitlines()) - 1
        changed = dict(rows[last], actor="evil")
        del changed["event_digest"]
        changed["event_digest"] = jcs_sha256_hex(changed)
        rows[last] = changed
        with self.assertRaisesRegex(journal.CorruptionError, "previous_event_digest"):
            self.f.load(self.f.layout("fork", rows))
        self.assertEqual(journal._segment_index, ())

    def test_blocked_stdin_is_killed_and_reaped(self):
        children = []
        launch = subprocess.Popen

        def track(*args, **kwargs):
            proc = launch(*args, **kwargs)
            children.append(proc)
            return proc

        # The helper exits on its own even if the watchdog regresses.
        with patch.object(journal, "_worker_code", "import time;time.sleep(4)"), patch.object(
                journal, "_COLD_TIMEOUT", 0.25, create=True), patch.object(subprocess, "Popen", track):
            before = time.monotonic()
            self.assertIsNone(journal._cold_check(b"x" * (4 << 20), b""))
            self.assertLess(time.monotonic() - before, 3)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertNotEqual(children[0].returncode, 0)

    def test_busy_pool_and_wrong_raw_witness_never_supply_metadata(self):
        with patch.object(journal, "_cold_slots", threading.BoundedSemaphore(0)), patch.object(
                journal, "_run_cold_worker") as invoke:
            self.assertEqual(self.f.load(self.root).events, self.f.events)
            invoke.assert_not_called()
        self.assertIsNone(journal._cold_check(self.first, hashlib.sha256(b"wrong").digest()))

    def test_thread_start_failure_reaps_unready_child(self):
        children = []
        launch = subprocess.Popen

        def track(*args, **kwargs):
            child = launch(*args, **kwargs)
            children.append(child)
            return child

        with patch.object(journal, "_worker_code", "import time;time.sleep(4)"), patch.object(
                threading.Timer, "start", side_effect=RuntimeError("busy")), patch.object(
                subprocess, "Popen", track):
            self.assertIsNone(journal._cold_check(self.first, b""))
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertNotEqual(children[0].returncode, 0)

    def test_repeated_digest_across_locally_verified_blocks_needs_serial_check(self):
        original = journal._cold_check
        prior = self.f.events[0]["event_digest"]

        def collision(raw, digest, **kwargs):
            start, predecessor, entry = original(raw, digest, **kwargs)
            if start == len(self.first.splitlines()):
                ids = dict(entry.ids)
                ids[next(iter(ids))] = prior
                entry = entry._replace(ids=ids)
            return start, predecessor, entry

        with patch.object(journal, "_cold_check", collision), patch.object(
                journal._ReplayEvents, "_decode_batch",
                wraps=journal._ReplayEvents._decode_batch) as decode:
            self.assertEqual(self.f.load(self.root).events, self.f.events)
        self.assertEqual(decode.call_count, 2)  # collision plus active segment

    def test_cross_segment_duplicate_is_rejected(self):
        rows = self.f.events.copy()
        at = len(self.first.splitlines())
        for i in range(at, len(rows)):
            ev = dict(rows[i], previous_event_digest=rows[i - 1]["event_digest"])
            if i == at:
                ev["event_id"] = rows[0]["event_id"]
            del ev["event_digest"]
            ev["event_digest"] = jcs_sha256_hex(ev)
            rows[i] = ev
        with self.assertRaisesRegex(journal.CorruptionError, "same event_id"):
            self.f.load(self.f.layout("duplicate", rows))
        self.assertEqual(journal._segment_index, ())

    def test_bad_digest_never_survives_worker_fallback(self):
        changed = dict(self.f.events[0], actor="evil")
        with self.assertRaises(journal.CorruptionError):
            self.f.load(self.f.layout("bad", [changed, *self.f.events[1:]]))
        self.assertEqual(journal._segment_index, ())


if __name__ == "__main__":
    unittest.main()
