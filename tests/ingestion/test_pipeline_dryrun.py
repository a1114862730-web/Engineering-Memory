"""GOAL-EMH-3 Dry Run 矩阵（D1-D4）。

  D1  DRY_RUN 零 journal append / sequence / checkpoint（journal 文件字节不变）
  D2  candidate 确定性：同一 envelope 两次 dry_run 产生相同 candidate ID
  D3  review packet 完整：admission / sensitivity / candidates /
      authority_decided / provenance check 信息
  D4  重复 dry_run 幂等：同 ingestion_id 重复执行均 NOT_COMMITTED，
      registry 单条目（append-only 留痕但状态收敛）

运行：python -m unittest tests.ingestion.test_pipeline_dryrun
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from tests.runtime.readmodel_fixture_world import journal_hashes

from ingestion.pipeline import IngestionPipeline
from ingestion.registry import STATUS_NOT_COMMITTED
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope

SRC = b"TEST_RESULT dry-run: 12 passed, 0 failed\nassert list: all green"


class TestDryRunMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- D1: zero journal effects ----
    def test_d1_zero_journal_effects(self):
        env = make_envelope(self.world, SRC)
        before = journal_hashes(self.root)
        rep = self.pipeline.dry_run(
            env, claim_text="dry-run ingestion produced zero journal effects")
        self.assertEqual(rep["status"], STATUS_NOT_COMMITTED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(rep["journal_effects"]["sequence_delta"], 0)
        self.assertFalse(rep["journal_effects"]["checkpoint_created"])
        self.assertEqual(journal_hashes(self.root), before, "dry_run 不得写 journal")

    def test_d1_dry_run_uses_readonly_engine(self):
        # dry_run 期间 writer 可持有锁（read-only 不抢锁）：模拟另一 writer 在场
        env = make_envelope(self.world, SRC)
        from runtime.engine import JournalEngine as JE
        other = JE(str(self.root))
        other.open()  # 持有 writer 锁
        try:
            rep = self.pipeline.dry_run(
                env, claim_text="dry-run coexists with active writer")
            self.assertEqual(rep["status"], STATUS_NOT_COMMITTED)
        finally:
            other.close()

    # ---- D2: candidate 确定性 ----
    def test_d2_deterministic_candidates(self):
        env = make_envelope(self.world, SRC)
        r1 = self.pipeline.dry_run(env, claim_text="deterministic candidate ids")
        r2 = self.pipeline.dry_run(env, claim_text="deterministic candidate ids")
        self.assertEqual([c["entity_id"] for c in r1["candidates"]],
                         [c["entity_id"] for c in r2["candidates"]])

    # ---- D3: review packet ----
    def test_d3_review_packet_content(self):
        env = make_envelope(self.world, SRC)
        rep = self.pipeline.dry_run(
            env, claim_text="review packet carries full decision info")
        self.assertEqual(rep["admission"]["decision"], "ADMITTED")
        self.assertEqual(rep["admission"]["room_id"], self.world["ids"]["active_room"])
        self.assertEqual(rep["sensitivity"]["class"], "PUBLIC_SAFE")
        self.assertEqual([c["entity_type"] for c in rep["candidates"]],
                         ["PROVENANCE", "MEMORY"])
        self.assertIn("authority_decided", rep)
        self.assertIn("normalize_params", rep)
        self.assertEqual(rep["normalize_params"]["claim_text"],
                         "review packet carries full decision info")

    # ---- D4: 重复 dry_run 幂等 ----
    def test_d4_repeat_dry_run_idempotent(self):
        env = make_envelope(self.world, SRC)
        r1 = self.pipeline.dry_run(env, claim_text="repeat dry-run")
        r2 = self.pipeline.dry_run(env, claim_text="repeat dry-run")
        self.assertEqual(r1["status"], STATUS_NOT_COMMITTED)
        self.assertEqual(r2["status"], STATUS_NOT_COMMITTED)
        # registry 单条目（最新状态收敛到 NOT_COMMITTED）
        entries = self.pipeline.registry.by_source_hash(env["source_content_hash"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], STATUS_NOT_COMMITTED)


if __name__ == "__main__":
    unittest.main()
