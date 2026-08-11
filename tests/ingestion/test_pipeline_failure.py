"""GOAL-EMH-3 部分失败矩阵（F1-F4）。

  F1  append 第 2 次失败 -> PARTIALLY_COMMITTED（如实记录 1 event）；retry 补完
  F2  checkpoint 失败 -> COMMITTED_UNCHECKPOINTED（journal 已完整）；retry 续跑
  F3  下游投影失败 -> DOWNSTREAM_PROJECTION_FAILED；retry 续跑
  F4  SECRET_BLOCKED / GLOBAL room -> zero canonical append（journal 字节不变）

运行：python -m unittest tests.ingestion.test_pipeline_failure
"""
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from tests.runtime.readmodel_fixture_world import journal_hashes

from ingestion.pipeline import IngestionPipeline
from ingestion.registry import (STATUS_COMMITTED_CHECKPOINTED,
                                STATUS_COMMITTED_UNCHECKPOINTED,
                                STATUS_DOWNSTREAM_PROJECTION_FAILED,
                                STATUS_PARTIALLY_COMMITTED)
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope

SRC = b"TEST_RESULT failure: 9 passed, 0 failed\n"
SECRET_SRC = b"credential dump: api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"


class TestFailureMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- F1: append 部分失败 + retry 补完 ----
    def test_f1_partial_append_then_retry(self):
        env = make_envelope(self.world, SRC)
        real_append = JournalEngine.append_event
        calls = {"n": 0}

        def flaky_append(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated append failure")
            return real_append(self, *args, **kwargs)

        with mock.patch.object(JournalEngine, "append_event", flaky_append):
            rep = self.pipeline.approve(env, claim_text="partial failure")
        self.assertEqual(rep["status"], STATUS_PARTIALLY_COMMITTED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 1)
        self.assertEqual(rep["journal_effects"]["sequence_delta"], 1)
        self.assertIn("append 阶段失败", rep["errors"][0])
        entry = self.pipeline.registry.get(env["ingestion_id"])
        self.assertEqual(len(entry["committed_event_ids"]), 1)
        # retry：跳过已提交 1 个，只补剩余 1 个 candidate
        r2 = self.pipeline.retry(env["ingestion_id"])
        self.assertEqual(r2["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(r2["journal_effects"]["events_appended"], 1)
        self.assertEqual(r2["downstream"]["projection"]["health"],
                         "CURRENT_AT_CHECKPOINT")
        self.assertEqual(len(r2["journal_effects"]["new_event_ids"]), 1)

    # ---- F2: checkpoint 失败 + retry 续跑 ----
    def test_f2_checkpoint_failure_then_retry(self):
        env = make_envelope(self.world, SRC)
        with mock.patch.object(
                JournalEngine, "create_checkpoint",
                side_effect=RuntimeError("simulated checkpoint failure")):
            rep = self.pipeline.approve(env, claim_text="checkpoint failure")
        self.assertEqual(rep["status"], STATUS_COMMITTED_UNCHECKPOINTED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 2)
        self.assertFalse(rep["journal_effects"]["checkpoint_created"])
        # retry：journal 已完整 -> 零新事件，补 checkpoint + 下游
        r2 = self.pipeline.retry(env["ingestion_id"])
        self.assertEqual(r2["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(r2["journal_effects"]["events_appended"], 0)
        self.assertTrue(r2["journal_effects"]["checkpoint_created"])
        self.assertEqual(r2["downstream"]["projection"]["health"],
                         "CURRENT_AT_CHECKPOINT")

    # ---- F3: 下游失败 + retry 续跑 ----
    def test_f3_downstream_failure_then_retry(self):
        env = make_envelope(self.world, SRC)
        with mock.patch.object(
                IngestionPipeline, "_run_downstream",
                side_effect=RuntimeError("simulated downstream failure")):
            rep = self.pipeline.approve(env, claim_text="downstream failure")
        self.assertEqual(rep["status"], STATUS_DOWNSTREAM_PROJECTION_FAILED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 2)
        self.assertTrue(rep["journal_effects"]["checkpoint_created"])
        self.assertIn("downstream 阶段失败", rep["errors"][0])
        # retry：journal + checkpoint 已存在 -> 零新事件，只重跑下游
        r2 = self.pipeline.retry(env["ingestion_id"])
        self.assertEqual(r2["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(r2["journal_effects"]["events_appended"], 0)
        self.assertEqual(r2["downstream"]["projection"]["health"],
                         "CURRENT_AT_CHECKPOINT")

    # ---- F4: 阻断路径 zero canonical append ----
    def test_f4_secret_blocked_zero_append(self):
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text="secret must block")
        self.assertEqual(rep["status"], "SECRET_BLOCKED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)
        # 阻断路径不进 registry 状态机（§12 七态仅覆盖准入后的生命周期）
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]))

    def test_f4_global_room_denied_zero_append(self):
        env = make_envelope(self.world, SRC,
                            requested_room_id=self.world["ids"]["global_room"])
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text="global must deny")
        self.assertEqual(rep["status"], "ROOM_ADMISSION_DENIED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)


if __name__ == "__main__":
    unittest.main()
