"""GOAL-EMH-3 Rejected Attempt Audit Closure（AR1-AR11）。

核心原则：任何 ingestion attempt 到达 terminal outcome 后都必须存在 durable
non-sensitive audit receipt（成功 / 拒绝 / 幂等 / 部分失败）。Receipt 不是
Canonical Truth、不是 Evidence、不意味着 admitted——只是 operation audit trail。

  AR1  SECRET_BLOCKED -> durable receipt exists
  AR2  receipt 字节扫描零 secret material（synthetic secret 值/片段/Authorization/
       API-key/password 均不在文件字节中）
  AR3  secret evidence store remains empty（0 entries / 0 bytes）
  AR4  no Journal append（events_appended=0 + journal_hashes 不变）
  AR5  no accepted registry entry（拒绝态不入 accepted-ingestion registry）
  AR6  restart -> rejection receipt survives（真实子进程重开 durable root：
       receipt 可读、零 evidence、零 canonical event、registry 无条目）
  AR7  ROOM_ADMISSION_DENIED receipt
  AR8  APPROVAL_STALE receipt（sanitized；后续重新 approve 成功时 attempt 历史保留）
  AR9  provenance/candidate rejection（REJECTED：同 ingestion_id 不同 hash）receipt
  AR10 audit receipt persistence failure is explicit（AUDIT_PERSISTENCE_FAILED，
       不伪装成正常 SECRET_BLOCKED；不保存 secret bytes）
  AR11 audit completeness invariant：Σ attempt_seq == 全部 attempt 数、
       registry ⊆ receipts、拒绝/幂等 receipt 必已 sanitize（不被重试覆盖误导）

跨进程：tests/ingestion/da_restart_worker.py mode=audit_reject（真实新 python 进程）。

运行：python -m unittest tests.ingestion.test_rejected_attempt_audit
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from tests.runtime.readmodel_fixture_world import journal_hashes  # noqa: E402

from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import (STATUS_COMMITTED_CHECKPOINTED,  # noqa: E402
                                STATUS_DUPLICATE_SOURCE,
                                STATUS_IDEMPOTENT_REPLAY, STATUS_NOT_COMMITTED)
from ingestion.receipt import load_receipt  # noqa: E402
from tests.ingestion.test_durable_admission import run_worker  # noqa: E402
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope  # noqa: E402

# synthetic secret material：必须真实存在于 source 字节中（泄漏即可被字节扫描捕获）
SECRET_SRC = (b"POWERSHELL_FACT demo db password = hunter2 "
              b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5 "
              b"Authorization: Bearer sk-live-abcdef0123456789\n")
SECRET_NEEDLES = (
    b"hunter2",
    b"password = hunter2",
    b"0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5",
    b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5",
    b"sk-live-abcdef0123456789",
    b"Authorization: Bearer",
    b"Bearer sk-live",
)
CLAIM = "rejected attempt audit closure claim"


class TestRejectedAttemptAudit(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.active = self.world["ids"]["active_room"]
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- helpers ----
    def _receipt_bytes(self, ingestion_id):
        path = Path(self._tmp.name) / "ingestion" / "receipts" / (ingestion_id + ".json")
        self.assertTrue(path.is_file(), "receipt 文件缺失: %s" % path)
        return path.read_bytes()

    def _secret_blocked(self):
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text=CLAIM)
        self.assertEqual(rep["status"], "SECRET_BLOCKED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)
        return env, rep

    # ---- AR1: SECRET_BLOCKED -> durable receipt exists ----
    def test_ar1_secret_blocked_receipt_exists(self):
        env, rep = self._secret_blocked()
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertIsNotNone(receipt, "SECRET_BLOCKED 必须持久化 durable receipt")
        self.assertEqual(receipt["status"], "SECRET_BLOCKED")
        audit = receipt["audit"]
        self.assertTrue(audit["durable_rejection_receipt"])
        self.assertEqual(audit["attempt_seq"], 1)
        # 非敏感审计元数据齐备：ingestion_id / attempted_at / adapter / room
        self.assertEqual(receipt["ingestion_id"], env["ingestion_id"])
        self.assertTrue(audit["attempted_at"])
        self.assertEqual(receipt["envelope"]["adapter_id"], env["adapter_id"])
        self.assertEqual(receipt["envelope"]["requested_room_id"], env["requested_room_id"])
        self.assertEqual(receipt["admission"]["decision"], "ADMITTED")
        self.assertTrue(receipt["errors"], "rejection_reason 必须存在")
        self.assertEqual(receipt["journal"]["events_appended"], 0)

    # ---- AR2: receipt 字节扫描零 secret material ----
    def test_ar2_receipt_zero_secret_material(self):
        env, rep = self._secret_blocked()
        raw = self._receipt_bytes(env["ingestion_id"])
        for needle in SECRET_NEEDLES:
            self.assertNotIn(needle, raw,
                             "receipt 字节含 secret 片段: %r" % needle)
        # Python object 层同样断言（双保险；字节扫描为主）
        obj = json.loads(raw.decode("utf-8"))
        self.assertNotIn("source_content_hash", obj["envelope"])
        self.assertNotIn("reasons", obj.get("sensitivity", {}))
        # 结构化扫描：递归无 secret 值
        text = json.dumps(obj, ensure_ascii=False)
        for needle in SECRET_NEEDLES:
            self.assertNotIn(needle.decode("utf-8"), text,
                             "receipt 对象含 secret 片段: %r" % needle)

    # ---- AR3: secret evidence store remains empty ----
    def test_ar3_secret_evidence_empty(self):
        env, rep = self._secret_blocked()
        store = EvidenceStore(str(self.root))
        self.assertEqual(store.entries(), [])
        self.assertEqual(store.total_bytes(), 0)

    # ---- AR4: no Journal append ----
    def test_ar4_no_journal_append(self):
        env, rep = self._secret_blocked()
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertFalse(rep["journal_effects"]["checkpoint_created"])
        # journal_hashes 覆盖 root 顶层（journal/checkpoints）——_secret_blocked 已断言

    # ---- AR5: no accepted registry entry ----
    def test_ar5_no_accepted_registry_entry(self):
        env, rep = self._secret_blocked()
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]),
                          "SECRET_BLOCKED 不得进入 accepted-ingestion registry")
        # attempt receipt 与 accepted registry 分离：receipt 存在、registry 无条目

    # ---- AR6: restart -> rejection receipt survives（跨进程） ----
    def test_ar6_restart_rejection_receipt_survives(self):
        env, rep = self._secret_blocked()
        before = journal_hashes(self.root)
        out = run_worker(self.root, "audit_reject", env["ingestion_id"])
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["receipt_readable"])
        self.assertEqual(out["receipt_status"], "SECRET_BLOCKED")
        self.assertTrue(out["durable_rejection_receipt"])
        self.assertTrue(out["secret_sanitized"])
        self.assertFalse(out["source_content_hash_persisted"])
        self.assertEqual(out["evidence_entries"], 0)
        self.assertEqual(out["evidence_bytes"], 0)
        self.assertIsNone(out["registry_entry"])
        self.assertEqual(out["journal_hashes"], before,
                         "重启后 canonical journal 必须零变化")

    # ---- AR7: ROOM_ADMISSION_DENIED receipt ----
    def test_ar7_room_denied_receipt(self):
        env = make_envelope(self.world, b"global room evidence\n",
                            requested_room_id=self.world["ids"]["global_room"])
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env, claim_text=CLAIM)
        self.assertEqual(rep["status"], "ROOM_ADMISSION_DENIED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertIsNotNone(receipt, "ROOM_ADMISSION_DENIED 必须持久化 receipt")
        self.assertEqual(receipt["status"], "ROOM_ADMISSION_DENIED")
        audit = receipt["audit"]
        self.assertTrue(audit["durable_rejection_receipt"])
        self.assertTrue(audit["secret_sanitized"])
        self.assertFalse(audit["source_content_hash_persisted"])
        self.assertNotIn("source_content_hash", receipt["envelope"])
        self.assertEqual(receipt["admission"]["decision"], "DENIED")
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]))
        self.assertEqual(journal_hashes(self.root), before)

    # ---- AR8: APPROVAL_STALE receipt + 重试历史保留 ----
    def test_ar8_approval_stale_receipt(self):
        env_a = make_envelope(self.world, b"candidate A\n")
        crep = self.pipeline.approve(env_a, claim_text="claim A",
                                     approved_by="ar-tester")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        env_b = make_envelope(self.world, b"candidate B changed\n")
        dry_b = self.pipeline.dry_run(env_b, claim_text="claim B")
        self.assertEqual(dry_b["status"], STATUS_NOT_COMMITTED)
        digest_a = crep["approval"]["review_packet_digest"]
        before = journal_hashes(self.root)
        stale = self.pipeline.approve(env_b, claim_text="claim B",
                                      approval_digest=digest_a)
        self.assertEqual(stale["status"], "APPROVAL_STALE")
        self.assertEqual(stale["journal_effects"]["events_appended"], 0)
        # durable receipt：status=APPROVAL_STALE + sanitized + attempt 历史
        receipt = load_receipt(str(self.root), env_b["ingestion_id"])
        self.assertIsNotNone(receipt, "APPROVAL_STALE 必须持久化 receipt")
        self.assertEqual(receipt["status"], "APPROVAL_STALE")
        audit = receipt["audit"]
        self.assertTrue(audit["durable_rejection_receipt"])
        self.assertTrue(audit["secret_sanitized"])
        self.assertEqual(audit["attempt_seq"], 2)  # dry_run(1) -> stale(2)
        self.assertEqual([h["status"] for h in audit["attempt_history"]],
                         [STATUS_NOT_COMMITTED])
        # 拒绝 attempt 不新增 accepted registry 记录：dry_run 已入 registry 的
        # NOT_COMMITTED 条目保持不变（不被 APPROVAL_STALE 覆盖/追加）
        self.assertEqual(
            self.pipeline.registry.get(env_b["ingestion_id"])["status"],
            STATUS_NOT_COMMITTED)
        self.assertEqual(journal_hashes(self.root), before)
        # 重新 approve B（必须重新 dry-run/approve）：receipt 覆盖为成功，
        # attempt 历史机械保留 APPROVAL_STALE（不被重试语义误导）
        ok = self.pipeline.approve(env_b, claim_text="claim B",
                                   approved_by="ar-tester")
        self.assertEqual(ok["status"], STATUS_COMMITTED_CHECKPOINTED)
        final = load_receipt(str(self.root), env_b["ingestion_id"])
        self.assertEqual(final["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual([h["status"] for h in final["audit"]["attempt_history"]],
                         [STATUS_NOT_COMMITTED, "APPROVAL_STALE"])
        self.assertEqual(final["audit"]["attempt_seq"], 3)

    # ---- AR9: provenance/candidate rejection（REJECTED）receipt ----
    def test_ar9_candidate_rejection_receipt(self):
        env1 = make_envelope(self.world, b"original bytes\n")
        crep = self.pipeline.approve(env1, claim_text="original",
                                     approved_by="ar-tester")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        # 同 ingestion_id 不同 hash：candidate 身份冲突 -> REJECTED
        env2 = make_envelope(self.world, b"tampered bytes\n",
                             ingestion_id=env1["ingestion_id"])
        before = journal_hashes(self.root)
        rep = self.pipeline.approve(env2, claim_text="tampered id reuse")
        self.assertEqual(rep["status"], "REJECTED")
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        receipt = load_receipt(str(self.root), env1["ingestion_id"])
        self.assertIsNotNone(receipt, "REJECTED 必须持久化 receipt")
        self.assertEqual(receipt["status"], "REJECTED")
        audit = receipt["audit"]
        self.assertTrue(audit["durable_rejection_receipt"])
        self.assertTrue(audit["secret_sanitized"])
        # 拒绝覆盖不丢失成功审计（G3 approval trace 继承保留）
        self.assertEqual(receipt["approval"]["approved_by"], "ar-tester")
        self.assertEqual(receipt["evidence"]["verify"], True)
        self.assertEqual(audit["attempt_seq"], 2)
        self.assertEqual([h["status"] for h in audit["attempt_history"]],
                         [STATUS_COMMITTED_CHECKPOINTED])
        self.assertEqual(journal_hashes(self.root), before)

    # ---- AR10: audit receipt persistence failure is explicit ----
    def test_ar10_audit_persistence_failure_explicit(self):
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        before = journal_hashes(self.root)
        with mock.patch("ingestion.pipeline.write_receipt",
                        side_effect=OSError("simulated disk full")):
            rep = self.pipeline.approve(env, claim_text=CLAIM)
        # 不得伪装成正常 SECRET_BLOCKED 完成：显式 AUDIT_PERSISTENCE_FAILED
        self.assertEqual(rep["status"], "AUDIT_PERSISTENCE_FAILED")
        self.assertTrue(rep["errors"])
        self.assertIn("receipt 持久化失败", rep["errors"][0])
        # 错误证据保留；zero canonical append；不因此保存 secret bytes
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertEqual(journal_hashes(self.root), before)
        store = EvidenceStore(str(self.root))
        self.assertEqual(store.total_bytes(), 0)
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]))
        self.assertIsNone(load_receipt(str(self.root), env["ingestion_id"]),
                          "receipt 写失败不得留下半成品文件")
        # 未 mock 时同一 ingestion 正常 SECRET_BLOCKED（对照）
        rep2 = self.pipeline.approve(env, claim_text=CLAIM)
        self.assertEqual(rep2["status"], "SECRET_BLOCKED")

    # ---- AR11: attempt audit completeness invariant ----
    def test_ar11_audit_completeness(self):
        attempts = []  # (ingestion_id, terminal_status)

        def attempt(env, status):
            attempts.append((env["ingestion_id"], status))

        # 1) 成功 commit
        env1 = make_envelope(self.world, b"complete A\n")
        attempt(env1, self.pipeline.approve(env1, claim_text="A",
                                            approved_by="ar-tester")["status"])
        # 2) 幂等 replay（同 ingestion）
        attempt(env1, self.pipeline.approve(env1, claim_text="A replay")["status"])
        # 3) SECRET_BLOCKED
        env2 = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        attempt(env2, self.pipeline.approve(env2, claim_text=CLAIM)["status"])
        # 4) ROOM_ADMISSION_DENIED
        env3 = make_envelope(self.world, b"global\n",
                             requested_room_id=self.world["ids"]["global_room"])
        attempt(env3, self.pipeline.approve(env3, claim_text="global")["status"])
        # 5) REJECTED（同 id 不同 hash）
        env4 = make_envelope(self.world, b"id reuse\n")
        attempt(env4, self.pipeline.approve(env4, claim_text="orig")["status"])
        env4b = make_envelope(self.world, b"id reuse tampered\n",
                              ingestion_id=env4["ingestion_id"])
        attempt(env4b, self.pipeline.approve(env4b, claim_text="tampered")["status"])
        # 6) APPROVAL_STALE（dry B -> stale approve B -> 重新 approve B）
        env5 = make_envelope(self.world, b"stale A\n")
        c5 = self.pipeline.approve(env5, claim_text="stale orig",
                                   approved_by="ar-tester")
        attempt(env5, c5["status"])
        env5b = make_envelope(self.world, b"stale B\n")
        dry5b = self.pipeline.dry_run(env5b, claim_text="stale B")
        attempts.append((env5b["ingestion_id"], dry5b["status"]))
        stale5 = self.pipeline.approve(env5b, claim_text="stale B",
                                       approval_digest=c5["approval"]["review_packet_digest"])
        attempts.append((env5b["ingestion_id"], stale5["status"]))
        ok5 = self.pipeline.approve(env5b, claim_text="stale B",
                                    approved_by="ar-tester")
        attempts.append((env5b["ingestion_id"], ok5["status"]))
        # 7) dry_run only（NOT_COMMITTED 中间态）
        env6 = make_envelope(self.world, b"dry only\n")
        dry6 = self.pipeline.dry_run(env6, claim_text="dry only")
        attempts.append((env6["ingestion_id"], dry6["status"]))

        ac = self.pipeline.audit_completeness()
        self.assertTrue(ac["ok"], ac["violations"])
        # attempt count == Σ attempt_seq（不被重试覆盖误导：env5b 有 3 次 attempt）
        self.assertEqual(ac["attempt_count"], len(attempts))
        # 每个 terminal attempt 都有 durable receipt（每 id 一个文件）
        self.assertEqual(ac["receipt_count"], len({i for i, _ in attempts}))
        # 本轮覆盖的 terminal outcomes 全部有 receipt 状态（顶层 status ∪
        # attempt 历史——receipt 覆盖写最新状态，历史在 audit.attempt_history）
        all_statuses = set(ac["status_counts"])
        for path in sorted((Path(self._tmp.name) / "ingestion" / "receipts").glob("*.json")):
            r = json.loads(path.read_text(encoding="utf-8"))
            all_statuses.add(r["status"])
            all_statuses.update(h["status"] for h in
                                (r.get("audit") or {}).get("attempt_history") or [])
        for expect in (STATUS_COMMITTED_CHECKPOINTED, STATUS_IDEMPOTENT_REPLAY,
                       "SECRET_BLOCKED", "ROOM_ADMISSION_DENIED", "REJECTED",
                       "APPROVAL_STALE", STATUS_NOT_COMMITTED):
            self.assertIn(expect, all_statuses)


if __name__ == "__main__":
    unittest.main()
