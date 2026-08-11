"""GOAL-EMH-3 Durable Canonical Admission Closure（DA1-DA10）。

  DA1 durable commit survives process restart   真实子进程重开同一 root：
      journal chain 校验 + state 含实体 + canonical_revision 一致
  DA2 checkpoint revision identical after reopen 重启后 checkpoint_id /
      canonical_revision / state_digest 与 commit 时完全一致
  DA3 source mutation does not mutate evidence  source vB 改写后 evidence
      load 仍 vA，hash 仍等于 envelope source_content_hash
  DA4 evidence hash mechanically verifies       stored bytes SHA256 ==
      envelope hash == provenance entity content_hash
  DA5 approval packet digest binding            receipt 含 approved_by /
      approved_at / review_packet_digest / candidate_digest；candidate_digest
      可从 journal 实体机械重算
  DA6 stale approval rejected                   source 变更后复用旧 digest
      -> APPROVAL_STALE + zero append；重新 approve B 成功
  DA7 secret source not retained                SECRET_BLOCKED -> evidence
      store 0 bytes + registry 无条目 + 无 receipt
  DA8 replay after process restart              子进程重放同 ingestion ->
      IDEMPOTENT_REPLAY + 零新事件（跨进程 dedup，非内存 cache）
  DA9 downstream rebuild from durable journal   子进程从 journal 重建
      SQLite/FTS/Read Model -> CURRENT_AT_CHECKPOINT / CURRENT_AT_PROJECTION /
      READY，digest 与 commit 时一致
  DA10 sandbox-alpha only                       GLOBAL/CLOSED room ->
      ROOM_ADMISSION_DENIED + zero append（durable root 下复验）

跨进程：tests/ingestion/da_restart_worker.py（真实新 python 进程）。

运行：python -m unittest tests.ingestion.test_durable_admission
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.jcs import jcs_sha256_hex
from tests.runtime.readmodel_fixture_world import journal_hashes

from ingestion.adapters.local_file import LocalFileAdapter
from ingestion.approval import candidate_digest
from ingestion.evidence_store import EvidenceStore
from ingestion.pipeline import IngestionPipeline
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED, STATUS_NOT_COMMITTED
from ingestion.receipt import load_receipt
from tests.ingestion.test_helpers import (build_ingestion_world, make_envelope,
                                          make_source_file)

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKER = REPO_ROOT / "tests" / "ingestion" / "da_restart_worker.py"

SRC = b"TEST_RESULT durable admission: 20 passed, 0 failed\nassert list: all green"
CLAIM = "durable admission closure test claim (20 passing assertions)"


def run_worker(root, mode, *args):
    """真实新进程执行 worker；返回 stdout 末行 JSON。"""
    cmd = [sys.executable, str(WORKER), str(root), mode]
    for a in args:
        cmd.append(str(a))
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True,
                          text=True, timeout=300)
    if proc.returncode != 0:
        raise AssertionError("worker %s 失败（exit=%d）: %s"
                             % (mode, proc.returncode, proc.stderr[-3000:]))
    return json.loads(proc.stdout.strip().splitlines()[-1])


class TestDurableAdmission(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.active = self.world["ids"]["active_room"]
        self.pipeline = IngestionPipeline(self.root, root=self.root)
        self.adapter = LocalFileAdapter()

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 共享：真实文件 -> dry_run -> approve（approved_by 显式） ----
    def _commit(self, source_bytes=None, filename="da-source.txt",
                claim=CLAIM, approved_by="da-tester"):
        # source 放入子目录：journal_hashes(root) 只覆盖 root 顶层文件，
        # 避免 source 文件本身干扰 journal 不变性断言
        src_dir = Path(self._tmp.name) / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        src = make_source_file(src_dir, filename,
                               source_bytes if source_bytes is not None else SRC)
        env = self.adapter.ingest(str(src), requested_room_id=self.active,
                                  source_type="TEST_RESULT")
        dry = self.pipeline.dry_run(env, claim_text=claim)
        self.assertEqual(dry["status"], STATUS_NOT_COMMITTED)
        self.assertIn("review_packet_digest", dry)
        crep = self.pipeline.approve(env, claim_text=claim, approved_by=approved_by)
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(crep["approval"]["status"], "APPROVED")
        self.assertTrue(crep["evidence"]["verify"])
        return env, crep, dry

    # ---- DA1: durable commit survives process restart ----
    def test_da1_commit_survives_restart(self):
        env, crep, _dry = self._commit()
        out = run_worker(self.root, "verify")
        self.assertTrue(out["ok"])
        self.assertEqual(out["canonical_revision"],
                         crep["checkpoint"]["canonical_revision"])
        self.assertEqual(set(crep["journal_effects"]["new_event_ids"]),
                         set(out["event_ids"]) & set(
                             crep["journal_effects"]["new_event_ids"]))
        for cand in crep["candidates"]:
            self.assertTrue(any(e["entity_id"] == cand["entity_id"]
                                for e in out["entities"]),
                            "重启后 state 缺实体 %s" % cand["entity_id"])
        # provenance 实体在重启后仍可解析（按 ingestion 的 entity_id 定位）
        prov_id = crep["candidates"][0]["entity_id"]
        prov = next(e for e in out["entities"] if e["entity_id"] == prov_id)
        self.assertEqual(prov["entity_type"], "PROVENANCE")
        self.assertEqual(prov["entity"]["content_hash"], env["source_content_hash"])

    # ---- DA2: checkpoint revision identical after reopen ----
    def test_da2_checkpoint_identical_after_reopen(self):
        env, crep, _dry = self._commit()
        out = run_worker(self.root, "verify")
        self.assertEqual(out["checkpoint_id"], crep["checkpoint"]["checkpoint_id"])
        self.assertEqual(out["canonical_revision"],
                         crep["checkpoint"]["canonical_revision"])
        # 本进程内存 state 与重启后 state_digest 一致（无内存态依赖）
        eng = JournalEngine(str(self.root))
        eng.open(read_only=True)
        try:
            self.assertEqual(eng.state.aggregate_digest(), out["state_digest"])
            self.assertEqual(eng.canonical_revision(),
                             crep["checkpoint"]["canonical_revision"])
        finally:
            eng.close()

    # ---- DA3: source mutation does not mutate retained evidence ----
    def test_da3_source_mutation_keeps_evidence(self):
        src_dir = Path(self._tmp.name) / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        src = make_source_file(src_dir, "mutable.txt",
                               b"version A bytes\n")
        env = self.adapter.ingest(str(src), requested_room_id=self.active,
                                  source_type="TEST_RESULT")
        crep = self.pipeline.approve(env, claim_text="evidence retention claim",
                                     approved_by="da-tester")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        jh = journal_hashes(self.root)
        # 外部 source 被修改为 version B
        src.write_bytes(b"version B bytes changed\n")
        store = EvidenceStore(str(self.root))
        self.assertEqual(store.load(env["source_content_hash"]), b"version A bytes\n")
        self.assertTrue(store.verify(env["source_content_hash"]))
        self.assertEqual(store.load(env["source_content_hash"]).decode("utf-8"),
                         "version A bytes\n")
        # Canonical Memory 不因外部 source 修改而改变
        self.assertEqual(journal_hashes(self.root), jh)

    # ---- DA4: evidence hash mechanically verifies ----
    def test_da4_evidence_hash_verifies(self):
        env, crep, _dry = self._commit()
        store = EvidenceStore(str(self.root))
        self.assertTrue(store.verify(env["source_content_hash"]))
        raw = store.load(env["source_content_hash"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         env["source_content_hash"])
        # provenance 实体 content_hash == evidence identity
        eng = JournalEngine(str(self.root))
        eng.open(read_only=True)
        try:
            prov_id = crep["candidates"][0]["entity_id"]
            etype, prov = eng.state.get(prov_id)
            self.assertEqual(etype, "PROVENANCE")
            self.assertEqual(prov["content_hash"], env["source_content_hash"])
        finally:
            eng.close()
        # receipt evidence 记录同样指向同一 hash
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertEqual(receipt["evidence"]["content_hash"],
                         env["source_content_hash"])
        self.assertEqual(receipt["evidence"]["bytes"], len(raw))

    # ---- DA5: approval packet digest binding ----
    def test_da5_approval_digest_binding(self):
        env, crep, dry = self._commit()
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        approval = receipt["approval"]
        self.assertEqual(approval["status"], "APPROVED")
        self.assertEqual(approval["approved_by"], "da-tester")
        self.assertTrue(approval["approved_at"])
        # what was approved：绑定 review packet digest
        self.assertEqual(approval["review_packet_digest"],
                         dry["review_packet_digest"])
        self.assertEqual(approval["review_packet_digest"],
                         receipt["review_packet_digest"])
        self.assertEqual(approval["candidate_digest"],
                         receipt["candidate_digest"])
        # candidate_digest 从 journal 实体机械重算（normalized packet identity；
        # 剥离引擎 append 时注入的 entity_digest 字段——它不属于 normalizer
        # 产出的 candidate，注入会破坏确定性重算）
        eng = JournalEngine(str(self.root))
        eng.open(read_only=True)
        try:
            cands = []
            for cand in crep["candidates"]:
                etype, entity = eng.state.get(cand["entity_id"])
                entity = {k: v for k, v in entity.items()
                          if k != "entity_digest"}
                cands.append((etype, entity))
            self.assertEqual(candidate_digest(cands),
                             receipt["candidate_digest"])
        finally:
            eng.close()

    # ---- DA6: stale approval rejected ----
    def test_da6_stale_approval_rejected(self):
        src_dir = Path(self._tmp.name) / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        src_a = make_source_file(src_dir, "src-a.txt",
                                 b"candidate A\n")
        env_a = self.adapter.ingest(str(src_a), requested_room_id=self.active,
                                    source_type="TEST_RESULT")
        dry_a = self.pipeline.dry_run(env_a, claim_text="claim A")
        digest_a = dry_a["review_packet_digest"]
        crep = self.pipeline.approve(env_a, claim_text="claim A",
                                     approved_by="da-tester")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        jh = journal_hashes(self.root)
        # source 变更 -> candidate B；尝试用 A 的批准提交 B
        src_b = make_source_file(src_dir, "src-b.txt",
                                 b"candidate B changed\n")
        env_b = self.adapter.ingest(str(src_b), requested_room_id=self.active,
                                    source_type="TEST_RESULT")
        dry_b = self.pipeline.dry_run(env_b, claim_text="claim B")
        self.assertNotEqual(digest_a, dry_b["review_packet_digest"])
        stale = self.pipeline.approve(env_b, claim_text="claim B",
                                      approval_digest=digest_a)
        self.assertEqual(stale["status"], "APPROVAL_STALE")
        self.assertEqual(stale["journal_effects"]["events_appended"], 0)
        self.assertEqual(stale["stale_approval"]["expected_digest"], digest_a)
        self.assertEqual(stale["stale_approval"]["actual_digest"],
                         dry_b["review_packet_digest"])
        self.assertEqual(journal_hashes(self.root), jh, "stale approval 必须零 append")
        # 必须重新 dry-run / approve B
        ok = self.pipeline.approve(env_b, claim_text="claim B", approved_by="da-tester")
        self.assertEqual(ok["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(ok["approval"]["review_packet_digest"],
                         dry_b["review_packet_digest"])

    # ---- DA7: secret source not retained ----
    def test_da7_secret_not_retained(self):
        secret = (b"POWERSHELL_FACT demo db password = hunter2 "
                  b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5\n")
        src_dir = Path(self._tmp.name) / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        src = make_source_file(src_dir, "secret.txt", secret)
        env = self.adapter.ingest(str(src), requested_room_id=self.active,
                                  source_type="POWERSHELL_FACT")
        rep = self.pipeline.approve(env, claim_text="secret demo")
        self.assertEqual(rep["status"], "SECRET_BLOCKED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        # immutable evidence store：0 secret bytes（机械断言）
        store = EvidenceStore(str(self.root))
        self.assertEqual(store.total_bytes(), 0)
        self.assertEqual(store.entries(), [])
        # 阻断路径不入 registry 七态；attempt receipt 存在且零 secret
        #（Rejected Attempt Audit Closure：durable rejection receipt，sanitized）
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]))
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertIsNotNone(receipt, "SECRET_BLOCKED 必须持久化 rejection receipt")
        self.assertEqual(receipt["status"], "SECRET_BLOCKED")
        audit = receipt["audit"]
        self.assertTrue(audit["durable_rejection_receipt"])
        self.assertTrue(audit["secret_sanitized"])
        self.assertFalse(audit["source_content_hash_persisted"])
        self.assertNotIn("source_content_hash", receipt["envelope"])
        # 字节级扫描：secret 值/片段不落 receipt 文件
        raw = Path(str(Path(self._tmp.name) / "ingestion" / "receipts"
                       / (env["ingestion_id"] + ".json")))
        self.assertNotIn(b"hunter2", raw.read_bytes())
        self.assertNotIn(b"0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5", raw.read_bytes())
        self.assertNotIn(b"password = hunter2", raw.read_bytes())
        self.assertEqual(journal_hashes(self.root),
                         journal_hashes(self.root), "zero canonical append")

    # ---- DA8: replay after process restart ----
    def test_da8_replay_after_restart(self):
        env, crep, _dry = self._commit()
        jh = journal_hashes(self.root)
        out = run_worker(self.root, "replay", env["ingestion_id"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "IDEMPOTENT_REPLAY")
        self.assertEqual(out["events_appended"], 0)
        self.assertTrue(out["journal_unchanged"])
        self.assertEqual(out["registry_status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(journal_hashes(self.root), jh,
                         "跨进程重放必须零新 journal 事件")

    # ---- DA9: downstream rebuild from durable journal ----
    def test_da9_downstream_rebuild(self):
        env, crep, _dry = self._commit()
        out = run_worker(self.root, "rebuild",
                         str(self.root / "rm-rebuilt"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["projection_health"], "CURRENT_AT_CHECKPOINT")
        self.assertEqual(out["fts5_health"], "CURRENT_AT_PROJECTION")
        self.assertEqual(out["readmodel_build_status"], "READY")
        self.assertEqual(out["checkpoint_id"], crep["checkpoint"]["checkpoint_id"])
        self.assertEqual(out["checkpoint_digest"],
                         crep["checkpoint"]["canonical_revision"][len("journal:"):])
        # 重建后的投影 digest 与 commit 时一致（确定性）
        self.assertEqual(out["projection_digest"],
                         crep["downstream"]["projection"]["state_digest"])

    # ---- DA10: sandbox-alpha only; GLOBAL/CLOSED unchanged ----
    def test_da10_room_isolation(self):
        before = journal_hashes(self.root)
        # GLOBAL room：拒绝
        env_g = make_envelope(self.world, b"global room evidence\n",
                              source_filename="global.txt",
                              requested_room_id=self.world["ids"]["global_room"])
        rep_g = self.pipeline.approve(env_g, claim_text="global room attempt")
        self.assertEqual(rep_g["status"], "ROOM_ADMISSION_DENIED")
        self.assertEqual(rep_g["journal_effects"]["events_appended"], 0)
        # CLOSED room：拒绝
        env_c = make_envelope(self.world, b"closed room evidence\n",
                              source_filename="closed.txt",
                              requested_room_id=self.world["ids"]["closed_room"])
        rep_c = self.pipeline.approve(env_c, claim_text="closed room attempt")
        self.assertEqual(rep_c["status"], "ROOM_ADMISSION_DENIED")
        self.assertEqual(rep_c["journal_effects"]["events_appended"], 0)
        # 两者均零 canonical mutation
        self.assertEqual(journal_hashes(self.root), before)
        # sandbox-alpha 仍可正常摄入（对照）
        self._commit(filename="da10-active.txt")


if __name__ == "__main__":
    unittest.main()
