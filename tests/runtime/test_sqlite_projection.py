"""GOAL-EMH-2 SQLite Deterministic Projection v0.1 — 最低测试矩阵。

覆盖：
  Init      I1-I3     empty DB / projection schema version / EMPTY health
  Apply     A1-A6     ENTITY_CREATED / lifecycle update / metadata atomic / gap /
                      wrong previous digest / invalid resulting entity
  Integrity P1-P6     canonical_json roundtrip / entity_digest preserved / H4 state_digest /
                      bind success / wrong checkpoint state digest / wrong event digest
  Rebuild   R1-R4     delete DB -> rebuild / incremental == full rebuild / rebuild twice
                      deterministic / journal unchanged during rebuild
  Failure   F1-F4     transaction rollback / corrupt metadata / missing row /
                      arbitrary SQLite mutation
  Lag       L1-L3     CURRENT_AT_CHECKPOINT / LAGGING / catch-up
  Health    H1-H3     UNSUPPORTED_SCHEMA / CORRUPTED / EMPTY-with-journal
  Gate-G1   H1-H6     EMPTY / CURRENT_UNCHECKPOINTED / CURRENT_AT_CHECKPOINT /
                      binding 失效清除 / LAGGING / stale revision 不残留
  Gate-G2   C1-C5     双 applier 并存 / 同事件竞争单提交 / 顺序竞争无 stale /
                      锁超时原子性 / 竞争后确定性 state_digest
  E2E       §22       端到端：Journal -> Checkpoint X -> Projection A -> delete ->
                      fresh Projection B -> 同一 Journal 重放 -> 逻辑状态全等

运行：python -m unittest tests.runtime.test_sqlite_projection 或直接执行本文件
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.envelope import EnvelopeError, build_envelope, compute_event_digest
from runtime.ids import new_event_id, ulid
from runtime.jcs import canonical_json
from runtime.sqlite_projection import (
    HEALTH_CORRUPTED,
    HEALTH_CURRENT_AT_CHECKPOINT,
    HEALTH_CURRENT_UNCHECKPOINTED,
    HEALTH_EMPTY,
    HEALTH_LAGGING,
    HEALTH_REBUILD_REQUIRED,
    HEALTH_UNSUPPORTED_SCHEMA,
    PROJECTION_SCHEMA_VERSION,
    CheckpointBindingError,
    ProjectionError,
    ProjectionEventRejectedError,
    ProjectionPreviousDigestMismatchError,
    ProjectionSequenceMismatchError,
    ProjectionStateMismatchError,
    SQLiteProjection,
)

DB_FILENAME = "canonical_projection.sqlite3"


# ---------------------------------------------------------------------------
# 辅助构造（与 test_journal_engine 同构）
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


class SQLiteProjectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.eng = JournalEngine(str(self.data_dir))
        self.eng.open()
        self.proj = SQLiteProjection(str(self.data_dir))
        self.proj.create()
        self._extra_projs = []

    def tearDown(self):
        self.eng.close()
        for proj in self._extra_projs:
            proj.close()
        self.proj.close()
        self._tmp.cleanup()

    def make_projection(self, journal_mode="WAL"):
        """创建并登记额外投影（tearDown 统一关闭；Windows 文件句柄必须显式释放）。"""
        proj = SQLiteProjection(str(self.data_dir), journal_mode=journal_mode)
        proj.create()
        self._extra_projs.append(proj)
        return proj

    # ---- 工具 ----
    def append_memory(self, **kw):
        mem = make_memory(**kw)
        ev = self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
            payload=create_payload(mem))
        return ev, mem

    def append_update(self, memory_id, changes):
        return self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_LIFECYCLE_UPDATED",
            producer="INGESTOR", payload=update_payload(memory_id, changes))

    def build_journal(self, with_lifecycle=True):
        """append 事件序列到 Journal，返回 (events, checkpoint)。"""
        events = []
        for i in range(3):
            ev, _ = self.append_memory(claim="memory-%d" % i)
            events.append(ev)
        if with_lifecycle:
            ev_upd, _ = self.append_memory(claim="update-target")
            events.append(ev_upd)
            events.append(self.append_update(ev_upd["payload"]["entity_id"],
                                             {"status": "SUPERSEDED"}))
        cp = self.eng.create_checkpoint()
        return events, cp

    def apply_all(self, events):
        for ev in events:
            self.proj.apply_event(ev)

    def snapshot(self, proj):
        """逻辑投影状态快照（§22 验收比较对象）。"""
        meta = proj.metadata()
        return {
            "entities": [(r["entity_id"], r["entity_digest"], r["canonical_json"])
                         for r in proj.entities()],
            "state_digest": proj.state_digest(),
            "last_applied_sequence": meta["last_applied_sequence"],
            "last_event_digest": meta["last_event_digest"],
            "source_canonical_revision": meta["source_canonical_revision"],
        }

    def journal_file_hashes(self):
        """data_dir 内 Journal 内容文件（非 SQLite、非锁文件）的 sha256。

        跳过 writer.lock：Windows msvcrt.locking 锁定区域禁止其他句柄读取。
        """
        hashes = {}
        for name in sorted(os.listdir(self.data_dir)):
            path = self.data_dir / name
            if name.startswith(DB_FILENAME) or name == "writer.lock":
                continue
            if path.is_file():
                hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.is_dir() and name == "checkpoints":
                for cp_name in sorted(os.listdir(path)):
                    hashes["checkpoints/" + cp_name] = hashlib.sha256(
                        (path / cp_name).read_bytes()).hexdigest()
        return hashes

    def _sqlite_mutate(self, sql, *params):
        """测试钩子：直接对投影 DB 执行任意 SQL（F2-F4 篡改场景）。"""
        self.proj._conn.execute(sql, *params)

    # ======================================================================
    # Init I1-I3
    # ======================================================================
    def test_I1_create_empty_db(self):
        self.assertTrue((self.data_dir / DB_FILENAME).exists())
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 0)
        self.assertEqual(self.proj.entities(), [])
        self.assertEqual(self.proj.state_digest(), self.eng.state.aggregate_digest())

    def test_I2_projection_schema_version(self):
        meta = self.proj.metadata()
        self.assertEqual(meta["projection_schema_version"], PROJECTION_SCHEMA_VERSION)
        self.assertEqual(meta["projection_schema_version"], 1)  # SQLite 表结构版本
        self.assertEqual(meta["canonical_schema_version"], "0.1")  # canonical 0.1 独立于投影版本
        self.assertNotEqual(meta["projection_schema_version"],
                            meta["canonical_schema_version"])  # 二者绝不混淆

    def test_I3_empty_health_state(self):
        self.assertEqual(self.proj.health(), HEALTH_EMPTY)
        # Journal 已有事件但投影未 apply：投影仍为 EMPTY（未开始物化）
        self.append_memory()
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_EMPTY)

    # ======================================================================
    # Apply A1-A6
    # ======================================================================
    def test_A1_apply_entity_created(self):
        ev, mem = self.append_memory()
        self.proj.apply_event(ev)
        row = self.proj.get_entity(mem["memory_id"])
        self.assertIsNotNone(row)
        self.assertEqual(row["entity_type"], "MEMORY")
        self.assertEqual(row["schema_version"], "0.1")
        self.assertEqual(row["created_sequence"], 1)
        self.assertEqual(row["updated_sequence"], 1)
        entity = json.loads(row["canonical_json"])
        self.assertEqual(entity["memory_id"], mem["memory_id"])

    def test_A2_apply_lifecycle_update(self):
        ev, mem = self.append_memory()
        ev2 = self.append_update(mem["memory_id"], {"status": "SUPERSEDED"})
        self.proj.apply_event(ev)
        self.proj.apply_event(ev2)
        row = self.proj.get_entity(mem["memory_id"])
        entity = json.loads(row["canonical_json"])
        self.assertEqual(entity["status"], "SUPERSEDED")
        self.assertEqual(row["created_sequence"], 1)   # created 序列保留
        self.assertEqual(row["updated_sequence"], 2)   # updated 序列推进
        self.assertEqual(self.proj.entities().__len__(), 1)  # 同一行被 upsert

    def test_A3_metadata_advances_atomically(self):
        ev1, _ = self.append_memory(claim="m1")
        ev2, _ = self.append_memory(claim="m2")
        self.proj.apply_event(ev1)
        self.proj.apply_event(ev2)
        meta = self.proj.metadata()
        self.assertEqual(meta["last_applied_sequence"], 2)
        self.assertEqual(meta["last_event_id"], ev2["event_id"])
        self.assertEqual(meta["last_event_digest"], ev2["event_digest"])
        # state_digest 与实体集同步（metadata 是单一原子记录）
        self.assertEqual(meta["state_digest"], self.proj.state_digest())
        self.assertEqual(meta["state_digest"], self.eng.state.aggregate_digest())

    def test_A4_sequence_gap_rejected(self):
        ev1, _ = self.append_memory()
        self.proj.apply_event(ev1)
        mem2 = make_memory()
        env3 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=3, payload=create_payload(mem2),
                              producer="INGESTOR", previous_event_digest=ev1["event_digest"],
                              recorded_at=self.eng.last_event["recorded_at"])
        env3["event_digest"] = compute_event_digest(env3)
        with self.assertRaises(ProjectionSequenceMismatchError):
            self.proj.apply_event(env3)  # 期望 2 收到 3 -> STOP / REBUILD_REQUIRED
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 1)  # 未推进
        self.assertIsNone(self.proj.get_entity(mem2["memory_id"]))          # 未落库

    def test_A5_wrong_previous_digest_rejected(self):
        ev1, _ = self.append_memory()
        self.proj.apply_event(ev1)
        mem2 = make_memory()
        env2 = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                              sequence_number=2, payload=create_payload(mem2),
                              producer="INGESTOR", previous_event_digest="0" * 64,
                              recorded_at=self.eng.last_event["recorded_at"])
        env2["event_digest"] = compute_event_digest(env2)
        with self.assertRaises(ProjectionPreviousDigestMismatchError):
            self.proj.apply_event(env2)
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 1)

    def test_A6_invalid_resulting_entity_rejected(self):
        # envelope 合法但域逻辑拒绝（update 不存在的实体）-> 不落库
        bad_payload = update_payload("MEM-" + ulid(), {"status": "SUPERSEDED"})
        env = build_envelope(event_id=new_event_id(), event_type="ENTITY_LIFECYCLE_UPDATED",
                             sequence_number=1, payload=bad_payload, producer="INGESTOR",
                             previous_event_digest=None,
                             recorded_at="2026-08-11T00:00:00.000Z")
        env["event_digest"] = compute_event_digest(env)
        with self.assertRaises(ProjectionEventRejectedError):
            self.proj.apply_event(env)
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 0)

    # ======================================================================
    # Projection Integrity P1-P6
    # ======================================================================
    def test_P1_entity_canonical_json_roundtrip(self):
        ev, mem = self.append_memory()
        self.proj.apply_event(ev)
        row = self.proj.get_entity(mem["memory_id"])
        entity = json.loads(row["canonical_json"])
        # canonical_json 为 JCS 序列化，读回与内存 canonical entity 完全一致
        self.assertEqual(row["canonical_json"], canonical_json(entity))
        _, mem_entity = self.eng.state.get(mem["memory_id"])
        self.assertEqual(entity, mem_entity)

    def test_P2_entity_digest_preserved(self):
        ev, mem = self.append_memory()
        self.proj.apply_event(ev)
        row = self.proj.get_entity(mem["memory_id"])
        entity = json.loads(row["canonical_json"])
        _, mem_entity = self.eng.state.get(mem["memory_id"])
        self.assertEqual(row["entity_digest"], mem_entity["entity_digest"])
        self.assertEqual(row["entity_digest"], entity["entity_digest"])

    def test_P3_state_digest_equals_h4(self):
        events, _ = self.build_journal()
        self.apply_all(events)
        # 投影从 SQLite 读回计算的 H4 == CanonicalState H4 == journal 状态
        self.assertEqual(self.proj.state_digest(), self.eng.state.aggregate_digest())
        ok, errors = self.proj.verify()
        self.assertTrue(ok, errors)

    def test_P4_checkpoint_bind_success(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        result = self.proj.bind_checkpoint(cp)
        meta = self.proj.metadata()
        self.assertEqual(meta["source_checkpoint_digest"], cp["checkpoint_digest"])
        self.assertEqual(result["source_canonical_revision"], "journal:" + cp["checkpoint_digest"])
        self.assertEqual(meta["source_canonical_revision"], "journal:" + cp["checkpoint_digest"])
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)

    def test_P5_wrong_checkpoint_state_digest_rejected(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        bad = dict(cp)
        bad["state_digest"] = "0" * 64
        with self.assertRaises(ProjectionStateMismatchError):
            self.proj.bind_checkpoint(bad)  # PROJECTION_STATE_MISMATCH -> discard/rebuild
        self.assertIsNone(self.proj.metadata()["source_canonical_revision"])  # 未绑定

    def test_P6_wrong_checkpoint_event_digest_rejected(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        bad = dict(cp)
        bad["last_event_digest"] = "1" * 64
        with self.assertRaises(CheckpointBindingError):
            self.proj.bind_checkpoint(bad)
        self.assertIsNone(self.proj.metadata()["source_canonical_revision"])

    # ======================================================================
    # Rebuild R1-R4
    # ======================================================================
    def test_R1_delete_db_then_rebuild(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        before = self.snapshot(self.proj)
        self.proj.close()
        self.proj.discard()
        self.assertFalse((self.data_dir / DB_FILENAME).exists())
        # 完全全新的投影 B：create -> rebuild 同一 Journal 到同一 Checkpoint X
        proj_b = self.make_projection()
        proj_b.rebuild(events, cp)
        after = self.snapshot(proj_b)
        self.assertEqual(before, after)
        ok, errors = proj_b.verify(cp)
        self.assertTrue(ok, errors)

    def test_R2_incremental_equals_full_rebuild(self):
        events, cp = self.build_journal()
        # Projection A：逐事件 incremental apply
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        snap_a = self.snapshot(self.proj)
        self.proj.close()  # Windows：删除/重建投影文件前必须释放全部连接
        # Projection B：空库 full rebuild 1..N
        proj_b = self.make_projection()
        proj_b.rebuild(events, cp)
        snap_b = self.snapshot(proj_b)
        # 逻辑 entity set / entity_digest / state_digest / last_* / revision 全等
        self.assertEqual(snap_a, snap_b)
        self.assertEqual([r["entity_digest"] for r in self.proj.entities()],
                         [r["entity_digest"] for r in proj_b.entities()])

    def test_R3_rebuild_twice_deterministic(self):
        events, cp = self.build_journal()
        self.proj.close()  # 释放 setUp 连接，避免 Windows 文件占用
        proj_b = self.make_projection()
        proj_b.rebuild(events, cp)
        first = self.snapshot(proj_b)
        proj_b.discard()
        proj_b.create()
        proj_b.rebuild(events, cp)
        second = self.snapshot(proj_b)
        self.assertEqual(first, second)

    def test_R4_journal_unchanged_during_rebuild(self):
        events, cp = self.build_journal()
        hashes_before = self.journal_file_hashes()
        self.proj.close()  # 释放 setUp 连接，避免 Windows 文件占用
        proj_b = self.make_projection()
        proj_b.rebuild(events, cp)
        self.assertEqual(hashes_before, self.journal_file_hashes())
        # 且 SQLite 只新增了投影文件（Journal 目录不变）
        self.assertTrue((self.data_dir / DB_FILENAME).exists())

    # ======================================================================
    # Failure F1-F4
    # ======================================================================
    def test_F1_sqlite_transaction_rollback(self):
        ev, mem = self.append_memory()
        # 另一连接持有写锁（模拟并发写者 / 崩溃残留写事务）：
        # 投影 BEGIN IMMEDIATE 等待超时 -> 事务失败 -> 事件 = not applied
        self.proj._conn.execute("PRAGMA busy_timeout=200")
        blocker = sqlite3.connect(str(self.data_dir / DB_FILENAME))
        blocker.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ProjectionError):
                self.proj.apply_event(ev)
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 0)
        self.assertIsNone(self.proj.get_entity(mem["memory_id"]))
        # 锁释放后投影与已提交内容一致，可继续从 last_applied_sequence + 1 正常应用
        self.proj.apply_event(ev)
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 1)

    def test_F2_corrupt_projection_metadata_rebuild_required(self):
        ev, _ = self.append_memory()
        self.proj.apply_event(ev)
        self._sqlite_mutate("UPDATE projection_metadata SET last_applied_sequence = -7 WHERE id = 1")
        self.assertEqual(self.proj.health(), HEALTH_REBUILD_REQUIRED)
        # metadata 行整体缺失同样视为损坏
        self._sqlite_mutate("DELETE FROM projection_metadata")
        self.assertEqual(self.proj.health(), HEALTH_REBUILD_REQUIRED)

    def test_F3_missing_row_state_digest_mismatch(self):
        ev1, mem1 = self.append_memory(claim="a")
        ev2, _ = self.append_memory(claim="b")
        self.proj.apply_event(ev1)
        self.proj.apply_event(ev2)
        self._sqlite_mutate("DELETE FROM canonical_entities WHERE entity_id = ?", (mem1["memory_id"],))
        # 实体集与 metadata.state_digest 不再一致 -> REBUILD_REQUIRED
        self.assertEqual(self.proj.health(), HEALTH_REBUILD_REQUIRED)
        ok, errors = self.proj.verify()
        self.assertFalse(ok)
        self.assertTrue(any("state_digest" in e for e in errors))

    def test_F4_arbitrary_sqlite_mutation_detected(self):
        ev, mem = self.append_memory()
        self.proj.apply_event(ev)
        row = self.proj.get_entity(mem["memory_id"])
        entity = json.loads(row["canonical_json"])
        entity["claim"] = "被外部篡改"
        self._sqlite_mutate("UPDATE canonical_entities SET canonical_json = ? WHERE entity_id = ?",
                            (canonical_json(entity), mem["memory_id"]))
        # entity_digest 与内容不再一致 -> REBUILD_REQUIRED（不能修改 Journal 来迎合 SQLite）
        self.assertEqual(self.proj.health(), HEALTH_REBUILD_REQUIRED)
        ok, errors = self.proj.verify()
        self.assertFalse(ok)
        self.assertTrue(any("entity_digest" in e for e in errors))

    # ======================================================================
    # Lag L1-L3
    # ======================================================================
    def test_L1_projection_equals_checkpoint_current(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.assertEqual(self.proj.lag(self.eng.head), 0)
        self.assertEqual(self.proj.health(self.eng.head, self.eng.checkpoints.latest),
                         HEALTH_CURRENT_AT_CHECKPOINT)

    def test_L2_journal_ahead_lagging(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.append_memory(claim="journal-only")  # Journal Head 领先
        self.assertEqual(self.proj.lag(self.eng.head), 1)
        self.assertEqual(self.proj.health(self.eng.head, self.eng.checkpoints.latest),
                         HEALTH_LAGGING)

    def test_L3_apply_remaining_events_catch_up(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        ev_extra, _ = self.append_memory(claim="late")   # Journal 领先 1
        ev_upd = self.append_update(ev_extra["payload"]["entity_id"], {"status": "ARCHIVED"})
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_LAGGING)
        # 增量 apply 剩余事件 -> 与 Journal Head 同步 -> 当前状态
        self.proj.apply_event(ev_extra)
        self.proj.apply_event(ev_upd)
        self.assertEqual(self.proj.lag(self.eng.head), 0)
        # 与 Journal Head 同步但未重新绑定（binding 已被 apply 清除）
        # -> CURRENT_UNCHECKPOINTED，不得伪装 CURRENT_AT_CHECKPOINT
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)
        # 旧 binding 已清除（投影不再代表旧 checkpoint）
        self.assertIsNone(self.proj.metadata()["source_checkpoint_digest"])

    # ======================================================================
    # Health 附加状态
    # ======================================================================
    def test_H1_unsupported_schema(self):
        ev, _ = self.append_memory()
        self.proj.apply_event(ev)
        self._sqlite_mutate("UPDATE projection_metadata SET projection_schema_version = 99 WHERE id = 1")
        self.assertEqual(self.proj.health(), HEALTH_UNSUPPORTED_SCHEMA)
        self._sqlite_mutate("UPDATE projection_metadata SET projection_schema_version = 1,"
                            " canonical_schema_version = '9.9' WHERE id = 1")
        self.assertEqual(self.proj.health(), HEALTH_UNSUPPORTED_SCHEMA)

    def test_H2_corrupted_sqlite_file(self):
        self.proj.close()
        with open(self.data_dir / DB_FILENAME, "wb") as f:
            f.write(b"this is not a sqlite database file at all")
        self.assertEqual(self.proj.health(), HEALTH_CORRUPTED)

    def test_H3_binding_tamper_detected(self):
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self._sqlite_mutate("UPDATE projection_metadata SET state_digest = ? WHERE id = 1",
                            ("2" * 64,))
        self.assertEqual(self.proj.health(self.eng.head, self.eng.checkpoints.latest),
                         HEALTH_REBUILD_REQUIRED)

    # ======================================================================
    # G1 Gate：Checkpoint Binding / Health Semantics（H1-H6）
    # ======================================================================
    def test_G1_H1_empty_health(self):
        # 空投影 -> EMPTY（无论 Journal 是否有事件）
        self.append_memory()
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_EMPTY)

    def test_G1_H2_synced_but_never_bound(self):
        # 投影 == Journal Head 但从未 checkpoint binding
        # -> CURRENT_UNCHECKPOINTED，不得伪装 CURRENT_AT_CHECKPOINT
        events, _ = self.build_journal()
        self.apply_all(events)
        self.assertEqual(self.proj.lag(self.eng.head), 0)
        self.assertIsNone(self.proj.metadata()["source_checkpoint_digest"])
        self.assertIsNone(self.proj.metadata()["source_canonical_revision"])
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)

    def test_G1_H3_bound_checkpoint_current(self):
        # bind 验证过的 checkpoint（三条件成立）-> CURRENT_AT_CHECKPOINT
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.assertEqual(self.proj.health(self.eng.head, self.eng.checkpoints.latest),
                         HEALTH_CURRENT_AT_CHECKPOINT)

    def test_G1_H4_bind_then_apply_clears_binding(self):
        # bind CP-N 后成功 apply Event N+1 -> 当前 state != CP-N
        # -> binding 必须立即清除（source_checkpoint_digest / source_canonical_revision
        #    为 null）-> 同步且未绑定 -> CURRENT_UNCHECKPOINTED
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.assertIsNotNone(self.proj.metadata()["source_canonical_revision"])
        ev_extra, _ = self.append_memory(claim="beyond-bound")
        self.proj.apply_event(ev_extra)
        meta = self.proj.metadata()
        self.assertIsNone(meta["source_checkpoint_digest"])
        self.assertIsNone(meta["source_canonical_revision"])
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)

    def test_G1_H5_behind_journal_lagging(self):
        # 投影落后 Journal -> LAGGING（binding 保留但当前已滞后）
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.append_memory(claim="journal-ahead")
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_LAGGING)

    def test_G1_H6_stale_revision_never_survives_mutation(self):
        # 绑定后的任何 state mutation 都不得残留 source_canonical_revision：
        # 连续两次 mutation（create + lifecycle update）后旧 revision 必须仍为 null
        events, cp = self.build_journal()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        self.assertIsNotNone(self.proj.metadata()["source_canonical_revision"])
        ev1, mem = self.append_memory(claim="m1")
        self.proj.apply_event(ev1)
        ev2 = self.append_update(mem["memory_id"], {"status": "SUPERSEDED"})
        self.proj.apply_event(ev2)
        meta = self.proj.metadata()
        self.assertIsNone(meta["source_checkpoint_digest"])
        self.assertIsNone(meta["source_canonical_revision"])
        # 旧 revision 不再表示当前 state：health 不得谎报绑定
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)
        self.assertEqual(meta["state_digest"], self.eng.state.aggregate_digest())

    # ======================================================================
    # G2 Gate：Concurrent Projection Applier Serialization（C1-C5）
    # ======================================================================
    def test_G2_C1_two_instances_same_db(self):
        # Projection A/B 同 DB 并存：B 读到 A 已提交的实体与 metadata（WAL 多连接）
        ev, mem = self.append_memory()
        self.proj.apply_event(ev)
        B = self.make_projection()
        self.assertIsNotNone(B.get_entity(mem["memory_id"]))
        self.assertEqual(B.metadata()["last_applied_sequence"], 1)
        self.assertEqual(B.state_digest(), self.proj.state_digest())
        self.assertEqual(B.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)

    def test_G2_C2_same_event_race_only_one_commits(self):
        # A 已提交 Event N；B 同时尝试同一 Event N：写锁被 blocker 持有期间 B
        # 阻塞在 BEGIN IMMEDIATE，获得锁后必须从事务内重新读 metadata
        # （期望 N+1 收到 N）-> 明确 mismatch/reject，不基于 BEGIN 前的 stale
        # metadata 通过 -> 无双重 state transition
        ev1, _ = self.append_memory(claim="c2-1")
        ev2, _ = self.append_memory(claim="c2-2")
        self.proj.apply_event(ev1)
        self.proj.apply_event(ev2)   # A 已提交 ev2（last_applied=2）
        blocker = sqlite3.connect(str(self.data_dir / DB_FILENAME))
        blocker.execute("BEGIN IMMEDIATE")
        results = {}

        def worker():
            b = SQLiteProjection(str(self.data_dir))
            b.create()   # 幂等：表已存在；连接必须在工作线程内创建（check_same_thread）
            try:
                b.apply_event(ev2)
                results["outcome"] = "committed"
            except ProjectionSequenceMismatchError:
                results["outcome"] = "rejected"
            finally:
                b.close()

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.3)   # B 阻塞在 BEGIN IMMEDIATE（写锁被 blocker 持有）
        blocker.rollback()
        blocker.close()
        t.join(timeout=10)
        self.assertEqual(results["outcome"], "rejected")
        # 无双重 state transition：最终仍只有单次 Event 2 的状态
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 2)
        self.assertEqual(self.proj.entities().__len__(), 2)
        self.assertEqual(self.proj.state_digest(), self.eng.state.aggregate_digest())
        # B 的 in-memory 已回滚到已提交状态：新实例可正常应用后续事件
        ev3, _ = self.append_memory(claim="c2-3")
        results2 = {}

        def worker2():
            b = SQLiteProjection(str(self.data_dir))
            b.create()
            try:
                b.apply_event(ev3)
                results2["seq"] = b.metadata()["last_applied_sequence"]
            finally:
                b.close()

        t2 = threading.Thread(target=worker2)
        t2.start()
        t2.join(timeout=10)
        self.assertEqual(results2["seq"], 3)

    def test_G2_C3_sequential_event_race_no_stale_state(self):
        # A apply Event N（create X）；B 实例打开时内存 stale（未见过 N）但直接
        # apply Event N+1（update X）：必须在事务内基于 SQLite 最新状态重建后
        # 校验/应用，不得基于 stale 内存提前通过或错误拒绝
        ev1, mem = self.append_memory(claim="c3-x")
        ev2 = self.append_update(mem["memory_id"], {"status": "SUPERSEDED"})
        self.proj.apply_event(ev1)      # A 提交 N
        B = self.make_projection()      # B 打开时投影为空（stale 内存）
        B.apply_event(ev2)              # B 直接 apply N+1（更新 X）
        self.assertEqual(B.metadata()["last_applied_sequence"], 2)
        row = B.get_entity(mem["memory_id"])
        self.assertEqual(json.loads(row["canonical_json"])["status"], "SUPERSEDED")
        # 落后实例 A 重复 apply 已提交的 ev2：事务内读到 B 的提交（期望 N+2）
        # -> 必须明确 mismatch 拒绝（基于最新 metadata，不基于 stale 内存通过）
        with self.assertRaises(ProjectionSequenceMismatchError):
            self.proj.apply_event(ev2)
        # 双 applier 最终确定性一致：B 的并发竞争结果 == engine 单应用器结果
        self.assertEqual(B.state_digest(), self.eng.state.aggregate_digest())
        self.assertEqual(B.state_digest(), self.proj.state_digest())

    def test_G2_C4_lock_timeout_no_mutation(self):
        # SQLite BUSY/LOCK timeout：blocker 持写锁期间 B apply -> 超时失败
        # -> 无实体 mutation 提交 / metadata 不变 / in-memory 恢复（同一实例
        #    锁释放后重试成功，不基于脏内存重复/拒绝）
        ev1, mem1 = self.append_memory()
        blocker = sqlite3.connect(str(self.data_dir / DB_FILENAME))
        blocker.execute("BEGIN IMMEDIATE")
        results = {}

        def worker():
            b = SQLiteProjection(str(self.data_dir))
            try:
                b.create()
                b._conn.execute("PRAGMA busy_timeout=200")
                try:
                    b.apply_event(ev1)
                    results["outcome"] = "committed"
                except ProjectionError:
                    results["outcome"] = "rejected"
                    # 失败时点（B 已 ROLLBACK，blocker 仍持锁）：
                    # 无实体 mutation committed / metadata unchanged
                    results["db_unchanged"] = (
                        b.metadata()["last_applied_sequence"] == 0
                        and b.entities() == [])
                    # in-memory 已恢复：锁释放后同一实例重试必须成功
                    # （若内存未回滚，重试会因重复/脏状态抛错）
                    b._conn.execute("PRAGMA busy_timeout=5000")
                    b.apply_event(ev1)
                    results["retry_seq"] = b.metadata()["last_applied_sequence"]
            finally:
                b.close()

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.5)   # blocker 持锁 500ms > busy_timeout 200ms
        blocker.rollback()
        blocker.close()
        t.join(timeout=10)
        self.assertEqual(results["outcome"], "rejected")
        self.assertTrue(results["db_unchanged"])   # 超时失败：无实体变更 / metadata 未动
        self.assertEqual(results["retry_seq"], 1)  # in-memory 恢复 -> 同一实例重试成功
        # 最终只有 retry 的一次 state transition
        self.assertEqual(self.proj.metadata()["last_applied_sequence"], 1)
        self.assertEqual(self.proj.entities().__len__(), 1)
        self.assertEqual(self.proj.state_digest(), self.eng.state.aggregate_digest())

    def test_G2_C5_race_state_digest_matches_single_applier(self):
        # A/B 交错 apply（每个事件都是独立 BEGIN IMMEDIATE 事务，写锁串行化）：
        # 竞争后的最终 state_digest 必须 == 确定性单应用器结果（engine 顺序应用）
        events, _ = self.build_journal()
        B = self.make_projection()
        for i, ev in enumerate(events):
            (self.proj if i % 2 == 0 else B).apply_event(ev)
        self.assertEqual(self.proj.state_digest(), self.eng.state.aggregate_digest())
        self.assertEqual(B.state_digest(), self.proj.state_digest())
        self.assertEqual(B.metadata()["last_applied_sequence"], len(events))
        # 双实例最终 health 一致（同步、未绑定）
        self.assertEqual(self.proj.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)
        self.assertEqual(B.health(self.eng.head), HEALTH_CURRENT_UNCHECKPOINTED)

    # ======================================================================
    # SQLite 平台
    # ======================================================================
    def test_journal_mode_reported(self):
        self.assertIn(self.proj.journal_mode(), ("wal", "delete"))
        self.assertIn(self.proj._journal_mode, ("WAL", "DELETE"))

    def test_delete_journal_mode_full_cycle(self):
        self.proj.close()  # 释放 WAL 连接，避免混合 journal_mode 冲突
        proj_d = self.make_projection(journal_mode="DELETE")
        self.assertEqual(proj_d.journal_mode(), "delete")
        events, cp = self.build_journal()
        proj_d.apply_events(events)
        proj_d.bind_checkpoint(cp)
        ok, errors = proj_d.verify(cp)
        self.assertTrue(ok, errors)
        self.assertEqual(proj_d.state_digest(), self.eng.state.aggregate_digest())
        proj_d.discard()
        self.assertFalse((self.data_dir / DB_FILENAME).exists())
        proj_d.close()

    def test_invalid_journal_mode_rejected(self):
        with self.assertRaises(ProjectionError):
            SQLiteProjection(str(self.data_dir), journal_mode="MEMORY")

    # ======================================================================
    # §22 端到端真实验收：delete & rebuild
    # ======================================================================
    def test_end_to_end_delete_and_rebuild(self):
        # 1-3. Create Journal + append canonical events + Checkpoint X
        events, cp = self.build_journal(with_lifecycle=True)
        # 4-6. Build SQLite Projection A -> verify state_digest X
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)
        self.assertEqual(self.proj.state_digest(), cp["state_digest"])
        snap_a = self.snapshot(self.proj)
        # 7-9. close + DELETE Projection A
        self.proj.close()
        self.proj.discard()
        self.assertFalse((self.data_dir / DB_FILENAME).exists())
        # 10-13. 全新 SQLite Projection B -> replay 同一 Journal 到 Checkpoint X
        proj_b = self.make_projection()
        proj_b.rebuild(events, cp)
        ok, errors = proj_b.verify(cp)
        self.assertTrue(ok, errors)
        self.assertEqual(proj_b.state_digest(), cp["state_digest"])
        snap_b = self.snapshot(proj_b)
        # 14. 同一 canonical entity set / entity digests / H4 state_digest /
        #     last_event_digest / canonical_revision
        self.assertEqual(snap_a, snap_b)
        self.assertEqual(snap_b["source_canonical_revision"],
                         "journal:" + cp["checkpoint_digest"])
        # Journal 全程未变（rebuild 只读 Journal）
        self.assertEqual(len(events), self.eng.journal.last_event["sequence_number"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
