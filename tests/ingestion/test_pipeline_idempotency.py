"""GOAL-EMH-3 幂等 / Dedup 矩阵（I1-I4）。

  I1  同 ingestion 重放 -> IDEMPOTENT_REPLAY：零新事件，journal 字节不变
  I2  同 source_content_hash 新 ingestion_id -> DUPLICATE_SOURCE：零新事件
  I3  同 ingestion_id 不同 hash -> REJECTED：id 复用冲突，零新事件
  I4  同 claim 不同 hash -> PROCEED：dedup 只认字节 identity，允许走 review

运行：python -m unittest tests.ingestion.test_pipeline_idempotency
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.journal import JournalStore
from tests.runtime.readmodel_fixture_world import journal_hashes

from ingestion.pipeline import IngestionPipeline
from ingestion.registry import (STATUS_DUPLICATE_SOURCE,
                                STATUS_IDEMPOTENT_REPLAY, STATUS_NOT_COMMITTED)
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope

SRC = b"TEST_RESULT idempotency: 7 passed, 0 failed\n"


class TestIdempotencyMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- I1: 同 ingestion 重放 ----
    def test_i1_replay_zero_events(self):
        env = make_envelope(self.world, SRC)
        self.pipeline.approve(env, claim_text="first commit")
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text="replay attempt")
        self.assertEqual(rep["status"], STATUS_IDEMPOTENT_REPLAY)
        self.assertEqual(rep["report_type"], "DEDUP")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)

    # ---- I2: 同 hash 新 id ----
    def test_i2_duplicate_source(self):
        env1 = make_envelope(self.world, SRC)
        self.pipeline.approve(env1, claim_text="first source")
        env2 = make_envelope(self.world, SRC)  # 同字节 -> 同 hash，新 ingestion_id
        self.assertNotEqual(env1["ingestion_id"], env2["ingestion_id"])
        self.assertEqual(env1["source_content_hash"], env2["source_content_hash"])
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env2, claim_text="duplicate attempt")
        self.assertEqual(rep["status"], STATUS_DUPLICATE_SOURCE)
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)
        self.assertEqual(rep["dedup"]["existing"]["ingestion_id"],
                         env1["ingestion_id"])

    # ---- I3: 同 id 不同 hash ----
    def test_i3_same_id_diff_hash_rejected(self):
        env1 = make_envelope(self.world, b"bytes A")
        self.pipeline.approve(env1, claim_text="original")
        env2 = make_envelope(self.world, b"bytes B",
                             ingestion_id=env1["ingestion_id"])
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env2, claim_text="tampered id reuse")
        self.assertEqual(rep["status"], "REJECTED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)

    # ---- I4: 同 claim 不同 hash ----
    def test_i4_same_claim_diff_hash_proceeds(self):
        env1 = make_envelope(self.world, b"bytes A")
        self.pipeline.approve(env1, claim_text="shared claim")
        env2 = make_envelope(self.world, b"bytes B")  # 不同 hash
        rep = self.pipeline.dry_run(env2, claim_text="shared claim")
        # dedup 只认字节 identity：不同 hash 不触发 DUPLICATE_SOURCE，可走 review
        self.assertEqual(rep["status"], STATUS_NOT_COMMITTED)
        self.assertNotIn("dedup", rep)
        self.assertEqual(rep["admission"]["decision"], "ADMITTED")


if __name__ == "__main__":
    unittest.main()
