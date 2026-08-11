"""GOAL-EMH-3 Commit 矩阵（C1-C4）。

  C1  approve -> COMMITTED_CHECKPOINTED：2 events + checkpoint + projection
      CURRENT_AT_CHECKPOINT + registry 状态/event/checkpoint 一致
  C2  journal event 归属：producer=INGESTOR / actor=ingestion:{id} /
      occurred_at=received_at（payload 顺序 PROVENANCE -> MEMORY）
  C3  read-only engine 重开：state 含新实体 + canonical_revision 前进
  C4  approve 自包含：不要求先 dry_run（全链校验在 approve 内重跑）

运行：python -m unittest tests.ingestion.test_pipeline_commit
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.journal import JournalStore

from ingestion.pipeline import IngestionPipeline
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope

SRC = b"TEST_RESULT commit: 12 passed, 0 failed\nassert list: all green"


class TestCommitMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- C1: 完整 commit 链 ----
    def test_c1_commit_checkpointed(self):
        env = make_envelope(self.world, SRC)
        rep = self.pipeline.approve(
            env, claim_text="commit chain produced 12 passing assertions")
        self.assertEqual(rep["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 2)
        self.assertTrue(rep["journal_effects"]["checkpoint_created"])
        self.assertIn("canonical_revision", rep["checkpoint"])
        self.assertEqual(rep["downstream"]["projection"]["health"],
                         "CURRENT_AT_CHECKPOINT")
        self.assertEqual(rep["downstream"]["fts5"]["health"],
                         "CURRENT_AT_PROJECTION")
        entry = self.pipeline.registry.get(env["ingestion_id"])
        self.assertEqual(entry["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(len(entry["committed_event_ids"]), 2)
        self.assertEqual(entry["checkpoint_id"],
                         rep["checkpoint"]["checkpoint_id"])

    # ---- C2: journal event 归属 ----
    def test_c2_event_attribution(self):
        env = make_envelope(self.world, SRC)
        rep = self.pipeline.approve(
            env, claim_text="event attribution must be INGESTOR")
        events, _head, _stats = JournalStore(str(self.root)).load(read_only=True)
        by_id = {ev["event_id"]: ev for ev in events}
        eids = rep["journal_effects"]["new_event_ids"]
        self.assertEqual(len(eids), 2)
        for i, eid in enumerate(eids):
            ev = by_id[eid]
            self.assertEqual(ev["producer"], "INGESTOR")
            self.assertEqual(ev["actor"], "ingestion:" + env["ingestion_id"])
            self.assertEqual(ev["occurred_at"], env["received_at"])
            self.assertEqual(ev["event_type"], "ENTITY_CREATED")
            self.assertEqual(ev["payload"]["entity_type"],
                             ["PROVENANCE", "MEMORY"][i])
            self.assertEqual(ev["payload"]["entity_id"],
                             rep["candidates"][i]["entity_id"])

    # ---- C3: read-only 重开验证 canonical state ----
    def test_c3_readonly_reopen(self):
        env = make_envelope(self.world, SRC)
        rep = self.pipeline.approve(
            env, claim_text="reopen state must contain ingested entities")
        eng = JournalEngine(str(self.root))
        eng.open(read_only=True)
        try:
            for cand in rep["candidates"]:
                entry = eng.state.get(cand["entity_id"])
                self.assertIsNotNone(entry, cand["entity_id"])
                etype, entity = entry
                self.assertEqual(etype, cand["entity_type"])
                if etype == "PROVENANCE":
                    self.assertEqual(entity["room_scope"],
                                     self.world["ids"]["active_room"])
                else:
                    self.assertEqual(entity["room_id"],
                                     self.world["ids"]["active_room"])
            self.assertEqual(eng.canonical_revision(),
                             rep["checkpoint"]["canonical_revision"])
        finally:
            eng.close()

    # ---- C4: approve 自包含（无需先 dry_run） ----
    def test_c4_approve_self_contained(self):
        env = make_envelope(self.world, SRC)
        rep = self.pipeline.approve(env, claim_text="approve without dry-run")
        self.assertEqual(rep["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(rep["journal_effects"]["events_appended"], 2)


if __name__ == "__main__":
    unittest.main()
