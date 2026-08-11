"""GOAL-EMH-2 Journal Engine Runtime v0.1 — 最低测试矩阵。

覆盖：
  Append   A1-A5     genesis / sequential / +1 / previous linkage / reload head
  Digest   D1-D4     key-order invariant / payload / previous / event_id mutation
  Duplicate U1-U3    duplicate event_id / duplicate sequence / duplicate history
  Crash    C1-C4     missing / stale / corrupt head / partial JSON tail
  Lifecycle L1-L6    create digest / update digest / D1!=D2 / verify / integrity field / substantive
  Checkpoint P1-P7   genesis / digest deterministic / revision format / reload / head rebuild / link / state digest
  Failure  F1-F5     bad previous / sequence gap / state mismatch / last_event mismatch / ambiguous branch
  Determinism        same event prefix -> same last_event_digest / state_digest；已有 checkpoint digest 精确重算
  契约向量           H4 VECTOR-1/2 固定向量 oracle（与 schema validator G4/G5 一致）

运行：python -m unittest tests.runtime.test_journal_engine 或 python tests/runtime/test_journal_engine.py
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.checkpoint import AmbiguousBranchError
from runtime.engine import CheckpointMismatchError, JournalEngine, StateMismatchError, now_iso
from runtime.envelope import EnvelopeError, build_envelope, compute_event_digest
from runtime.ids import new_event_id, ulid
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.journal import CorruptionError, RejectedError
from runtime.state import CanonicalState, DuplicateEntityError, StateError, entity_digest_of

# ---------------------------------------------------------------------------
# 辅助构造
# ---------------------------------------------------------------------------


def make_memory(memory_id=None, status="ACTIVE", freshness="FRESH", claim="test memory", **kw):
    base = {
        "memory_id": memory_id or "MEM-" + ulid(),
        "room_id": "ROOM-" + ulid(),
        "memory_type": "FACT",
        "claim": claim,
        "topics": ["test"],
        "status": status,
        "freshness_status": freshness,
        "confidence": "HIGH",
        "authority_scope": "GLOBAL",
        "valid_from": "2026-01-01",
        "valid_to": None,
        "observed_at": "2026-01-01",
        "created_at": "2026-01-01T00:00:00+08:00",
        "last_verified_at": None,
        "provenance_refs": ["PROV-" + ulid()],
        "promotion_state": "LOCAL",
        "sensitivity_class": "PUBLIC",
        "schema_version": "0.1",
    }
    base.update(kw)
    return base


def create_payload(memory):
    return {"entity_type": "MEMORY", "entity_id": memory["memory_id"], "entity": memory}


def update_payload(memory_id, changes):
    return {"entity_type": "MEMORY", "entity_id": memory_id, "changes": changes}


class JournalEngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.eng = JournalEngine(str(self.data_dir))
        self.eng.open()
        self._extra_engines = []

    def tearDown(self):
        self.eng.close()
        for eng in self._extra_engines:
            eng.close()
        self._tmp.cleanup()

    # ---- 工具 ----
    def _reopen(self, read_only=False):
        """关闭当前 writer（释放写所有权，single-writer 语义），打开同一 root 的新引擎。

        返回已 open 的引擎并登记 tearDown 清理；open 抛错时所有权已自动释放。
        """
        self.eng.close()
        eng = JournalEngine(str(self.data_dir))
        eng.open(read_only=read_only)
        self._extra_engines.append(eng)
        return eng
    def append_memory(self, eng=None, **kw):
        eng = eng or self.eng
        mem = make_memory(**kw)
        ev = eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
            payload=create_payload(mem))
        return ev, mem

    def journal_lines(self):
        p = self.data_dir / "events.jsonl"
        if not p.exists():
            return []
        return p.read_text(encoding="utf-8").splitlines()

    def append_event(self, eng, event_type, payload, producer="INGESTOR"):
        return eng.append_event(
            event_id=new_event_id(), event_type=event_type, producer=producer, payload=payload)

    # ======================================================================
    # Append A1-A5
    # ======================================================================
    def test_A1_genesis_append(self):
        ev, mem = self.append_memory()
        self.assertEqual(ev["sequence_number"], 1)
        self.assertIsNone(ev["previous_event_digest"])
        self.assertRegex(ev["event_digest"], r"^[a-f0-9]{64}$")
        self.assertEqual(ev["event_type"], "ENTITY_CREATED")
        self.assertEqual(ev["producer"], "INGESTOR")
        # 存储行 = canonical_json(event)，可读回且 digest 自洽
        lines = self.journal_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], canonical_json(ev))
        self.assertEqual(self.eng.head["last_event_sequence"], 1)
        self.assertEqual(self.eng.head["last_event_id"], ev["event_id"])

    def test_A2_sequential_append(self):
        evs = []
        for _ in range(3):
            ev, _ = self.append_memory()
            evs.append(ev)
        self.assertEqual([e["sequence_number"] for e in evs], [1, 2, 3])
        self.assertEqual(len(self.journal_lines()), 3)

    def test_A3_sequence_plus_one(self):
        evs = []
        for _ in range(5):
            ev, _ = self.append_memory()
            evs.append(ev)
        for i in range(1, len(evs)):
            self.assertEqual(evs[i]["sequence_number"], evs[i - 1]["sequence_number"] + 1)

    def test_A4_previous_digest_linkage(self):
        evs = []
        for _ in range(4):
            ev, _ = self.append_memory()
            evs.append(ev)
        self.assertIsNone(evs[0]["previous_event_digest"])
        for i in range(1, len(evs)):
            self.assertEqual(evs[i]["previous_event_digest"], evs[i - 1]["event_digest"])

    def test_A5_reload_preserves_head(self):
        for _ in range(3):
            self.append_memory()
        head_before = self.eng.head
        eng2 = self._reopen()
        head_after = eng2.head
        self.assertEqual(head_after["last_event_id"], head_before["last_event_id"])
        self.assertEqual(head_after["last_event_digest"], head_before["last_event_digest"])
        self.assertEqual(head_after["last_event_sequence"], head_before["last_event_sequence"])
        self.assertEqual(len(eng2.journal.events), 3)

    # ======================================================================
    # Digest D1-D4（直接对 digest 函数断言）
    # ======================================================================
    def _digest_env(self, event_id="EVT-" + ulid(), payload=None, prev=None):
        return {
            "event_id": event_id,
            "event_type": "ENTITY_CREATED",
            "event_schema_version": "0.1",
            "sequence_number": 1,
            "recorded_at": "2026-08-11T00:00:00.000Z",
            "producer": "INGESTOR",
            "payload": payload if payload is not None else {"a": 1},
            "previous_event_digest": prev,
        }

    def test_D1_key_order_invariant(self):
        d1 = self._digest_env()
        d2 = {k: v for k, v in list(d1.items())[::-1]}  # 键序反转
        self.assertEqual(compute_event_digest(d1), compute_event_digest(d2))

    def test_D2_payload_mutation_changes_digest(self):
        d1 = self._digest_env()
        d2 = self._digest_env(payload={"a": 2})
        self.assertNotEqual(compute_event_digest(d1), compute_event_digest(d2))

    def test_D3_previous_digest_mutation_changes_digest(self):
        d1 = self._digest_env(prev=None)
        d2 = self._digest_env(prev="0" * 64)
        self.assertNotEqual(compute_event_digest(d1), compute_event_digest(d2))

    def test_D4_event_id_mutation_changes_digest(self):
        d1 = self._digest_env()
        d2 = self._digest_env(event_id="EVT-" + ulid())
        self.assertNotEqual(compute_event_digest(d1), compute_event_digest(d2))

    # ======================================================================
    # Duplicate U1-U3
    # ======================================================================
    def test_U1_duplicate_event_id_rejected(self):
        mem = make_memory()
        eid = new_event_id()
        self.eng.append_event(event_id=eid, event_type="ENTITY_CREATED", producer="INGESTOR",
                              payload=create_payload(mem))
        mem2 = make_memory()  # 不同实体，同一 event_id
        with self.assertRaises(RejectedError):
            self.eng.append_event(event_id=eid, event_type="ENTITY_CREATED", producer="INGESTOR",
                                  payload=create_payload(mem2))
        self.assertEqual(len(self.journal_lines()), 1)  # 未落盘

    def test_U2_duplicate_sequence_rejected_during_scan(self):
        # 手动构造两个 sequence=1 的事件写入文件 -> 扫描必须 REJECT
        mem1, mem2 = make_memory(), make_memory()
        env1 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=1, payload=create_payload(mem1),
                              producer="INGESTOR", previous_event_digest=None, recorded_at=now_iso())
        env1["event_digest"] = compute_event_digest(env1)
        env2 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=1, payload=create_payload(mem2),
                              producer="INGESTOR", previous_event_digest=None, recorded_at=now_iso())
        env2["event_digest"] = compute_event_digest(env2)
        p = self.data_dir / "events.jsonl"
        p.write_text(canonical_json(env1) + "\n" + canonical_json(env2) + "\n", encoding="utf-8")
        with self.assertRaises(RejectedError):
            self._reopen()

    def test_U3_duplicate_history_not_silently_skipped(self):
        ev, _ = self.append_memory()
        # 同 id 同 digest 的第二行（复制历史）-> REJECT_AS_DUPLICATE_HISTORY
        p = self.data_dir / "events.jsonl"
        p.write_text(canonical_json(ev) + "\n" + canonical_json(ev) + "\n", encoding="utf-8")
        with self.assertRaises(RejectedError):
            self._reopen()
        # 同 id 不同 digest（内容被改但 digest 自洽）-> CORRUPTION
        # （上一步 open 失败已自动释放所有权；覆盖写文件后再以新 writer 打开）
        ev_bad = dict(ev)
        ev_bad["payload"] = {"entity_type": "MEMORY", "entity_id": ev["payload"]["entity_id"],
                             "entity": make_memory(ev["payload"]["entity_id"], claim="被篡改")}
        ev_bad["event_digest"] = compute_event_digest(ev_bad)
        p.write_text(canonical_json(ev) + "\n" + canonical_json(ev_bad) + "\n", encoding="utf-8")
        with self.assertRaises(CorruptionError):
            self._reopen()

    def test_U_duplicate_entity_create_rejected(self):
        mem = make_memory()
        self.append_event(self.eng, "ENTITY_CREATED", create_payload(mem))
        with self.assertRaises(DuplicateEntityError):
            self.append_event(self.eng, "ENTITY_CREATED", create_payload(mem))
        self.assertEqual(len(self.journal_lines()), 1)

    # ======================================================================
    # Crash / Head C1-C4
    # ======================================================================
    def test_C1_missing_journal_head_rebuild(self):
        for _ in range(2):
            self.append_memory()
        (self.data_dir / "journal_head.json").unlink()
        eng2 = self._reopen()
        self.assertEqual(eng2.head["last_event_sequence"], 2)
        self.assertEqual(eng2.head["last_event_digest"], self.eng.head["last_event_digest"])
        self.assertTrue((self.data_dir / "journal_head.json").exists())  # 已重建落盘

    def test_C2_stale_journal_head_rebuild(self):
        for _ in range(3):
            self.append_memory()
        stale = self.eng.head  # seq=3
        stale["last_event_sequence"] = 1  # 人为回退 -> stale
        (self.data_dir / "journal_head.json").write_text(
            canonical_json(stale) + "\n", encoding="utf-8")
        eng2 = self._reopen()
        self.assertEqual(eng2.head["last_event_sequence"], 3)  # 链权威，head 重建

    def test_C3_corrupt_journal_head_rebuild(self):
        for _ in range(2):
            self.append_memory()
        (self.data_dir / "journal_head.json").write_text("{ 不是 JSON !!!", encoding="utf-8")
        eng2 = self._reopen()
        self.assertEqual(eng2.head["last_event_sequence"], 2)

    def test_C4_partial_json_tail_recovered(self):
        for _ in range(2):
            self.append_memory()
        # 模拟崩溃残留的半行
        with open(self.data_dir / "events.jsonl", "ab") as f:
            f.write(b'{"event_id": "EVT-partial-unfinished')
        eng2 = self._reopen()
        stats = eng2._open_stats
        self.assertEqual(len(eng2.journal.events), 2)
        self.assertEqual(eng2.head["last_event_sequence"], 2)
        self.assertEqual(len(self.journal_lines()), 2)  # 半行已被截断
        self.assertTrue(stats.get("events") == 2)

    def test_C4b_committed_partial_tail_is_corruption(self):
        for _ in range(2):
            self.append_memory()
        self.eng.create_checkpoint()  # event_count=2，两行全部 committed
        # 把第 2 行（committed）改成非法 JSON
        lines = self.journal_lines()
        lines[1] = '{"event_id": "EVT-"'
        (self.data_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(CorruptionError):
            self._reopen()  # committed 区域 partial/缺失 -> 禁止自动恢复

    # ======================================================================
    # Lifecycle L1-L6
    # ======================================================================
    def test_L1_create_entity_digest_D1(self):
        ev, mem = self.append_memory()
        stored = self.eng.state.get(mem["memory_id"])[1]
        d1 = stored["entity_digest"]
        self.assertRegex(d1, r"^[a-f0-9]{64}$")
        self.assertEqual(d1, entity_digest_of(stored).hex())

    def test_L2_lifecycle_update_digest_D2(self):
        ev, mem = self.append_memory()
        self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                          update_payload(mem["memory_id"], {"status": "SUPERSEDED"}))
        stored = self.eng.state.get(mem["memory_id"])[1]
        d2 = stored["entity_digest"]
        self.assertEqual(stored["status"], "SUPERSEDED")
        self.assertEqual(d2, entity_digest_of(stored).hex())

    def test_L3_D1_ne_D2(self):
        ev, mem = self.append_memory()
        d1 = self.eng.state.get(mem["memory_id"])[1]["entity_digest"]
        self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                          update_payload(mem["memory_id"], {"status": "SUPERSEDED"}))
        d2 = self.eng.state.get(mem["memory_id"])[1]["entity_digest"]
        self.assertNotEqual(d1, d2)

    def test_L4_D2_verifies(self):
        ev, mem = self.append_memory()
        self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                          update_payload(mem["memory_id"], {"freshness_status": "STALE"}))
        stored = self.eng.state.get(mem["memory_id"])[1]
        self.assertEqual(stored["entity_digest"], entity_digest_of(stored).hex())  # D2 verifies PASS

    def test_L5_changes_entity_digest_rejected(self):
        ev, mem = self.append_memory()
        with self.assertRaises(EnvelopeError):
            self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                              update_payload(mem["memory_id"], {"entity_digest": "0" * 64}))
        self.assertEqual(len(self.journal_lines()), 1)  # 未落盘

    def test_L6_substantive_field_update_rejected(self):
        ev, mem = self.append_memory()
        with self.assertRaises(EnvelopeError):
            self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                              update_payload(mem["memory_id"], {"claim": "偷改内容"}))
        # 非法生命周期迁移同样拒绝：ACTIVE -> DISPUTED 合法，但 DISPUTED -> REJECTED 不存在
        with self.assertRaises(EnvelopeError):
            self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                              update_payload(mem["memory_id"], {"status": "REJECTED"}))
        # 不存在的实体
        with self.assertRaises(StateError):
            self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                              update_payload("MEM-" + ulid(), {"status": "SUPERSEDED"}))
        self.assertEqual(len(self.journal_lines()), 1)

    def test_L_replay_twice_identical_digest(self):
        ev, mem = self.append_memory()
        self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                          update_payload(mem["memory_id"], {"status": "SUPERSEDED"}))
        digest_a = self.eng.state.aggregate_digest()
        eng2 = self._reopen()  # 同一事件流重放第二遍
        self.assertEqual(eng2.state.aggregate_digest(), digest_a)  # 确定性：两轮结果一致

    # ======================================================================
    # Checkpoint P1-P7
    # ======================================================================
    def test_P1_genesis_checkpoint(self):
        for _ in range(3):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        for field in ("checkpoint_id", "created_at", "schema_version", "event_schema_version",
                      "previous_checkpoint_digest", "last_event_id", "last_event_digest",
                      "last_event_sequence", "event_count", "state_digest", "stream_id",
                      "checkpoint_digest"):
            self.assertIn(field, cp)
        self.assertIsNone(cp["previous_checkpoint_digest"])
        self.assertEqual(cp["event_count"], 3)
        self.assertEqual(cp["last_event_sequence"], 3)
        self.assertEqual(cp["stream_id"], "canonical-main")
        self.assertEqual(cp["schema_version"], "0.1")

    def test_P2_checkpoint_digest_deterministic(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        preimage = {k: v for k, v in cp.items() if k != "checkpoint_digest"}
        self.assertEqual(jcs_sha256_hex(preimage), cp["checkpoint_digest"])

    def test_P3_canonical_revision_format(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        rev = self.eng.canonical_revision()
        self.assertEqual(rev, "journal:" + cp["checkpoint_digest"])
        self.assertRegex(rev, r"^journal:[a-f0-9]{64}$")  # 满足冻结 REV1 pattern

    def test_P4_checkpoint_survives_reload(self):
        for _ in range(3):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        eng2 = self._reopen()
        latest = eng2.checkpoints.latest
        self.assertEqual(latest["checkpoint_id"], cp["checkpoint_id"])
        self.assertEqual(latest["checkpoint_digest"], cp["checkpoint_digest"])
        self.assertEqual(eng2.canonical_revision(), "journal:" + cp["checkpoint_digest"])

    def test_P5_stale_missing_checkpoint_head_rebuild(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        (self.data_dir / "checkpoint_head.json").unlink()  # missing
        eng2 = self._reopen()
        self.assertEqual(eng2.checkpoints.latest["checkpoint_digest"], cp["checkpoint_digest"])
        self.assertTrue((self.data_dir / "checkpoint_head.json").exists())  # 已重建
        # corrupt head
        eng2.close()
        (self.data_dir / "checkpoint_head.json").write_text("garbage", encoding="utf-8")
        eng3 = self._reopen()
        self.assertEqual(eng3.checkpoints.latest["checkpoint_digest"], cp["checkpoint_digest"])

    def test_P6_checkpoint_links_previous(self):
        for _ in range(3):
            self.append_memory()
        cp1 = self.eng.create_checkpoint()
        for _ in range(2):
            self.append_memory()
        cp2 = self.eng.create_checkpoint()
        self.assertEqual(cp2["previous_checkpoint_digest"], cp1["checkpoint_digest"])
        self.assertEqual(cp2["event_count"], 5)

    def test_P7_state_digest_matches_rebuilt_state(self):
        for _ in range(3):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        # 当前内存状态
        self.assertEqual(self.eng.state.aggregate_digest(), cp["state_digest"])
        # 重新 open：全量重放重建 -> 必须匹配（open 内部校验，不抛即通过）
        eng2 = self._reopen()
        self.assertEqual(eng2.state.aggregate_digest(), cp["state_digest"])

    def test_P_checkpoint_temp_cleanup(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        # 模拟崩溃残留 temp（从未 rename 成功 = 未提交，允许清理）
        cp_dir = self.data_dir / "checkpoints"
        (cp_dir / ("checkpoint-%s.json.tmp-9999" % cp["checkpoint_id"])).write_text(
            '{"partial": true', encoding="utf-8")
        eng2 = self._reopen()
        self.assertEqual(eng2.checkpoints.latest["checkpoint_digest"], cp["checkpoint_digest"])
        self.assertFalse((cp_dir / ("checkpoint-%s.json.tmp-9999" % cp["checkpoint_id"])).exists())

    # ======================================================================
    # Failure F1-F5
    # ======================================================================
    def test_F1_bad_previous_event_digest_rejected(self):
        ev1, mem1 = self.append_memory()
        mem2 = make_memory()
        env2 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=2, payload=create_payload(mem2),
                              producer="INGESTOR", previous_event_digest="0" * 64,
                              recorded_at=now_iso())
        env2["event_digest"] = compute_event_digest(env2)
        with open(self.data_dir / "events.jsonl", "ab") as f:
            f.write((canonical_json(env2) + "\n").encode("utf-8"))
        with self.assertRaises(CorruptionError):
            self._reopen()  # previous_event_digest 链断裂

    def test_F2_sequence_gap_rejected(self):
        mem1, mem2 = make_memory(), make_memory()
        env1 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=1, payload=create_payload(mem1),
                              producer="INGESTOR", previous_event_digest=None, recorded_at=now_iso())
        env1["event_digest"] = compute_event_digest(env1)
        env3 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=3, payload=create_payload(mem2),
                              producer="INGESTOR", previous_event_digest=env1["event_digest"],
                              recorded_at=now_iso())
        env3["event_digest"] = compute_event_digest(env3)
        (self.data_dir / "events.jsonl").write_text(
            canonical_json(env1) + "\n" + canonical_json(env3) + "\n", encoding="utf-8")
        with self.assertRaises(CorruptionError):
            self._reopen()  # sequence 缺口

    def _rewrite_checkpoint_field(self, field, new_value):
        """修改最新 checkpoint 的某字段并重算 digest（保持文件自洽）。"""
        cp_dir = self.data_dir / "checkpoints"
        for name in os.listdir(str(cp_dir)):
            if not name.endswith(".json"):
                continue
            path = cp_dir / name
            record = json.loads(path.read_text(encoding="utf-8"))
            record[field] = new_value
            record["checkpoint_digest"] = jcs_sha256_hex(
                {k: v for k, v in record.items() if k != "checkpoint_digest"})
            path.write_text(canonical_json(record) + "\n", encoding="utf-8")

    def test_F3_checkpoint_state_digest_mismatch_rejected(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        self._rewrite_checkpoint_field("state_digest", "0" * 64)
        with self.assertRaises(StateMismatchError):
            self._reopen()

    def test_F4_checkpoint_last_event_digest_mismatch_rejected(self):
        for _ in range(2):
            self.append_memory()
        cp = self.eng.create_checkpoint()
        self._rewrite_checkpoint_field("last_event_digest", "1" * 64)
        with self.assertRaises(CheckpointMismatchError):
            self._reopen()

    def test_F5_competing_checkpoint_children_ambiguous(self):
        for _ in range(3):
            self.append_memory()
        cp1 = self.eng.create_checkpoint()
        head = self.eng.head
        # 手动构造两个合法后继 checkpoint（previous = cp1.digest）
        for suffix in ("A", "B"):
            record = {
                "checkpoint_id": "CHK-" + ulid(),
                "created_at": now_iso(),
                "schema_version": "0.1",
                "event_schema_version": "0.1",
                "previous_checkpoint_digest": cp1["checkpoint_digest"],
                "last_event_id": head["last_event_id"],
                "last_event_digest": head["last_event_digest"],
                "last_event_sequence": head["last_event_sequence"],
                "event_count": head["last_event_sequence"],
                "state_digest": cp1["state_digest"],
                "stream_id": "canonical-main",
            }
            record["checkpoint_digest"] = jcs_sha256_hex(
                {k: v for k, v in record.items() if k != "checkpoint_digest"})
            (self.data_dir / "checkpoints" / ("checkpoint-fork-%s.json" % suffix)).write_text(
                canonical_json(record) + "\n", encoding="utf-8")
        with self.assertRaises(AmbiguousBranchError):
            self._reopen()  # 禁止自动选最长/最新 -> STOP

    # ======================================================================
    # Determinism（任务书 §17）
    # ======================================================================
    def test_determinism_same_prefix_same_identity(self):
        # Runtime A：append N 事件 -> checkpoint X
        for i in range(3):
            self.append_memory(claim="memory-%d" % i)
        ev_u, mem_u = self.append_memory()
        ev_upd = self.append_event(self.eng, "ENTITY_LIFECYCLE_UPDATED",
                                   update_payload(mem_u["memory_id"], {"status": "SUPERSEDED"}))
        cpA = self.eng.create_checkpoint()

        # Fresh Runtime B：empty -> 读同一 journal -> 验证链 -> 重建 state -> 重算身份
        engB = self._reopen()
        self.assertEqual(engB.journal.last_event["event_digest"], ev_upd["event_digest"])
        self.assertEqual(engB.state.aggregate_digest(), cpA["state_digest"])
        # 已有 checkpoint：digest 重算与存储完全一致（确定性字段范围）
        self.assertEqual(engB.checkpoints.latest["checkpoint_digest"], cpA["checkpoint_digest"])
        # 新建 checkpoint：state_digest / last_event_digest 必须相同；
        # checkpoint_id / created_at 参与 digest -> checkpoint_digest 天然不同（不允许要求相同）
        cpB_new = engB.create_checkpoint()
        self.assertEqual(cpB_new["state_digest"], cpA["state_digest"])
        self.assertEqual(cpB_new["last_event_digest"], cpA["last_event_digest"])
        self.assertNotEqual(cpB_new["checkpoint_digest"], cpA["checkpoint_digest"])

    # ======================================================================
    # 契约固定向量 oracle（H4 VECTOR-1/2，与 schema validator G4/G5 一致）
    # ======================================================================
    def test_contract_fixed_vectors(self):
        world_path = Path(__file__).resolve().parents[2] / "tests" / "schema" / "fixtures" / "valid" / "world-asof.json"
        world = json.loads(world_path.read_text(encoding="utf-8"))
        mem = next(m for m in world["memories"]
                   if m["memory_id"] == "MEM-5NMGJYX32CGYYNQDC4JAETZSNY")
        dec = next(d for d in world["decisions"]
                   if d["decision_id"] == "DEC-01KZMGFFHG8FZQ9KZPMTVDR28M")
        # VECTOR-1：entity digest
        self.assertEqual(entity_digest_of(mem).hex(),
                         "cc8285448603ab34438d1eac196bd9d4e6f5ed5ff95195c1419ee9351d368e5a")
        # VECTOR-2：aggregate digest（经 CanonicalState + H4，含输入顺序无关性）
        st = CanonicalState()
        st.apply_event("ENTITY_CREATED",
                       {"entity_type": "MEMORY", "entity_id": mem["memory_id"], "entity": mem})
        st.apply_event("ENTITY_CREATED",
                       {"entity_type": "DECISION", "entity_id": dec["decision_id"], "entity": dec})
        agg = st.aggregate_digest()
        self.assertEqual(agg, "6d5e4056bc7a798c0474371535606ba9e2842bd14ee984b4e91d0f250da0a276")

    # ======================================================================
    # 平台耐久性（如实报告）
    # ======================================================================
    def test_durability_report_honest(self):
        report = self.eng.durability_report()
        self.assertIn(report["directory_fsync"], ("AVAILABLE", "NOT_AVAILABLE_ON_THIS_PLATFORM"))
        self.assertEqual(report["power_loss_durability"], "BEST_EFFORT_NOT_PROVEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
