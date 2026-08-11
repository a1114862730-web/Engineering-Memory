"""GOAL-EMH-3 Secret Durable Footprint Closure（SF1-SF11）。

SECRET_BLOCKED 必须在 durable EMH root 内**任何地方**留下零 secret bytes：
full envelope 不持久化、receipt 只含 sanitized metadata、evidence 空、
registry 无条目、journal/checkpoint 不变、递归字节扫描 sentinel == 0。

  SF1  SECRET_BLOCKED full envelope not persisted（ingestion/envelopes/ 无该 id）
  SF2  recursive durable-root byte scan：secret sentinel count == 0
       （覆盖 envelopes/receipts/registry/evidence/journal/checkpoints/
        SQLite/FTS/read model 及其它一切持久文件——只查字节）
  SF3  rejection receipt persists（status=SECRET_BLOCKED + audit 标记）
  SF4  receipt 字节与对象均无 secret / sentinel / source_content_hash / excerpt
  SF5  evidence store empty（0 entries / 0 bytes）
  SF6  accepted registry absent（无 SECRET_BLOCKED 条目）
  SF7  Journal/checkpoint unchanged（journal_hashes 不变 + checkpoint 未创建）
  SF8  process restart preserves SF2-SF7
       （真实子进程重开 durable root：receipt 存在 / registry 无条目 /
        evidence 缺席 / journal 不变 / 递归扫描 sentinel == 0）
  SF9  secret DRY_RUN alone leaves zero durable secret bytes
       （不等 COMMIT 才清除：dry 阶段即阻断，扫描 == 0）
  SF10 safe ingestion still preserves immutable evidence correctly
       （evidence SHA256 == source_content_hash == provenance content_hash）
  SF11 receipt persistence failure（AUDIT_PERSISTENCE_FAILED）时不回退为
       持久化 full secret envelope 用作诊断证据（零 secret bytes）

跨进程：tests/ingestion/da_restart_worker.py mode=footprint（真实新 python 进程）。

运行：python -m unittest tests.ingestion.test_secret_footprint
"""
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine  # noqa: E402
from tests.runtime.readmodel_fixture_world import journal_hashes  # noqa: E402

from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import (IngestionPipeline,  # noqa: E402
                                STATUS_AUDIT_PERSISTENCE_FAILED,
                                STATUS_COMMITTED_CHECKPOINTED,
                                STATUS_NOT_COMMITTED, SECRET_BLOCKED)
from ingestion.receipt import load_receipt  # noqa: E402
from tests.ingestion.da_restart_worker import scan_secret_footprint  # noqa: E402
from tests.ingestion.test_durable_admission import run_worker  # noqa: E402
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope  # noqa: E402

# synthetic secret sentinel：唯一随机形态值，必须真实存在于 source 字节中
SENTINEL = b"EMH_SECRET_SENTINEL_" + hashlib.sha256(b"GOAL-EMH-3-SF").hexdigest()[:16].encode()
SECRET_SRC = (b"POWERSHELL_FACT demo db password = hunter2\n"
              + SENTINEL + b"\n"
              b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5\n"
              b"Authorization: Bearer sk-live-abcdef0123456789\n")
# 额外字节 needle：receipt/root 中不得出现 secret value / excerpt / auth material
EXTRA_NEEDLES = (
    b"hunter2",
    b"password = hunter2",
    b"0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5",
    b"sk-live-abcdef0123456789",
    b"Authorization: Bearer",
    SENTINEL,
)
CLAIM = "secret durable footprint closure claim"
MIN_SCANNED_FILES = 5  # receipt + registry + journal + checkpoint + 其它


class TestSecretDurableFootprint(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_ingestion_world(self.root)
        self.pipeline = IngestionPipeline(self.root, root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- helpers ----
    def _envelope_path(self, ingestion_id):
        return Path(self._tmp.name) / "ingestion" / "envelopes" / (ingestion_id + ".json")

    def _scan_root(self):
        """递归扫描 durable root 全部文件字节：返回 (sentinel 次数, 文件列表)。"""
        files = [p for p in self.root.rglob("*") if p.is_file()]
        count = sum(p.read_bytes().count(SENTINEL) for p in files)
        return count, files

    def _secret_blocked(self, pipeline=None):
        pipeline = pipeline or self.pipeline
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        rep = pipeline.approve(env, claim_text=CLAIM)
        self.assertEqual(rep["status"], SECRET_BLOCKED)
        return env, rep

    def _assert_root_clean(self, files=None):
        """SF2 断言：durable root 递归字节扫描 secret sentinel == 0。"""
        count, files = self._scan_root()
        self.assertEqual(count, 0, "durable root 内发现 %d 处 secret sentinel 字节" % count)
        self.assertGreaterEqual(len(files), MIN_SCANNED_FILES,
                                "扫描文件过少（可能未覆盖关键持久化）: %d" % len(files))
        return files

    # ---- SF1: full envelope not persisted ----
    def test_sf1_secret_blocked_envelope_not_persisted(self):
        env, rep = self._secret_blocked()
        self.assertFalse(self._envelope_path(env["ingestion_id"]).is_file(),
                         "SECRET_BLOCKED 后不得保存 full envelope payload: %s"
                         % self._envelope_path(env["ingestion_id"]))
        self.assertTrue(rep["receipt_path"])

    # ---- SF2: recursive durable-root byte scan ----
    def test_sf2_recursive_byte_scan_zero_sentinel(self):
        env, rep = self._secret_blocked()
        files = self._assert_root_clean()
        # 关键持久化目录必须被扫描到（避免空扫描假阳性）
        joined = "\n".join(str(p) for p in files)
        for fragment in ("receipts", "journal", "checkpoints"):
            self.assertIn(fragment, joined, "扫描未覆盖目录: %s" % fragment)
        # 其余关键区域（envelopes/registry/evidence/sqlite/fts/readmodel）：
        # 若存在必须被扫到；不存在即零持久化（对 secret 阻断同样正确）
        for name, base in (("envelopes", self.root / "ingestion"),
                           ("registry", self.root / "ingestion"),
                           ("evidence", self.root),
                           ("sqlite", self.root / "data"),
                           ("fts", self.root / "data")):
            if (base / name).exists():
                self.assertIn(name, joined, "扫描未覆盖存在的目录: %s/%s" % (base, name))

    # ---- SF3: rejection receipt persists ----
    def test_sf3_rejection_receipt_persists(self):
        env, rep = self._secret_blocked()
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertIsNotNone(receipt, "SECRET_BLOCKED 必须持久化 durable receipt")
        self.assertEqual(receipt["status"], SECRET_BLOCKED)
        self.assertEqual(receipt["journal"]["events_appended"], 0)
        self.assertTrue(receipt["audit"]["durable_rejection_receipt"])
        self.assertFalse(receipt["audit"]["secret_sanitized"] is None)
        self.assertFalse(receipt["audit"]["source_content_hash_persisted"])
        self.assertFalse(receipt["audit"]["evidence_retained"],
                         "SECRET_BLOCKED 不得保留 evidence")
        self.assertNotIn("evidence", receipt, "拒绝态 receipt 不得含 evidence 块")
        self.assertNotIn("source_content_hash", receipt["envelope"],
                         "source_content_hash_persisted=false：receipt 不得含 hash")
        # 允许的元数据齐备：ingestion_id / attempted_at / adapter / room /
        # admission_status / rejection_reason / approval_status
        self.assertEqual(receipt["ingestion_id"], env["ingestion_id"])
        self.assertTrue(receipt["audit"]["attempted_at"])
        self.assertEqual(receipt["envelope"]["adapter_id"], env["adapter_id"])
        self.assertEqual(receipt["envelope"]["requested_room_id"], env["requested_room_id"])
        self.assertEqual(receipt["admission"]["decision"], "ADMITTED")
        self.assertTrue(receipt["errors"], "rejection_reason 必须存在")
        self.assertEqual(receipt.get("approval", {}).get("status"), "NOT_APPLICABLE")

    # ---- SF4: receipt contains no secret / hash / excerpt ----
    def test_sf4_receipt_no_secret_hash_excerpt(self):
        env, rep = self._secret_blocked()
        raw = self._envelope_path(env["ingestion_id"]).parent.parent / "receipts" / (
            env["ingestion_id"] + ".json")
        self.assertTrue(raw.is_file())
        data = raw.read_bytes()
        for needle in EXTRA_NEEDLES:
            self.assertNotIn(needle, data, "receipt 字节含 secret 片段: %r" % needle)
        # 对象层双保险
        text = data.decode("utf-8")
        for needle in EXTRA_NEEDLES:
            self.assertNotIn(needle.decode("utf-8"), text,
                             "receipt 对象含 secret 片段: %r" % needle)
        # source payload / excerpt 不得出现（source_content_hash_persisted 是
        # 审计字段名不是 hash 值；SF3 已断言 envelope 无 hash 键）
        self.assertNotIn(b"POWERSHELL_FACT demo db", data)

    # ---- SF5: evidence store empty ----
    def test_sf5_evidence_store_empty(self):
        env, rep = self._secret_blocked()
        store = EvidenceStore(str(self.root))
        self.assertEqual(store.entries(), [])
        self.assertEqual(store.total_bytes(), 0)

    # ---- SF6: accepted registry absent ----
    def test_sf6_registry_absent(self):
        env, rep = self._secret_blocked()
        self.assertIsNone(self.pipeline.registry.get(env["ingestion_id"]),
                          "SECRET_BLOCKED 不得进入 accepted registry")

    # ---- SF7: journal / checkpoint unchanged ----
    def test_sf7_journal_checkpoint_unchanged(self):
        before = journal_hashes(self.root)
        env, rep = self._secret_blocked()
        self.assertEqual(rep["journal_effects"]["events_appended"], 0)
        self.assertIsNone(rep.get("checkpoint"),
                          "SECRET_BLOCKED 不得产生 checkpoint")
        self.assertEqual(journal_hashes(self.root), before,
                         "SECRET_BLOCKED 不得改变 journal/checkpoint")

    # ---- SF8: process restart preserves SF2-SF7 ----
    def test_sf8_restart_preserves_footprint(self):
        env, rep = self._secret_blocked()
        before = journal_hashes(self.root)
        # Process B：真实新 python 进程重开 durable root
        out = run_worker(self.root, "footprint", env["ingestion_id"],
                         SENTINEL.decode("utf-8"))
        self.assertTrue(out["receipt_exists"])
        self.assertEqual(out["receipt_status"], SECRET_BLOCKED)
        self.assertIsNone(out["registry_entry"])
        self.assertEqual(out["evidence_entries"], 0)
        self.assertEqual(out["evidence_bytes"], 0)
        self.assertEqual(out["journal_hashes"], before, "跨进程：journal 必须不变")
        self.assertEqual(out["secret_sentinel_occurrences"], 0,
                         "跨进程递归字节扫描必须为 0")

    # ---- SF9: secret DRY_RUN alone leaves zero durable secret bytes ----
    def test_sf9_secret_dry_run_zero_bytes(self):
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        rep = self.pipeline.dry_run(env, claim_text=CLAIM)
        self.assertEqual(rep["status"], SECRET_BLOCKED,
                         "secret source 必须在 DRY_RUN 阶段即被阻断")
        # 不等 COMMIT：dry 阶段后 durable root 即零 secret bytes
        self.assertFalse(self._envelope_path(env["ingestion_id"]).is_file())
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertIsNotNone(receipt, "dry 阶段阻断同样必须留 durable receipt")
        count, files = self._scan_root()
        self.assertEqual(count, 0, "DRY_RUN 后 durable root 内发现 secret sentinel 字节")
        self.assertGreaterEqual(len(files), MIN_SCANNED_FILES)

    # ---- SF10: safe ingestion preserves immutable evidence ----
    def test_sf10_safe_ingestion_preserves_evidence(self):
        src = b"POWERSHELL_FACT safe evidence bytes vA\n"
        env = make_envelope(self.world, src, source_type="POWERSHELL_FACT")
        dry = self.pipeline.dry_run(env, claim_text=CLAIM)
        self.assertEqual(dry["status"], STATUS_NOT_COMMITTED)
        crep = self.pipeline.approve(env, claim_text=CLAIM, approved_by="sf-tester")
        self.assertEqual(crep["status"], STATUS_COMMITTED_CHECKPOINTED)
        self.assertEqual(crep["journal_effects"]["events_appended"], 2)
        # evidence bytes SHA256 == source_content_hash
        store = EvidenceStore(str(self.root))
        self.assertTrue(store.verify(env["source_content_hash"]))
        raw = store.load(env["source_content_hash"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), env["source_content_hash"])
        # == Provenance source_content_hash
        eng = JournalEngine(str(self.root))
        eng.open(read_only=True)
        try:
            prov_id = crep["candidates"][0]["entity_id"]
            etype, prov = eng.state.get(prov_id)
            self.assertEqual(etype, "PROVENANCE")
            self.assertEqual(prov["content_hash"], env["source_content_hash"])
        finally:
            eng.close()
        # receipt evidence 同源
        receipt = load_receipt(str(self.root), env["ingestion_id"])
        self.assertEqual(receipt["evidence"]["content_hash"], env["source_content_hash"])
        self.assertEqual(receipt["evidence"]["bytes"], len(raw))
        # safe source 的 durable root 同样无 secret sentinel 残留
        count, files = self._scan_root()
        self.assertEqual(count, 0)

    # ---- SF11: audit persistence failure must not fall back to secret envelope ----
    def test_sf11_audit_failure_no_secret_diagnostic_envelope(self):
        env = make_envelope(self.world, SECRET_SRC, source_type="POWERSHELL_FACT")
        with mock.patch("ingestion.pipeline.write_receipt",
                        side_effect=OSError("simulated disk full")):
            rep = self.pipeline.approve(env, claim_text=CLAIM)
        self.assertEqual(rep["status"], STATUS_AUDIT_PERSISTENCE_FAILED,
                         "receipt 持久化失败必须显式返回 AUDIT_PERSISTENCE_FAILED")
        self.assertTrue(rep["errors"], "错误证据必须保留")
        # 即使 receipt 写失败，也不得回退为持久化 full secret envelope
        self.assertFalse(self._envelope_path(env["ingestion_id"]).is_file(),
                         "AUDIT_PERSISTENCE_FAILED 不得保存 full secret envelope")
        count, files = self._scan_root()
        self.assertEqual(count, 0, "审计失败路径同样必须零 secret bytes")
        self.assertGreaterEqual(len(files), MIN_SCANNED_FILES)


if __name__ == "__main__":
    unittest.main()
