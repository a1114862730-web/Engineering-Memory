"""GOAL-EMH-3 真实 E2E 全链矩阵（X1-X5）。

  X1  真实 source 文件 -> LocalFileAdapter -> envelope -> dry_run -> approve
      -> journal + checkpoint + SQLite projection + FTS5 + Read Model 全链
  X2  Read Model manifest 校验（build_status / artifact_role /
      canonical_revision == checkpoint revision / output_digest）
  X3  replay 同一 bundle -> IDEMPOTENT_REPLAY 零新事件；同文件新 id ->
      DUPLICATE_SOURCE 零新事件
  X4  synthetic-secret 文件 -> SECRET_BLOCKED，journal 字节不变
  X5  FTS5 search 命中新摄入 memory claim

运行：python -m unittest tests.ingestion.test_full_chain
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.journal import JournalStore
from runtime.sqlite_projection import SQLiteProjection
from tests.runtime.readmodel_fixture_world import journal_hashes

from ingestion.adapters.local_file import LocalFileAdapter
from ingestion.pipeline import IngestionPipeline
from ingestion.registry import (STATUS_COMMITTED_CHECKPOINTED,
                                STATUS_DUPLICATE_SOURCE,
                                STATUS_IDEMPOTENT_REPLAY, STATUS_NOT_COMMITTED)
from tests.ingestion.test_helpers import build_ingestion_world, make_source_file

CLAIM = "full chain ingestion produced 42 passing assertions on 2026-08-11"
SRC = (b"TEST_RESULT e2e chain: 42 passed, 0 failed\n"
       b"all integration tests green")
SECRET_SRC = (b"POWERSHELL_FACT db password = hunter2 "
              b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5")


class TestFullChainMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.rm_dir = self.root / "readmodel-out"
        self.pipeline = IngestionPipeline(self.root, root=self.root,
                                          readmodel_dir=str(self.rm_dir))
        self.adapter = LocalFileAdapter()
        self.src = make_source_file(self.root, "evidence.txt", SRC)
        self.env = self.adapter.ingest(
            str(self.src),
            requested_room_id=self.world["ids"]["active_room"],
            source_type="TEST_RESULT")

    def tearDown(self):
        self._tmp.cleanup()

    # ---- X1: 全链 ----
    def test_x1_full_chain(self):
        drep = self.pipeline.dry_run(self.env, claim_text=CLAIM)
        self.assertEqual(drep["status"], STATUS_NOT_COMMITTED)
        self.assertEqual(drep["sensitivity"]["class"], "PUBLIC_SAFE")
        self.assertEqual(drep["journal_effects"]["events_appended"], 0)

        crep = self.pipeline.approve(self.env, claim_text=CLAIM,
                                     approval_note="E2E explicit approve")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(crep["journal_effects"]["events_appended"], 2)
        self.assertEqual(crep["downstream"]["projection"]["health"],
                         "CURRENT_AT_CHECKPOINT")
        self.assertEqual(crep["downstream"]["fts5"]["health"],
                         "CURRENT_AT_PROJECTION")
        rm = crep["downstream"]["read_model"]
        self.assertEqual(rm["build_status"], "READY")
        self.assertEqual(rm["canonical_revision"],
                         crep["checkpoint"]["canonical_revision"])
        self.assertTrue(Path(rm["output_dir"]).is_dir())

    # ---- X2: Read Model manifest ----
    def test_x2_read_model_manifest(self):
        crep = self.pipeline.approve(self.env, claim_text=CLAIM)
        out_dir = Path(crep["downstream"]["read_model"]["output_dir"])
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["build_status"], "READY")
        self.assertEqual(manifest["artifact_role"],
                         "GENERATED_READMODEL_CANDIDATE")
        self.assertEqual(manifest["canonical_revision"],
                         crep["checkpoint"]["canonical_revision"])
        self.assertIn("output_digest", manifest)
        self.assertGreater(manifest["file_count"], 0)
        self.assertEqual(len(manifest["files"]), manifest["file_count"])
        # candidate 实体应出现在 Read Model 文件集合中
        self.assertIn("README.md", manifest["files"])

    # ---- X3: replay / duplicate 零新事件 ----
    def test_x3_replay_no_duplication(self):
        self.pipeline.approve(self.env, claim_text=CLAIM)
        events_before = len(JournalStore(str(self.root)).load(read_only=True)[0])
        # 同一 bundle 重放
        rep = self.pipeline.approve(self.env, claim_text=CLAIM)
        self.assertEqual(rep["status"], STATUS_IDEMPOTENT_REPLAY)
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        # 同文件重新 ingest（新 ingestion_id，同 hash）
        env2 = self.adapter.ingest(
            str(self.src),
            requested_room_id=self.world["ids"]["active_room"],
            source_type="TEST_RESULT")
        self.assertNotEqual(env2["ingestion_id"], self.env["ingestion_id"])
        self.assertEqual(env2["source_content_hash"],
                         self.env["source_content_hash"])
        rep2 = self.pipeline.approve(env2, claim_text=CLAIM)
        self.assertEqual(rep2["status"], STATUS_DUPLICATE_SOURCE)
        self.assertEqual(rep2["journal_effects"]["events_appended"], 0)
        events_after = len(JournalStore(str(self.root)).load(read_only=True)[0])
        self.assertEqual(events_after, events_before, "重放/重复摄入必须零新事件")

    # ---- X4: synthetic-secret 阻断 ----
    def test_x4_secret_blocked_journal_unchanged(self):
        secret_file = make_source_file(self.root, "secret.txt", SECRET_SRC)
        env = self.adapter.ingest(
            str(secret_file),
            requested_room_id=self.world["ids"]["active_room"],
            source_type="POWERSHELL_FACT")
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text="secret block attempt")
        self.assertEqual(rep["status"], "SECRET_BLOCKED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)

    # ---- X5: FTS5 命中 ----
    def test_x5_fts5_hit(self):
        crep = self.pipeline.approve(self.env, claim_text=CLAIM)
        mem_id = crep["candidates"][1]["entity_id"]
        self.assertEqual(crep["candidates"][1]["entity_type"], "MEMORY")
        proj = SQLiteProjection(str(self.root))
        fts = None
        try:
            proj.create()
            fts = Fts5DiscoveryIndex(str(self.root), projection=proj)
            hits = fts.search("42 passing assertions",
                              allowed_room_scope=[self.world["ids"]["active_room"]])
        finally:
            if fts is not None:
                fts.close()
            proj.close()
        self.assertGreater(len(hits["candidates"]), 0)
        self.assertIn(mem_id, [c["entity_id"] for c in hits["candidates"]])


if __name__ == "__main__":
    unittest.main()
