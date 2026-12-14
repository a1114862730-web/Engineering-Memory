"""A wide batch must own all shared slots and drain them on every exit."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import unittest
from unittest.mock import patch

from runtime import readmodel_v2_sharded as v2
import test_public_readmodel_cost as fixtures


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.slots = threading.BoundedSemaphore(3)
        self.enterContext(patch.object(v2.journal, "_cold_slots", self.slots))
        self.enterContext(patch.object(v2, "_available_cpus", return_value=20))

    def test_width_respects_job_size_and_cpu_availability(self):
        for cpus, expected in [(1, 3), (4, 3), (8, 4), (12, 6), (16, 8), (128, 8)]:
            with self.subTest(cpus=cpus), patch.object(v2, "_available_cpus", return_value=cpus):
                self.assertEqual(v2._render_width(100000, 64), expected)
                self.assertEqual(v2._render_width(8192, 64), 3)
                self.assertEqual(v2._render_width(100000, 3), 3)

    def assert_released(self):
        for _ in range(3):
            self.assertTrue(self.slots.acquire(False))
        self.assertFalse(self.slots.acquire(False))
        for _ in range(3):
            self.slots.release()

    def test_busy_reader_prevents_expansion_and_partial_claim_is_released(self):
        with self.slots, v2._render_workers(8) as (width, workers):
            self.assertEqual(width, 3)
            self.assertTrue(self.slots.acquire(False))
            self.assertTrue(workers.reserve())
            self.assertFalse(self.slots.acquire(False))
            self.slots.release()
        self.assert_released()

    def test_wide_batch_exclusive_and_exception_releases_capacity(self):
        with self.assertRaisesRegex(OSError, "synthetic"):
            with v2._render_workers(8) as (width, workers):
                self.assertEqual(width, 8)
                self.assertTrue(workers.reserve())
                self.assertFalse(self.slots.acquire(False))
                with v2._render_workers(8) as (other_width, other):
                    self.assertEqual(other_width, 3)
                    self.assertFalse(other.reserve())
                raise OSError("synthetic")
        self.assert_released()

    def test_quota_failure_before_launch_does_not_strand_slots(self):
        snapshot = {"entities": v2._BuildEntities({}), "_render_policy": v2._BASE_RENDER_POLICY}
        plan = [(i, [None] * 1600, str(i), None) for i in range(64)]
        with patch.object(v2, "ThreadPoolExecutor", side_effect=RuntimeError("quota")):
            self.assertEqual(v2._render_buckets(snapshot, {}, "room", "MEMORY", 64, True,
                                                "2027-05-01", plan), {})
        self.assertTrue(snapshot["_serial_render"])
        self.assert_released()

    def test_quota_failure_during_wide_slot_setup_falls_back(self):
        snapshot = {"entities": v2._BuildEntities({}), "_render_policy": v2._BASE_RENDER_POLICY}
        plan = [(i, [None] * 1600, str(i), None) for i in range(64)]
        with patch.object(v2, "BoundedSemaphore", side_effect=OSError("quota")):
            self.assertEqual(v2._render_buckets(snapshot, {}, "room", "MEMORY", 64, True,
                                                "2027-05-01", plan), {})
        self.assertTrue(snapshot["_serial_render"])
        self.assert_released()

    def test_two_contenders_do_not_wait_for_each_others_slots(self):
        start, ready = threading.Barrier(2), threading.Barrier(2)

        def run():
            start.wait(timeout=5)
            with v2._render_workers(8) as (width, workers):
                ready.wait(timeout=5)
                return width

        with ThreadPoolExecutor(max_workers=2) as pool:
            widths = sorted(f.result(timeout=10) for f in [pool.submit(run), pool.submit(run)])
        self.assertIn(widths, [[3, 3], [3, 8]])
        self.assert_released()

    def test_worker_binds_reply_budget_and_serial_fallback(self):
        f = fixtures.ReadModelCostTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(v2, "_PUBLICATIONS", OrderedDict()))

        def send(workers, packet):
            header, objects = packet.split(b"\n", 1)
            metadata = json.loads(header)
            self.assertEqual(metadata[-1], 3 * v2.journal._FRAME_LIMIT // 8)
            self.assertGreater(len(v2._render_one(packet)), 64)
            metadata[-1] = 64
            small = json.dumps(metadata).encode() + b"\n" + objects
            return v2._render_one(small)

        with patch.object(v2, "_PARALLEL_MIN", 1), patch.object(v2, "_render_width", return_value=8), \
                patch.object(v2, "_render_request", side_effect=send) as request:
            result = f.builder.build()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["stats"]["shards_parallel"], 0)
        f.assert_full_render(result)
        self.assert_released()
