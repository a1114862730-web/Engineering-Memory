"""GOAL-EMH-2 FTS5 Discovery — Final Room Scope Closure（F1/F2 验收测试）。

F1 NESTED_RELATION_ROOM_SCOPE（NR1-NR10）：
  Relation 完整 scope 由 _resolve_entity_rooms 递归表达：
  rooms(Relation) = rooms(from_entity) ∪ rooms(to_entity)，多层嵌套保持完整
  transitive Room requirement。endpoint missing / scope 不可解析 / Relation
  环 / 超最大深度一律 UNRESOLVED -> 不索引（fail-closed，绝不返回部分 room
  set）。直接检查 search_document_rooms 派生 room set，不只检查搜索结果。
  注：冻结 relation.schema.json 的 from/to_entity_type 枚举不含 RELATION，
  嵌套 Relation 无法经 Journal 创建；NR 测试以测试专用 fixture 直接注入
  canonical_entities（合法 digest + 投影 state_digest 重算，投影保持健康），
  完整走 FTS rebuild/sync/search 管线，Journal 与 Schema 均不触碰。

F2 RELATION_LIFECYCLE_FIELD_MISMATCH（RLN1-RLN8）：
  Frozen relation.schema.json lifecycle field = status；runtime 此前误用
  relation_status。修正后 LIFECYCLE_WHITELIST/STATUS_TRANSITIONS 的 RELATION
  key = status，relation_status 停止接受。

回归：现有 208 个 runtime 测试必须继续全 PASS（本文件之外的套件另行运行）。
R1/R2 既有测试（RL1-RL8 / RS1-RS10）原样保留。
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.envelope import EnvelopeError, LIFECYCLE_WHITELIST, STATUS_TRANSITIONS
from runtime.fts5_discovery import (
    FTS_HEALTH_CURRENT_AT_PROJECTION,
    FTS_HEALTH_REBUILD_REQUIRED,
)
from runtime.ids import ulid
from runtime.jcs import canonical_json
from runtime.schema_gate import SchemaGate
from runtime.state import entity_digest_of
from tests.runtime.test_fts5_discovery import (
    FtsBase,
    make_memory,
    make_provenance,
    make_relation,
    make_room,
)


# ======================================================================
# R1 — ROOM Lifecycle Runtime Fix（canonical field = status）
# ======================================================================
class RoomLifecycleRuntimeTest(FtsBase):
    """R1：ROOM lifecycle change key = status（对齐冻结 schema），room_status 停用。"""

    def _append_active_room(self, title="boundary-rl-room", description="RL 验证房间"):
        rid = "ROOM-" + ulid()
        ev = self.append("ROOM", make_room(
            room_id=rid, room_type="PROJECT", status="ACTIVE",
            title=title, project_id="project:boundary", description=description,
            default_detail_search=True))
        return rid, ev

    def test_RL1_create_active_room_through_journal(self):
        # 真实 Journal 事件创建 ACTIVE Room -> 引擎状态持有 + 全量冻结 schema gate
        rid, ev = self._append_active_room()
        self.assertEqual(ev["payload"]["entity_type"], "ROOM")
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "ACTIVE")
        SchemaGate().validate_entity("ROOM", entity)

    def test_RL2_lifecycle_update_status_active_to_closed(self):
        rid, _ = self._append_active_room()
        ev2 = self.append_update("ROOM", rid, {"status": "CLOSED"})
        self.assertEqual(ev2["payload"]["changes"], {"status": "CLOSED"})
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "CLOSED")

    def test_RL3_resulting_room_passes_full_frozen_schema_gate(self):
        rid, _ = self._append_active_room()
        self.append_update("ROOM", rid, {"status": "CLOSED"})
        _, entity = self.eng.state.get(rid)
        # resulting-state 必须通过 FULL 冻结 schema（lifecycle field = status）
        SchemaGate().validate_entity("ROOM", entity)
        self.assertEqual(entity["status"], "CLOSED")

    def test_RL4_entity_digest_recomputed(self):
        rid, _ = self._append_active_room()
        _, before = self.eng.state.get(rid)
        digest_before = before["entity_digest"]
        self.append_update("ROOM", rid, {"status": "CLOSED"})
        _, after = self.eng.state.get(rid)
        self.assertNotEqual(after["entity_digest"], digest_before)
        # 重算 digest == H1（preimage 排除 entity_digest 自身）
        self.assertEqual(after["entity_digest"], entity_digest_of(after).hex())

    def test_RL5_projection_receives_closed_state(self):
        rid, ev1 = self._append_active_room()
        ev2 = self.append_update("ROOM", rid, {"status": "CLOSED"})
        self.proj.apply_event(ev1)
        self.proj.apply_event(ev2)
        row = self.proj.get_entity(rid)
        self.assertEqual(json.loads(row["canonical_json"])["status"], "CLOSED")

    def test_RL6_fts_incremental_sync_updates_room_status_metadata(self):
        rid, ev1 = self._append_active_room()
        self.proj.apply_event(ev1)
        fts = self.fts()
        fts.rebuild()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["room_status"], "ACTIVE")
        ev2 = self.append_update("ROOM", rid, {"status": "CLOSED"})
        self.proj.apply_event(ev2)
        # 实体内容（digest）已变而 FTS 未同步 -> 诚实报 REBUILD_REQUIRED（同 S3
        # 防御语义），sync 后恢复 CURRENT 并更新 room_status metadata
        self.assertEqual(fts.health(), FTS_HEALTH_REBUILD_REQUIRED)
        fts.sync()  # 增量同步 -> room_status metadata 更新
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["room_status"], "CLOSED")
        self.assertEqual(docs[rid]["lifecycle_status"], "CLOSED")
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def _closed_scene(self, title="boundary-rl-detail"):
        """ACTIVE room + room 内 1 条 memory，Journal/Projection/FTS 全就绪。"""
        rid, ev1 = self._append_active_room(title=title)
        mid = "MEM-" + ulid()
        ev2 = self.append("MEMORY", make_memory(
            memory_id=mid, room_id=rid, claim="boundary-rl-memory-detail",
            provenance_refs=["PROV-" + ulid()]))
        cp = self.eng.create_checkpoint()
        self.apply_all([ev1, ev2])
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        return rid, mid, fts

    def test_RL7_default_search_no_closed_room_detail(self):
        rid, mid, fts = self._closed_scene()
        # CLOSED 前：默认 scope 可发现 room 自身与 room 内 detail
        self.assertIn(rid, self.candidate_ids(fts.search("boundary-rl-detail")))
        self.assertIn(mid, self.candidate_ids(fts.search("boundary-rl-memory-detail")))
        # Journal lifecycle CLOSED -> Projection -> FTS sync
        ev3 = self.append_update("ROOM", rid, {"status": "CLOSED"})
        self.proj.apply_event(ev3)
        fts.sync()
        # 默认 scope 不再返回 CLOSED Room detail（room 自身 + room 内实体）
        self.assertNotIn(rid, self.candidate_ids(fts.search("boundary-rl-detail")))
        self.assertNotIn(mid, self.candidate_ids(fts.search("boundary-rl-memory-detail")))

    def test_RL8_explicit_closed_room_scope_returns_it(self):
        rid, mid, fts = self._closed_scene()
        self.append_update("ROOM", rid, {"status": "CLOSED"})
        self.proj.apply_event(self.eng.last_event)
        fts.sync()
        # 显式允许 CLOSED Room -> detail 重新返回（room 自身 + room 内实体）
        r = fts.search("boundary-rl-detail", allowed_room_scope=[rid])
        self.assertIn(rid, self.candidate_ids(r))
        r = fts.search("boundary-rl-memory-detail", allowed_room_scope=[rid])
        self.assertIn(mid, self.candidate_ids(r))

    def test_room_status_change_key_rejected(self):
        # 停止接受旧键 room_status（删除/不再 whitelist / 无迁移规则）
        rid, _ = self._append_active_room()
        with self.assertRaises(EnvelopeError):
            self.append_update("ROOM", rid, {"room_status": "CLOSED"})
        with self.assertRaises(EnvelopeError):
            self.append_update("ROOM", rid, {"status": "CLOSED", "room_status": "ARCHIVED"})
        self.assertEqual(LIFECYCLE_WHITELIST["ROOM"], {"status"})
        self.assertIn(("ROOM", "status"), STATUS_TRANSITIONS)
        self.assertNotIn(("ROOM", "room_status"), STATUS_TRANSITIONS)

    def test_RL_end_to_end_lifecycle_chain(self):
        # 真实链（任务强制，不许用"直接创建 CLOSED Room fixture"证明）：
        # ACTIVE Room -> Journal lifecycle CLOSED -> Projection -> FTS sync
        # -> default scope disappearance -> explicit CLOSED scope reappearance
        rid = "ROOM-" + ulid()
        ev1 = self.append("ROOM", make_room(
            room_id=rid, status="ACTIVE", title="boundary-chain-room",
            description="边界链路房间", default_detail_search=True))
        mid = "MEM-" + ulid()
        ev2 = self.append("MEMORY", make_memory(
            memory_id=mid, room_id=rid, claim="boundary-chain-memory",
            provenance_refs=["PROV-" + ulid()]))
        cp = self.eng.create_checkpoint()
        self.apply_all([ev1, ev2])
        self.proj.bind_checkpoint(cp)
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)
        fts = self.fts()
        fts.rebuild()
        # ACTIVE 阶段：默认 scope 可见
        self.assertIn(rid, self.candidate_ids(fts.search("boundary-chain-room")))
        self.assertIn(mid, self.candidate_ids(fts.search("boundary-chain-memory")))
        # Journal lifecycle CLOSED（真实事件，契约 ACTIVE->CLOSED 迁移）
        ev3 = self.append_update("ROOM", rid, {"status": "CLOSED"})
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "CLOSED")
        SchemaGate().validate_entity("ROOM", entity)
        self.assertEqual(entity["entity_digest"], entity_digest_of(entity).hex())
        # Projection 接收 CLOSED
        self.proj.apply_event(ev3)
        row = self.proj.get_entity(rid)
        self.assertEqual(json.loads(row["canonical_json"])["status"], "CLOSED")
        # FTS 增量 sync
        fts.sync()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        # 默认 scope 消失（room 自身 + room 内 detail）
        self.assertNotIn(rid, self.candidate_ids(fts.search("boundary-chain-room")))
        self.assertNotIn(mid, self.candidate_ids(fts.search("boundary-chain-memory")))
        # 显式 CLOSED scope 重现
        r = fts.search("boundary-chain-memory", allowed_room_scope=[rid])
        self.assertIn(mid, self.candidate_ids(r))
        r = fts.search("boundary-chain-room", allowed_room_scope=[rid])
        self.assertIn(rid, self.candidate_ids(r))
        # room_status metadata 经增量 sync 更新
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["room_status"], "CLOSED")
        # 全程投影完整性保持（绑定校验在 ev3 前；之后按当前 head 校验）
        ok, errors = self.proj.verify()
        self.assertTrue(ok, errors)


# ======================================================================
# R2 — Cross-Room Relation Scope（双端点 required Room set）
# ======================================================================
class RelationCrossRoomScopeTest(FtsBase):
    """R2：RELATION required set = rooms(from) ∪ rooms(to)；fail-closed 不索引。"""

    def _scene_ac(self):
        """ACTIVE room + CLOSED room + 各自 1 条 memory；返回事件列表。"""
        ids = self.ids
        ids["room_a"] = "ROOM-" + ulid()
        ids["room_c"] = "ROOM-" + ulid()
        evs = [
            self.append("ROOM", make_room(
                room_id=ids["room_a"], room_type="PROJECT", status="ACTIVE",
                title="boundary-rs-active", default_detail_search=True)),
            self.append("ROOM", make_room(
                room_id=ids["room_c"], room_type="PROJECT", status="CLOSED",
                title="boundary-rs-closed", default_detail_search=False,
                closed_at="2026-07-01")),
        ]
        ids["mem_a"] = "MEM-" + ulid()
        ids["mem_c"] = "MEM-" + ulid()
        evs += [
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_a"], room_id=ids["room_a"], claim="boundary-rs-mem-a",
                provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_c"], room_id=ids["room_c"], claim="boundary-rs-mem-c",
                provenance_refs=["PROV-" + ulid()])),
        ]
        return evs

    def _append_relation(self, from_type, from_id, to_type, to_id):
        return self.append("RELATION", make_relation(
            from_entity_type=from_type, from_entity_id=from_id,
            relation_type="SUPERSEDES", to_entity_type=to_type, to_entity_id=to_id,
            provenance_refs=["PROV-" + ulid()]))

    def _build(self, evs, rel_evs):
        cp = self.eng.create_checkpoint()
        self.apply_all(evs + rel_evs)
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        return fts

    def test_RS1_relation_same_active_room_default_returned(self):
        rid = "ROOM-" + ulid()
        m1, m2 = "MEM-" + ulid(), "MEM-" + ulid()
        evs = [
            self.append("ROOM", make_room(
                room_id=rid, status="ACTIVE", title="boundary-rs1-room",
                default_detail_search=True)),
            self.append("MEMORY", make_memory(
                memory_id=m1, room_id=rid, claim="boundary-rs1-m1",
                provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=m2, room_id=rid, claim="boundary-rs1-m2",
                provenance_refs=["PROV-" + ulid()])),
        ]
        rel_ev = self._append_relation("MEMORY", m1, "MEMORY", m2)
        fts = self._build(evs, [rel_ev])
        # A->A 同 ACTIVE room：required={a} ⊆ 默认 scope -> 返回
        r = fts.search("SUPERSEDES")
        self.assertIn(rel_ev["payload"]["entity_id"], self.candidate_ids(r))

    def test_RS2_relation_global_to_active_returned(self):
        g = "ROOM-" + ulid()
        a = "ROOM-" + ulid()
        p = "PROV-" + ulid()
        m = "MEM-" + ulid()
        evs = [
            self.append("ROOM", make_room(
                room_id=g, room_type="GLOBAL", status="ALWAYS", title="boundary-rs2-global",
                default_detail_search=True)),
            self.append("ROOM", make_room(
                room_id=a, room_type="PROJECT", status="ACTIVE", title="boundary-rs2-active",
                default_detail_search=True)),
            self.append("PROVENANCE", make_provenance(
                provenance_id=p, room_scope="GLOBAL", source_ref="boundary-rs2-prov")),
            self.append("MEMORY", make_memory(
                memory_id=m, room_id=a, claim="boundary-rs2-mem", provenance_refs=[p])),
        ]
        rel_ev = self._append_relation("PROVENANCE", p, "MEMORY", m)
        fts = self._build(evs, [rel_ev])
        rel_id = rel_ev["payload"]["entity_id"]
        # GLOBAL -> ACTIVE：GLOBAL（豁免）+ ACTIVE ⊆ 默认 scope -> 返回
        r = fts.search("SUPERSEDES")
        self.assertIn(rel_id, self.candidate_ids(r))
        # 派生表机械多行：GLOBAL room id + ACTIVE room id（非逗号字符串）
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(set(docs[rel_id]["room_ids"]), {g, a})
        rows = fts._conn.execute(
            "SELECT room_id FROM search_document_rooms WHERE entity_id=? ORDER BY room_id",
            (rel_id,)).fetchall()
        self.assertEqual([r[0] for r in rows], sorted([g, a]))

    def test_RS3_active_to_closed_default_not_returned(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_a"], "MEMORY", self.ids["mem_c"])
        fts = self._build(evs, [rel_ev])
        # ACTIVE -> CLOSED：required={a, c}，c ∉ 默认 scope -> 不返回
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])

    def test_RS4_same_relation_explicit_active_plus_closed_returned(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_a"], "MEMORY", self.ids["mem_c"])
        fts = self._build(evs, [rel_ev])
        rel_id = rel_ev["payload"]["entity_id"]
        # 同一 relation：显式允许 ACTIVE+CLOSED -> 返回
        r = fts.search("SUPERSEDES",
                       allowed_room_scope=[self.ids["room_a"], self.ids["room_c"]])
        self.assertIn(rel_id, self.candidate_ids(r))
        # 仅允许 ACTIVE -> 仍不返回（证明不是"允许任一端点"）
        r = fts.search("SUPERSEDES", allowed_room_scope=[self.ids["room_a"]])
        self.assertNotIn(rel_id, self.candidate_ids(r))

    def test_RS5_closed_to_active_default_not_returned(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_c"], "MEMORY", self.ids["mem_a"])
        fts = self._build(evs, [rel_ev])
        # CLOSED -> ACTIVE：required={c, a}，与 from 方向无关 -> 默认不返回
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])

    def test_RS6_closed_to_closed_default_not_returned(self):
        c1, c2 = "ROOM-" + ulid(), "ROOM-" + ulid()
        m1, m2 = "MEM-" + ulid(), "MEM-" + ulid()
        evs = [
            self.append("ROOM", make_room(
                room_id=c1, status="CLOSED", title="boundary-rs6-c1",
                default_detail_search=False, closed_at="2026-07-01")),
            self.append("ROOM", make_room(
                room_id=c2, status="CLOSED", title="boundary-rs6-c2",
                default_detail_search=False, closed_at="2026-07-01")),
            self.append("MEMORY", make_memory(
                memory_id=m1, room_id=c1, claim="boundary-rs6-m1",
                provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=m2, room_id=c2, claim="boundary-rs6-m2",
                provenance_refs=["PROV-" + ulid()])),
        ]
        rel_ev = self._append_relation("MEMORY", m1, "MEMORY", m2)
        fts = self._build(evs, [rel_ev])
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])

    def test_RS7_unresolved_endpoint_fail_closed_not_indexed(self):
        evs = self._scene_ac()
        missing_from = "MEM-" + ulid()
        missing_to = "MEM-" + ulid()
        endpoint_evs = [
            self.append("MEMORY", make_memory(
                memory_id=missing_from, room_id=self.ids["room_a"],
                claim="boundary-rs7-projection-missing-from",
                provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=missing_to, room_id=self.ids["room_a"],
                claim="boundary-rs7-projection-missing-to",
                provenance_refs=["PROV-" + ulid()])),
        ]
        # 两端先真实进入 Canonical；Relation create gate 不接受 dangling endpoint。
        self.assertTrue(self.eng.state.has(missing_from))
        self.assertTrue(self.eng.state.has(missing_to))
        rel1 = self._append_relation(
            "MEMORY", missing_from, "MEMORY", self.ids["mem_a"])
        rel2 = self._append_relation(
            "MEMORY", self.ids["mem_a"], "MEMORY", missing_to)
        self.apply_all(evs + endpoint_evs + [rel1, rel2])

        # 测试专用 Projection 故障 fixture：模拟两个已存在 canonical endpoint
        # 在 read projection 中丢失。Relation 本身是合法 Journal 事件；只在临时
        # SQLite projection 删除端点行并重算 H4，以保留 FTS fail-closed 防线测试。
        self.proj._conn.executemany(
            "DELETE FROM canonical_entities WHERE entity_id=?",
            ((missing_from,), (missing_to,)),
        )
        self.proj._conn.execute(
            "UPDATE projection_metadata SET state_digest=? WHERE id=1",
            (self.proj.state_digest(),),
        )
        self.assertTrue(self.eng.state.has(missing_from))
        self.assertTrue(self.eng.state.has(missing_to))
        self.assertIsNone(self.proj.get_entity(missing_from))
        self.assertIsNone(self.proj.get_entity(missing_to))
        ok, errors = self.proj.verify()
        self.assertTrue(ok, errors)

        fts = self.fts()
        fts.rebuild()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertNotIn(rel1["payload"]["entity_id"], docs)
        self.assertNotIn(rel2["payload"]["entity_id"], docs)
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)

    def test_RS8_rebuild_preserves_identical_multi_room_scope(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_a"], "MEMORY", self.ids["mem_c"])
        fts = self._build(evs, [rel_ev])
        rel_id = rel_ev["payload"]["entity_id"]
        docs1 = {d["entity_id"]: d for d in fts.indexed_entities()}
        scope1 = docs1[rel_id]["room_ids"]
        self.assertEqual(set(scope1), {self.ids["room_a"], self.ids["room_c"]})
        # room_scope 展示保持 from 端单值语义
        self.assertEqual(docs1[rel_id]["room_scope"], self.ids["room_a"])
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        docs2 = {d["entity_id"]: d for d in fts_b.indexed_entities()}
        self.assertEqual(docs2[rel_id]["room_ids"], scope1)
        r = fts_b.search("SUPERSEDES",
                         allowed_room_scope=[self.ids["room_a"], self.ids["room_c"]])
        self.assertIn(rel_id, self.candidate_ids(r))
        ok, errors = fts_b.verify()
        self.assertTrue(ok, errors)

    def test_RS9_incremental_relation_indexing_preserves_scope(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_a"], "MEMORY", self.ids["mem_c"])
        cp = self.eng.create_checkpoint()
        self.apply_all(evs + [rel_ev])
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.create()
        fts.sync()
        rel_id = rel_ev["payload"]["entity_id"]
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(set(docs[rel_id]["room_ids"]),
                         {self.ids["room_a"], self.ids["room_c"]})
        # 增量追加：新 memory + 反向 relation（CLOSED->ACTIVE）-> sync
        m3 = "MEM-" + ulid()
        ev_m3 = self.append("MEMORY", make_memory(
            memory_id=m3, room_id=self.ids["room_a"], claim="boundary-rs9-m3",
            provenance_refs=["PROV-" + ulid()]))
        ev_rel2 = self._append_relation("MEMORY", self.ids["mem_c"], "MEMORY", m3)
        self.proj.apply_event(ev_m3)
        self.proj.apply_event(ev_rel2)
        fts.sync()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        # 原 relation scope 保持；新 relation 增量索引正确解析双端点
        self.assertEqual(set(docs[rel_id]["room_ids"]),
                         {self.ids["room_a"], self.ids["room_c"]})
        self.assertEqual(set(docs[ev_rel2["payload"]["entity_id"]]["room_ids"]),
                         {self.ids["room_a"], self.ids["room_c"]})
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)

    def test_RS10_fts_rebuild_does_not_alter_projection_or_journal(self):
        evs = self._scene_ac()
        rel_ev = self._append_relation("MEMORY", self.ids["mem_a"], "MEMORY", self.ids["mem_c"])
        cp = self.eng.create_checkpoint()
        self.apply_all(evs + [rel_ev])
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        proj_before = self.projection_snapshot()
        journal_before = self.journal_file_hashes()
        # 模拟 room scope 派生表损坏 -> health REBUILD_REQUIRED -> rebuild 修复
        fts._conn.execute("DELETE FROM search_document_rooms")
        self.assertEqual(fts.health(), FTS_HEALTH_REBUILD_REQUIRED)
        fts.rebuild()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(set(docs[rel_ev["payload"]["entity_id"]]["room_ids"]),
                         {self.ids["room_a"], self.ids["room_c"]})
        # Room scope repair 绝不触碰 Projection / Journal
        self.assertEqual(proj_before, self.projection_snapshot())
        self.assertEqual(journal_before, self.journal_file_hashes())
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)


# ======================================================================
# F1 — Nested Relation Room-Set Resolution（递归 transitive Room requirement）
# ======================================================================
class RelationNestedScopeTest(FtsBase):
    """F1：多层嵌套 Relation 完整 transitive Room scope（NR1-NR10）。

    冻结 relation.schema.json 端点枚举不含 RELATION -> 嵌套 Relation 无法经
    Journal 创建；本类以测试专用 fixture 直接注入 canonical_entities（合法
    digest + 投影 state_digest 重算，投影保持健康），完整走 FTS 管线。
    """

    def _scene(self):
        """A(ACTIVE) + C(CLOSED) + mem_a/mem_c（Journal 路径）；返回事件列表。"""
        ids = self.ids
        ids["room_a"] = "ROOM-" + ulid()
        ids["room_c"] = "ROOM-" + ulid()
        ids["mem_a"] = "MEM-" + ulid()
        ids["mem_c"] = "MEM-" + ulid()
        return [
            self.append("ROOM", make_room(
                room_id=ids["room_a"], room_type="PROJECT", status="ACTIVE",
                title="nested-rs-active", default_detail_search=True)),
            self.append("ROOM", make_room(
                room_id=ids["room_c"], room_type="PROJECT", status="CLOSED",
                title="nested-rs-closed", default_detail_search=False,
                closed_at="2026-07-01")),
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_a"], room_id=ids["room_a"],
                claim="nested-rs-mem-a", provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_c"], room_id=ids["room_c"],
                claim="nested-rs-mem-c", provenance_refs=["PROV-" + ulid()])),
        ]

    def _rel_entity(self, from_type, from_id, to_type, to_id, **kw):
        """构造 Relation dict（不 append；供注入 fixture 使用）。"""
        return make_relation(
            from_entity_type=from_type, from_entity_id=from_id,
            relation_type="SUPERSEDES", to_entity_type=to_type, to_entity_id=to_id,
            provenance_refs=["PROV-" + ulid()], **kw)

    def _inject_relations(self, relations):
        """测试专用 fixture：直接注入 canonical_entities + 投影 state_digest 重算。

        嵌套 Relation（端点=RELATION）被冻结 schema 拒绝，无法经 Journal
        创建；注入行带合法 entity_digest，state_digest 同步重算 -> 投影保持
        健康（CURRENT_UNCHECKPOINTED）。Journal / Schema 均不触碰。
        """
        seq = self.eng.last_event["sequence_number"]
        for entity in relations:
            entity["entity_digest"] = entity_digest_of(entity).hex()
            self.proj._conn.execute(
                "INSERT INTO canonical_entities (entity_id, entity_type,"
                " schema_version, canonical_json, entity_digest, created_sequence,"
                " updated_sequence) VALUES (?, 'RELATION', '0.1', ?, ?, ?, ?)",
                (entity["relation_id"], canonical_json(entity),
                 entity["entity_digest"], seq, seq))
        self.proj._conn.execute(
            "UPDATE projection_metadata SET state_digest=? WHERE id=1",
            (self.proj.state_digest(),))

    def _build_nested(self, evs, relations):
        """apply 事件 -> 注入嵌套 Relation -> FTS rebuild。

        不 bind checkpoint：注入行已改变 state_digest，checkpoint 绑定条件
        不成立；FTS 层不要求绑定（投影 health = CURRENT_UNCHECKPOINTED 合法）。
        """
        self.apply_all(evs)
        self._inject_relations(relations)
        fts = self.fts()
        fts.rebuild()
        return fts

    def _room_set(self, fts, entity_id):
        """直接读 search_document_rooms 派生 room set（机械检查，不只查搜索结果）。"""
        rows = fts._conn.execute(
            "SELECT room_id FROM search_document_rooms WHERE entity_id=? ORDER BY room_id",
            (entity_id,)).fetchall()
        return tuple(r[0] for r in rows)

    def test_NR1_nested_relation_default_scope_not_returned(self):
        evs = self._scene()
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "MEMORY", self.ids["mem_c"])
        rel2 = self._rel_entity("RELATION", rel1["relation_id"],
                                "MEMORY", self.ids["mem_a"])
        fts = self._build_nested(evs, [rel1, rel2])
        # 直接检查派生 room set：REL-2 = rooms(REL-1) ∪ rooms(mem_a) = {a, c}
        # ——完整 transitive（不是单值 / 不是部分集合）
        self.assertEqual(set(self._room_set(fts, rel2["relation_id"])),
                         {self.ids["room_a"], self.ids["room_c"]})
        self.assertEqual(set(self._room_set(fts, rel1["relation_id"])),
                         {self.ids["room_a"], self.ids["room_c"]})
        # 默认 scope（仅 ACTIVE A）：required {a, c} ⊄ {a} -> REL-2 不返回
        r = fts.search("SUPERSEDES")
        self.assertNotIn(rel2["relation_id"], self.candidate_ids(r))
        self.assertNotIn(rel1["relation_id"], self.candidate_ids(r))

    def test_NR2_same_graph_explicit_a_plus_c_returned(self):
        evs = self._scene()
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "MEMORY", self.ids["mem_c"])
        rel2 = self._rel_entity("RELATION", rel1["relation_id"],
                                "MEMORY", self.ids["mem_a"])
        fts = self._build_nested(evs, [rel1, rel2])
        rel2_id = rel2["relation_id"]
        # 同一图：显式允许 A+C -> 返回；仅允许 A -> 仍不返回（不是"允许任一端点"）
        r = fts.search("SUPERSEDES",
                       allowed_room_scope=[self.ids["room_a"], self.ids["room_c"]])
        self.assertIn(rel2_id, self.candidate_ids(r))
        r = fts.search("SUPERSEDES", allowed_room_scope=[self.ids["room_a"]])
        self.assertNotIn(rel2_id, self.candidate_ids(r))

    def test_NR3_nested_relation_direction_reversed_default_not_returned(self):
        evs = self._scene()
        # REL-1 方向反转：CLOSED-C -> ACTIVE-A；REL-2 嵌套在 to 端：ACTIVE-A -> REL-1
        rel1 = self._rel_entity("MEMORY", self.ids["mem_c"],
                                "MEMORY", self.ids["mem_a"])
        rel2 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "RELATION", rel1["relation_id"])
        fts = self._build_nested(evs, [rel1, rel2])
        rel2_id = rel2["relation_id"]
        self.assertEqual(set(self._room_set(fts, rel2_id)),
                         {self.ids["room_a"], self.ids["room_c"]})
        # 默认 scope 仍不返回（与嵌套方向无关）
        r = fts.search("SUPERSEDES")
        self.assertNotIn(rel2_id, self.candidate_ids(r))
        # 显式 A+C 返回（方向无关）
        r = fts.search("SUPERSEDES",
                       allowed_room_scope=[self.ids["room_a"], self.ids["room_c"]])
        self.assertIn(rel2_id, self.candidate_ids(r))

    def test_NR4_nested_relation_global_plus_active_allowed_returns(self):
        g = "ROOM-" + ulid()
        a = "ROOM-" + ulid()
        p = "PROV-" + ulid()
        m = "MEM-" + ulid()
        evs = [
            self.append("ROOM", make_room(
                room_id=g, room_type="GLOBAL", status="ALWAYS",
                title="nested-rs4-global", default_detail_search=True)),
            self.append("ROOM", make_room(
                room_id=a, room_type="PROJECT", status="ACTIVE",
                title="nested-rs4-active", default_detail_search=True)),
            self.append("PROVENANCE", make_provenance(
                provenance_id=p, room_scope="GLOBAL", source_ref="nested-rs4-prov")),
            self.append("MEMORY", make_memory(
                memory_id=m, room_id=a, claim="nested-rs4-mem", provenance_refs=[p])),
        ]
        rel1 = self._rel_entity("PROVENANCE", p, "MEMORY", m)
        rel2 = self._rel_entity("RELATION", rel1["relation_id"], "MEMORY", m)
        fts = self._build_nested(evs, [rel1, rel2])
        rel2_id = rel2["relation_id"]
        # 派生 set = {GLOBAL room, A}（room_scope="GLOBAL" 解析为 GLOBAL Room id）
        self.assertEqual(set(self._room_set(fts, rel2_id)), {g, a})
        # 默认 scope（GLOBAL + A）：GLOBAL 豁免 + A ⊆ 默认 -> 返回
        r = fts.search("SUPERSEDES")
        self.assertIn(rel2_id, self.candidate_ids(r))
        self.assertIn(rel1["relation_id"], self.candidate_ids(r))

    def test_NR5_three_level_nested_closed_at_deepest(self):
        evs = self._scene()
        b = "ROOM-" + ulid()
        mb = "MEM-" + ulid()
        evs += [
            self.append("ROOM", make_room(
                room_id=b, room_type="PROJECT", status="ACTIVE",
                title="nested-rs5-active-b", default_detail_search=True)),
            self.append("MEMORY", make_memory(
                memory_id=mb, room_id=b, claim="nested-rs5-mem-b",
                provenance_refs=["PROV-" + ulid()])),
        ]
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "MEMORY", self.ids["mem_c"])
        rel2 = self._rel_entity("RELATION", rel1["relation_id"], "MEMORY", mb)
        rel3 = self._rel_entity("RELATION", rel2["relation_id"],
                                "MEMORY", self.ids["mem_a"])
        fts = self._build_nested(evs, [rel1, rel2, rel3])
        rel3_id = rel3["relation_id"]
        # 三层嵌套传递闭包 {a, c, b}：最深层 CLOSED 端点仍保留在 required set
        self.assertEqual(set(self._room_set(fts, rel3_id)),
                         {self.ids["room_a"], self.ids["room_c"], b})
        # 默认 scope = {a, b}：c ∉ -> 最外层 REL-3 不返回
        r = fts.search("SUPERSEDES")
        self.assertNotIn(rel3_id, self.candidate_ids(r))
        # 显式 A+B+C -> 返回
        r = fts.search("SUPERSEDES",
                       allowed_room_scope=[self.ids["room_a"], self.ids["room_c"], b])
        self.assertIn(rel3_id, self.candidate_ids(r))

    def test_NR6_relation_cycle_fail_closed(self):
        evs = self._scene()
        rel_b_id = "REL-" + ulid()
        rel_a = self._rel_entity("RELATION", rel_b_id,
                                 "MEMORY", self.ids["mem_a"],
                                 relation_id="REL-" + ulid())
        rel_b = self._rel_entity("RELATION", rel_a["relation_id"],
                                 "MEMORY", self.ids["mem_c"],
                                 relation_id=rel_b_id)
        fts = self._build_nested(evs, [rel_a, rel_b])
        # 环：REL-A -> REL-B -> REL-A -> fail closed——两者均不索引、无部分 room set
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertNotIn(rel_a["relation_id"], docs)
        self.assertNotIn(rel_b_id, docs)
        self.assertEqual(self._room_set(fts, rel_a["relation_id"]), ())
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)

    def test_NR7_unresolved_nested_endpoint_fail_closed(self):
        evs = self._scene()
        snap = "SNAP-" + ulid()
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"], "SNAPSHOT", snap)
        rel2 = self._rel_entity("RELATION", rel1["relation_id"],
                                "MEMORY", self.ids["mem_c"])
        fts = self._build_nested(evs, [rel1, rel2])
        # 嵌套端点不可解析 -> 整链 fail closed（REL-2 与 REL-1 均不索引）
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertNotIn(rel1["relation_id"], docs)
        self.assertNotIn(rel2["relation_id"], docs)
        r = fts.search("SUPERSEDES")
        self.assertEqual(self.candidate_ids(r), [])
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)

    def test_NR8_rebuild_preserves_identical_transitive_room_sets(self):
        evs = self._scene()
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "MEMORY", self.ids["mem_c"])
        rel2 = self._rel_entity("RELATION", rel1["relation_id"],
                                "MEMORY", self.ids["mem_a"])
        fts = self._build_nested(evs, [rel1, rel2])
        rel2_id = rel2["relation_id"]
        sets_before = {d["entity_id"]: d["room_ids"]
                       for d in fts.indexed_entities()}
        proj_before = self.projection_snapshot()
        journal_before = self.journal_file_hashes()
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        sets_after = {d["entity_id"]: d["room_ids"]
                      for d in fts_b.indexed_entities()}
        # rebuild 后 transitive room set 逐位一致
        self.assertEqual(sets_before[rel2_id], sets_after[rel2_id])
        self.assertEqual(set(sets_after[rel2_id]),
                         {self.ids["room_a"], self.ids["room_c"]})
        # FTS rebuild 绝不触碰 Projection / Journal
        self.assertEqual(proj_before, self.projection_snapshot())
        self.assertEqual(journal_before, self.journal_file_hashes())
        ok, errors = fts_b.verify()
        self.assertTrue(ok, errors)

    def test_NR9_incremental_sync_preserves_identical_transitive_room_sets(self):
        evs = self._scene()
        rel1 = self._rel_entity("MEMORY", self.ids["mem_a"],
                                "MEMORY", self.ids["mem_c"])
        rel2 = self._rel_entity("RELATION", rel1["relation_id"],
                                "MEMORY", self.ids["mem_a"])
        self.apply_all(evs)
        self._inject_relations([rel1, rel2])
        fts = self.fts()
        fts.create()
        fts.sync()  # 增量路径（空索引 -> 差异同步）
        self.assertEqual(set(self._room_set(fts, rel2["relation_id"])),
                         {self.ids["room_a"], self.ids["room_c"]})
        # 增量追加新嵌套 Relation（Journal 事件 + 注入）-> sync 后闭包保持
        b = "ROOM-" + ulid()
        mb = "MEM-" + ulid()
        ev_room = self.append("ROOM", make_room(
            room_id=b, room_type="PROJECT", status="ACTIVE",
            title="nested-rs9-active-b", default_detail_search=True))
        ev_mem = self.append("MEMORY", make_memory(
            memory_id=mb, room_id=b, claim="nested-rs9-mem-b",
            provenance_refs=["PROV-" + ulid()]))
        self.proj.apply_event(ev_room)
        self.proj.apply_event(ev_mem)
        rel3 = self._rel_entity("RELATION", rel2["relation_id"], "MEMORY", mb)
        self._inject_relations([rel3])
        fts.sync()
        self.assertEqual(set(self._room_set(fts, rel3["relation_id"])),
                         {self.ids["room_a"], self.ids["room_c"], b})
        # 原 relation 的 room set 保持不变
        self.assertEqual(set(self._room_set(fts, rel2["relation_id"])),
                         {self.ids["room_a"], self.ids["room_c"]})
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)

    def test_NR10_maximum_recursion_exceeded_fail_closed(self):
        evs = self._scene()
        relations = []
        prev = self.ids["mem_a"]
        for i in range(8):  # 8 层嵌套链：外层解析深度超过 _MAX_ROOM_RESOLVE_DEPTH
            rel = self._rel_entity("RELATION", prev, "MEMORY", self.ids["mem_c"])
            relations.append(rel)
            prev = rel["relation_id"]
        fts = self._build_nested(evs, relations)
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        # 超深外层 fail closed 不索引（无部分 room set）；深度内的基座正常解析
        self.assertNotIn(relations[-1]["relation_id"], docs)  # 最外层（超深）
        self.assertNotIn(relations[-2]["relation_id"], docs)  # 次外层（超深）
        self.assertIn(relations[0]["relation_id"], docs)      # 基座 Relation
        self.assertEqual(set(docs[relations[0]["relation_id"]]["room_ids"]),
                         {self.ids["room_a"], self.ids["room_c"]})
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)


# ======================================================================
# F2 — RELATION Lifecycle Runtime Field Fix（canonical field = status）
# ======================================================================
class RelationLifecycleRuntimeTest(FtsBase):
    """F2：RELATION lifecycle change key = status（对齐冻结 relation.schema.json）。"""

    def _scene(self):
        """ACTIVE room + 2 memory（Journal 路径）；返回事件列表。"""
        ids = self.ids
        ids["room_a"] = "ROOM-" + ulid()
        ids["mem_a"] = "MEM-" + ulid()
        ids["mem_b"] = "MEM-" + ulid()
        return [
            self.append("ROOM", make_room(
                room_id=ids["room_a"], room_type="PROJECT", status="ACTIVE",
                title="rln-room", default_detail_search=True)),
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_a"], room_id=ids["room_a"],
                claim="rln-mem-a", provenance_refs=["PROV-" + ulid()])),
            self.append("MEMORY", make_memory(
                memory_id=ids["mem_b"], room_id=ids["room_a"],
                claim="rln-mem-b", provenance_refs=["PROV-" + ulid()])),
        ]

    def _append_relation(self):
        """通过 Journal 创建 RELATION（status=ACTIVE，冻结枚举 + 迁移表根状态）。"""
        ev = self.append("RELATION", make_relation(
            from_entity_type="MEMORY", from_entity_id=self.ids["mem_a"],
            relation_type="SUPERSEDES", to_entity_type="MEMORY",
            to_entity_id=self.ids["mem_b"], status="ACTIVE",
            provenance_refs=["PROV-" + ulid()]))
        return ev["payload"]["entity_id"], ev

    def test_RLN1_create_relation_legal_initial_state_through_journal(self):
        evs = self._scene()
        rid, ev = self._append_relation()
        self.assertEqual(ev["payload"]["entity_type"], "RELATION")
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "ACTIVE")
        SchemaGate().validate_entity("RELATION", entity)

    def test_RLN2_lifecycle_transition_via_changes_status(self):
        evs = self._scene()
        rid, _ = self._append_relation()
        ev2 = self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        self.assertEqual(ev2["payload"]["changes"], {"status": "SUSPENDED"})
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "SUSPENDED")

    def test_RLN3_resulting_relation_passes_frozen_schema_gate(self):
        evs = self._scene()
        rid, _ = self._append_relation()
        self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        _, entity = self.eng.state.get(rid)
        # resulting-state 必须通过 FULL 冻结 schema（lifecycle field = status）
        SchemaGate().validate_entity("RELATION", entity)
        self.assertEqual(entity["status"], "SUSPENDED")

    def test_RLN4_entity_digest_recomputed_and_verifies(self):
        evs = self._scene()
        rid, _ = self._append_relation()
        _, before = self.eng.state.get(rid)
        digest_before = before["entity_digest"]
        self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        _, after = self.eng.state.get(rid)
        self.assertNotEqual(after["entity_digest"], digest_before)
        # 重算 digest == H1（preimage 排除 entity_digest 自身）
        self.assertEqual(after["entity_digest"], entity_digest_of(after).hex())

    def test_RLN5_projection_receives_new_relation_status(self):
        evs = self._scene()
        rid, ev1 = self._append_relation()
        ev2 = self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        self.apply_all(evs)
        self.proj.apply_event(ev1)
        self.proj.apply_event(ev2)
        row = self.proj.get_entity(rid)
        self.assertEqual(json.loads(row["canonical_json"])["status"], "SUSPENDED")

    def test_RLN6_fts_sync_receives_updated_lifecycle_status(self):
        evs = self._scene()
        rid, ev1 = self._append_relation()
        self.apply_all(evs + [ev1])
        fts = self.fts()
        fts.rebuild()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["lifecycle_status"], "ACTIVE")
        ev2 = self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        self.proj.apply_event(ev2)
        # 实体内容（digest）已变而 FTS 未同步 -> 诚实报 REBUILD_REQUIRED
        self.assertEqual(fts.health(), FTS_HEALTH_REBUILD_REQUIRED)
        fts.sync()  # 增量同步 -> lifecycle_status metadata 更新
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["lifecycle_status"], "SUSPENDED")
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def test_RLN7_relation_status_change_key_rejected(self):
        evs = self._scene()
        rid, _ = self._append_relation()
        # 停止接受旧键 relation_status（删除/不再 whitelist / 无迁移规则）
        with self.assertRaises(EnvelopeError):
            self.append_update("RELATION", rid, {"relation_status": "SUSPENDED"})
        with self.assertRaises(EnvelopeError):
            self.append_update("RELATION", rid, {"status": "SUSPENDED",
                                                 "relation_status": "INVALIDATED"})
        self.assertEqual(LIFECYCLE_WHITELIST["RELATION"], {"status", "valid_to"})
        self.assertIn(("RELATION", "status"), STATUS_TRANSITIONS)
        self.assertNotIn(("RELATION", "relation_status"), STATUS_TRANSITIONS)

    def test_RLN8_illegal_transition_no_append_no_sequence_consumed(self):
        evs = self._scene()
        rid, _ = self._append_relation()
        seq_before = self.eng.last_event["sequence_number"]
        journal_before = self.journal_file_hashes()
        # ACTIVE -> ACTIVE 不在迁移表（无自环）-> REJECT
        with self.assertRaises(EnvelopeError):
            self.append_update("RELATION", rid, {"status": "ACTIVE"})
        # ACTIVE -> CLOSED 不在 ACTIVE 出口集 -> REJECT
        with self.assertRaises(EnvelopeError):
            self.append_update("RELATION", rid, {"status": "CLOSED"})
        # 无 Journal append、无 sequence 消耗、状态未被污染
        self.assertEqual(self.eng.last_event["sequence_number"], seq_before)
        self.assertEqual(journal_before, self.journal_file_hashes())
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "ACTIVE")

    def test_RLN_end_to_end_lifecycle_chain(self):
        # 真实链：Journal create ACTIVE -> lifecycle SUSPENDED（changes.status）
        # -> SchemaGate -> digest -> Projection -> FTS sync -> lifecycle_status
        evs = self._scene()
        rid, ev1 = self._append_relation()
        cp = self.eng.create_checkpoint()
        self.apply_all(evs + [ev1])
        self.proj.bind_checkpoint(cp)
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)
        fts = self.fts()
        fts.rebuild()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["lifecycle_status"], "ACTIVE")
        # Journal lifecycle SUSPENDED（契约 ACTIVE -> SUSPENDED 迁移）
        ev2 = self.append_update("RELATION", rid, {"status": "SUSPENDED"})
        _, entity = self.eng.state.get(rid)
        self.assertEqual(entity["status"], "SUSPENDED")
        SchemaGate().validate_entity("RELATION", entity)
        self.assertEqual(entity["entity_digest"], entity_digest_of(entity).hex())
        # Projection 接收新 status
        self.proj.apply_event(ev2)
        row = self.proj.get_entity(rid)
        self.assertEqual(json.loads(row["canonical_json"])["status"], "SUSPENDED")
        # FTS 增量 sync 接收更新后的 lifecycle_status metadata
        fts.sync()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertEqual(docs[rid]["lifecycle_status"], "SUSPENDED")
        # 全程投影完整性保持
        ok, errors = self.proj.verify()
        self.assertTrue(ok, errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
