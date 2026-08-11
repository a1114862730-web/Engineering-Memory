"""GOAL-EMH-2 FTS5 Discovery Index v0.1 — 最低测试矩阵（§17 + §18 端到端）。

覆盖：
  Capability C1-C5   FTS5 真实建表 / tokenizer 可用性 / 中文 / 英文 / 标识符检索
  Extraction E1-E4   7 类实体确定性文档 / 非搜索字段排除 / 同实体同文档 /
                     文本修正经新实体+SUPERSEDES 反映
  Room       R1-R4   allowed room 命中 / 非授权 room 不泄露 / GLOBAL+ACTIVE 默认 /
                     CLOSED detail 仅显式允许才返回
  Sync       S1-S5   全量重建 / 增量更新 / digest 变化检测 stale / 落后 LAGGING /
                     FTS 失败不损坏 Projection
  Safety     Q1-Q6   纯文本 / 引号 / 括号 / 通配符 / OR/NEAR 字面化 / 畸形语法不崩溃
  Authority  A1-A4   不声明 current-answer / 历史实体仍可发现 / rank 不参与 authority /
                     uncheckpointed -> canonical_revision=null
  Rebuild    B1-B5   删除重建 / 语料确定性 / 查询等价 / canonical_entities 不变 /
                     Journal 不变
  E2E        §18     Journal -> Fresh Projection -> FTS A -> 查询 -> DELETE ->
                     FTS B（仅从 Projection 重建）-> 同查询全等

运行：python -m unittest tests.runtime.test_fts5_discovery 或直接执行本文件
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.envelope import ID_FIELD_BY_TYPE
from runtime.fts5_discovery import (
    FTS_HEALTH_CURRENT_AT_PROJECTION,
    FTS_HEALTH_EMPTY,
    FTS_HEALTH_LAGGING,
    FTS_HEALTH_REBUILD_REQUIRED,
    FTS_HEALTH_UNAVAILABLE,
    FTS_SCHEMA_VERSION,
    SEARCH_FIELD_POLICY,
    TOKENIZER_TRIGRAM,
    Fts5DiscoveryIndex,
    FtsIndexNotReadyError,
    FtsQueryError,
    FtsSyncError,
    FtsUnavailableError,
    probe_fts5_capability,
)
from runtime.ids import new_event_id, ulid
from runtime.sqlite_projection import (
    HEALTH_CURRENT_AT_CHECKPOINT,
    HEALTH_REBUILD_REQUIRED,
    SQLiteProjection,
)

FTS_FILENAME = "fts5_discovery.sqlite3"
DB_FILENAME = "canonical_projection.sqlite3"

TS = "2026-08-10T22:23:36+08:00"


# ---------------------------------------------------------------------------
# 实体构造（v0.1 冻结 schema 合法形态，对齐 tests/schema/fixtures/valid）
# ---------------------------------------------------------------------------

def make_room(room_id=None, room_type="PROJECT", status="ACTIVE", title="room",
              project_id="sandbox-alpha", description="房间描述", closed_at=None,
              archived_at=None, default_detail_search=True, legacy_ids=None,
              authority_scope="ROOM"):
    return {
        "room_id": room_id or "ROOM-" + ulid(),
        "room_type": room_type,
        "title": title,
        "status": status,
        "project_id": project_id,
        "parent_room_id": None,
        "description": description,
        "created_at": TS,
        "closed_at": closed_at,
        "archived_at": archived_at,
        "default_detail_search": default_detail_search,
        "catalog_discoverable": True,
        "summary_readable": True,
        "sensitivity_class": "PUBLIC",
        "authority_scope": authority_scope,
        "schema_version": "0.1",
        "legacy_ids": legacy_ids or [],
        "extensions": None,
    }


def make_memory(memory_id=None, room_id=None, claim="test memory", topics=None,
                status="ACTIVE", freshness="FRESH", **kw):
    base = {
        "memory_id": memory_id or "MEM-" + ulid(),
        "room_id": room_id or "ROOM-" + ulid(),
        "memory_type": "FACT",
        "claim": claim,
        "summary": None,
        "topics": topics or ["test"],
        "status": status,
        "freshness_status": freshness,
        "confidence": "HIGH",
        "authority_scope": "ROOM",
        "valid_from": "2026-01-01",
        "valid_to": None,
        "observed_at": "2026-01-01",
        "created_at": TS,
        "last_verified_at": None,
        "stale_since": None,
        "derived_from": [],
        "related_entities": [],
        "provenance_refs": ["PROV-" + ulid()],
        "promotion_state": "LOCAL",
        "sensitivity_class": "PUBLIC",
        "schema_version": "0.1",
        "legacy_ids": [],
        "extensions": None,
    }
    base.update(kw)
    return base


def make_decision(decision_id=None, room_id=None, title="decision", decision="裁定",
                  rationale="理由", status="ACTIVE", provenance_refs=None, **kw):
    base = {
        "decision_id": decision_id or "DEC-" + ulid(),
        "room_id": room_id or "ROOM-" + ulid(),
        "title": title,
        "decision": decision,
        "decision_status": status,
        "rationale": rationale,
        "alternatives_considered": [],
        "trigger_refs": [],
        "evidence_refs": provenance_refs or ["PROV-" + ulid()],
        "effective_from": "2026-07-01",
        "effective_to": None,
        "decided_at": "2026-06-28",
        "reviewed_at": None,
        "authority": "USER:zhang",
        "provenance_refs": provenance_refs or ["PROV-" + ulid()],
        "related_memories": [],
        "related_incidents": [],
        "schema_version": "0.1",
        "legacy_ids": [],
        "extensions": None,
    }
    base.update(kw)
    return base


def make_incident(incident_id=None, room_id=None, title="incident", description="描述",
                  status="RESOLVED", symptoms=None, provenance_refs=None, **kw):
    base = {
        "incident_id": incident_id or "INC-" + ulid(),
        "room_id": room_id or "ROOM-" + ulid(),
        "title": title,
        "description": description,
        "severity": "MAJOR",
        "started_at": "2026-08-09T14:00:00+08:00",
        "detected_at": "2026-08-09T14:30:00+08:00",
        "resolved_at": "2026-08-09T18:00:00+08:00",
        "status": status,
        "symptoms": symptoms or ["症状"],
        "impact": "影响描述",
        "root_cause": "根因",
        "evidence_refs": provenance_refs or ["PROV-" + ulid()],
        "triggered_decisions": [],
        "related_memories": [],
        "provenance_refs": provenance_refs or ["PROV-" + ulid()],
        "schema_version": "0.1",
        "legacy_ids": [],
        "extensions": None,
    }
    base.update(kw)
    return base


def make_provenance(provenance_id=None, room_scope="GLOBAL", source_ref="git://src",
                    source_locator=None, notes=None, source_type="GIT_COMMIT",
                    claim_domain="SOURCE", authority_level="OPERATIONAL_PRIMARY",
                    verification_status="VERIFIED", legacy_refs=None, **kw):
    base = {
        "provenance_id": provenance_id or "PROV-" + ulid(),
        "source_type": source_type,
        "source_ref": source_ref,
        "source_locator": source_locator,
        "source_revision": None,
        "source_timestamp": None,
        "captured_at": TS,
        "authority_level": authority_level,
        "claim_domain": claim_domain,
        "verification_status": verification_status,
        "content_hash": None,
        "room_scope": room_scope,
        "notes": notes,
        "schema_version": "0.1",
        "legacy_refs": legacy_refs or [],
        "extensions": None,
    }
    base.update(kw)
    return base


def make_relation(relation_id=None, from_entity_type="MEMORY", from_entity_id=None,
                  relation_type="SUPERSEDES", to_entity_type="MEMORY", to_entity_id=None,
                  provenance_refs=None, **kw):
    base = {
        "relation_id": relation_id or "REL-" + ulid(),
        "from_entity_type": from_entity_type,
        "from_entity_id": from_entity_id or "MEM-" + ulid(),
        "relation_type": relation_type,
        "to_entity_type": to_entity_type,
        "to_entity_id": to_entity_id or "MEM-" + ulid(),
        "status": "ACTIVE",
        "valid_from": "2026-06-15",
        "valid_to": None,
        "provenance_refs": provenance_refs or ["PROV-" + ulid()],
        "created_at": TS,
        "schema_version": "0.1",
        "extensions": None,
    }
    base.update(kw)
    return base


def make_promotion(promotion_id=None, source_room_id=None, target_room_id=None,
                   candidate_claim="候选声明", reason="理由", status="CANDIDATE",
                   source_entity_refs=None, provenance_refs=None, **kw):
    base = {
        "promotion_id": promotion_id or "PROMO-" + ulid(),
        "source_room_id": source_room_id or "ROOM-" + ulid(),
        "source_entity_refs": source_entity_refs or ["MEM-" + ulid()],
        "candidate_claim": candidate_claim,
        "reason": reason,
        "cross_project_evidence": None,
        "status": status,
        "reviewed_by": None,
        "reviewed_at": None,
        "review_refs": [],
        "target_room_id": target_room_id or "ROOM-" + ulid(),
        "promoted_entity_id": None,
        "provenance_refs": provenance_refs or ["PROV-" + ulid()],
        "schema_version": "0.1",
        "extensions": None,
    }
    base.update(kw)
    return base


class FtsBase(unittest.TestCase):
    """公共基类：engine + projection + FTS 索引生命周期管理。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.eng = JournalEngine(str(self.data_dir))
        self.eng.open()
        self.proj = SQLiteProjection(str(self.data_dir))
        self.proj.create()
        self.ids = {}
        self._fts = None
        self._fts_extra = []

    def tearDown(self):
        self.eng.close()
        for fts in self._fts_extra:
            fts.close()
        if self._fts is not None:
            self._fts.close()
        self.proj.close()
        self._tmp.cleanup()

    # ---- 工具 ----
    def make_index(self):
        """创建并登记额外 FTS 索引（tearDown 统一关闭；Windows 句柄显式释放）。"""
        fts = Fts5DiscoveryIndex(str(self.data_dir), projection=self.proj)
        self._fts_extra.append(fts)
        return fts

    def fts(self):
        if self._fts is None:
            self._fts = Fts5DiscoveryIndex(str(self.data_dir), projection=self.proj)
        return self._fts

    def append(self, entity_type, entity):
        ev = self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
            payload={"entity_type": entity_type,
                     "entity_id": entity[ID_FIELD_BY_TYPE[entity_type]], "entity": entity})
        return ev

    def append_update(self, entity_type, entity_id, changes):
        return self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_LIFECYCLE_UPDATED",
            producer="INGESTOR",
            payload={"entity_type": entity_type, "entity_id": entity_id,
                     "changes": changes})

    def journal_file_hashes(self):
        """data_dir 内 Journal 内容文件（非 SQLite、非锁文件）的 sha256。

        跳过 writer.lock：Windows msvcrt.locking 锁定区域禁止其他句柄读取。
        """
        hashes = {}
        for name in sorted(os.listdir(self.data_dir)):
            path = self.data_dir / name
            if name.startswith((DB_FILENAME, FTS_FILENAME)) or name == "writer.lock":
                continue
            if path.is_file():
                hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.is_dir() and name == "checkpoints":
                for cp_name in sorted(os.listdir(path)):
                    hashes["checkpoints/" + cp_name] = hashlib.sha256(
                        (path / cp_name).read_bytes()).hexdigest()
        return hashes

    def projection_snapshot(self):
        return {
            "entities": [(r["entity_id"], r["entity_digest"], r["canonical_json"])
                         for r in self.proj.entities()],
            "state_digest": self.proj.state_digest(),
            "metadata": {k: v for k, v in self.proj.metadata().items()},
        }

    def apply_all(self, events):
        for ev in events:
            self.proj.apply_event(ev)

    def bind_checkpoint(self):
        cp = self.eng.create_checkpoint()
        self.proj.bind_checkpoint(cp)
        return cp

    # ---- 中文语料（7 类实体全量；§18 验收语料）----
    def build_corpus(self, with_checkpoint=True):
        """构建中文检索语料 Journal；返回 (events, checkpoint)。"""
        events = []
        ids = self.ids
        # Rooms：GLOBAL + 2 个 ACTIVE + 1 个 CLOSED
        ids["room_global"] = "ROOM-" + ulid()
        ev = self.append("ROOM", make_room(
            room_id=ids["room_global"], room_type="GLOBAL", status="ALWAYS",
            title="GLOBAL 工程记忆", project_id=None, description="全局工程记忆库（跨项目）",
            default_detail_search=True, authority_scope="GLOBAL",
            legacy_ids=["GLOBAL", "project:sandbox-alpha"]))
        events.append(ev)
        ids["room_alpha"] = "ROOM-" + ulid()
        ev = self.append("ROOM", make_room(
            room_id=ids["room_alpha"], room_type="PROJECT", status="ACTIVE",
            title="sandbox-alpha", project_id="project:sandbox-alpha",
            description="沙箱 alpha 项目（当前活跃）",
            legacy_ids=["project:sandbox-alpha"]))
        events.append(ev)
        ids["room_beta"] = "ROOM-" + ulid()
        ev = self.append("ROOM", make_room(
            room_id=ids["room_beta"], room_type="PROJECT", status="ACTIVE",
            title="sandbox-beta", project_id="project:sandbox-beta",
            description="沙箱 beta 项目（活跃）",
            legacy_ids=["project:sandbox-beta"]))
        events.append(ev)
        ids["room_closed"] = "ROOM-" + ulid()
        ev = self.append("ROOM", make_room(
            room_id=ids["room_closed"], room_type="PROJECT", status="CLOSED",
            title="sandbox-closed", project_id="project:sandbox-closed",
            description="已关闭项目（detail 退出默认检索）",
            closed_at="2026-07-31", default_detail_search=False,
            legacy_ids=["project:sandbox-closed"]))
        events.append(ev)
        # Provenance：3 个（room_scope 分别指向 alpha / GLOBAL / beta）
        ids["prov_alpha"] = "PROV-" + ulid()
        ev = self.append("PROVENANCE", make_provenance(
            provenance_id=ids["prov_alpha"], room_scope=ids["room_alpha"],
            source_type="USER_RULING", source_ref="user-ruling://2026-06-15/relax-approval",
            source_locator="审批规则.md:12", notes="审批规则人工裁定来源",
            authority_level="AUTHORITATIVE_RULING", claim_domain="POLICY"))
        events.append(ev)
        ids["prov_global"] = "PROV-" + ulid()
        ev = self.append("PROVENANCE", make_provenance(
            provenance_id=ids["prov_global"], room_scope="GLOBAL",
            source_ref="git://quant-research-workbench", source_locator="README.md",
            notes="GLOBAL 项目状态来源"))
        events.append(ev)
        ids["prov_beta"] = "PROV-" + ulid()
        ev = self.append("PROVENANCE", make_provenance(
            provenance_id=ids["prov_beta"], room_scope=ids["room_beta"],
            source_type="TEST_RESULT", source_ref="tests://sqlite-projection",
            notes="事务恢复 运行状态 测试结果来源", claim_domain="RUNTIME"))
        events.append(ev)
        provs = [ids["prov_alpha"], ids["prov_global"], ids["prov_beta"]]
        # Memory：中文验收短语 4 条 + 标识符 1 条 + 历史 2 条 + CLOSED room 1 条
        ids["mem_approval"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_approval"], room_id=ids["room_alpha"],
            claim="审批规则：柜体配置变更需人工审批后方可部署",
            topics=["审批规则", "柜体配置"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["mem_status"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_status"], room_id=ids["room_alpha"],
            claim="运行状态：事务恢复完成后进入正常运行状态",
            topics=["运行状态"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["mem_cabinet"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_cabinet"], room_id=ids["room_alpha"],
            claim="柜体配置：机柜部署需遵守柜体配置规范",
            topics=["柜体配置"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["mem_recovery"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_recovery"], room_id=ids["room_beta"],
            claim="事务恢复：崩溃后由日志重放保证事务恢复",
            topics=["事务恢复"], provenance_refs=[ids["prov_beta"]]))
        events.append(ev)
        ids["mem_revision"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_revision"], room_id=ids["room_alpha"],
            claim="canonical_revision 是 journal:checkpoint digest 的纯派生标识",
            topics=["revision"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["mem_old"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_old"], room_id=ids["room_alpha"],
            claim="旧版审批规则：所有变更均需人工审批（已被替代）",
            topics=["审批规则", "history"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        events.append(self.append_update("MEMORY", ids["mem_old"],
                                         {"status": "SUPERSEDED"}))
        ids["mem_stale"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_stale"], room_id=ids["room_alpha"],
            claim="运行状态旧观察：系统处于试运行状态",
            topics=["运行状态"], freshness="FRESH", provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        events.append(self.append_update("MEMORY", ids["mem_stale"],
                                         {"freshness_status": "STALE"}))
        ids["mem_closed"] = "MEM-" + ulid()
        ev = self.append("MEMORY", make_memory(
            memory_id=ids["mem_closed"], room_id=ids["room_closed"],
            claim="柜体配置旧规范：已关闭项目遗留",
            topics=["柜体配置"], provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        # Decision / Incident / Relation / Promotion
        ids["dec_approval"] = "DEC-" + ulid()
        ev = self.append("DECISION", make_decision(
            decision_id=ids["dec_approval"], room_id=ids["room_alpha"],
            title="审批规则裁定",
            decision="审批规则适用于所有柜体配置变更",
            rationale="统一人工审批流程，降低部署风险",
            alternatives_considered=["按环境差异化审批"],
            provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["inc_recovery"] = "INC-" + ulid()
        ev = self.append("INCIDENT", make_incident(
            incident_id=ids["inc_recovery"], room_id=ids["room_beta"],
            title="事务恢复中断", description="事务恢复期间发生中断",
            symptoms=["柜体配置丢失", "运行状态异常"], impact="部署窗口延长",
            root_cause="恢复顺序错误", status="RESOLVED",
            provenance_refs=[ids["prov_beta"]]))
        events.append(ev)
        ids["rel_supersede"] = "REL-" + ulid()
        ev = self.append("RELATION", make_relation(
            relation_id=ids["rel_supersede"],
            from_entity_type="MEMORY", from_entity_id=ids["mem_approval"],
            relation_type="SUPERSEDES",
            to_entity_type="MEMORY", to_entity_id=ids["mem_old"],
            provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        ids["promo"] = "PROMO-" + ulid()
        ev = self.append("PROMOTION", make_promotion(
            promotion_id=ids["promo"], source_room_id=ids["room_alpha"],
            target_room_id=ids["room_global"], source_entity_refs=[ids["mem_approval"]],
            candidate_claim="审批规则可跨项目复用",
            reason="sandbox-alpha 验证有效",
            provenance_refs=[ids["prov_alpha"]]))
        events.append(ev)
        # 仅创建 checkpoint，不绑定投影：投影必须先在 apply_all(events) 之后
        # 才能绑定（投影 seq == checkpoint seq），绑定由调用方显式执行
        cp = self.eng.create_checkpoint() if with_checkpoint else None
        return events, cp

    def build_index(self):
        """标准入口：全量语料 -> Projection apply -> bind -> FTS rebuild。"""
        events, cp = self.build_corpus()
        self.apply_all(events)
        if cp is not None:
            self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        return events, cp, fts

    def candidate_ids(self, result):
        return [c["entity_id"] for c in result["candidates"]]

    def query_all(self, fts, queries, allowed_room_scope=None):
        return {q: fts.search(q, allowed_room_scope=allowed_room_scope) for q in queries}


# ======================================================================
# Capability C1-C5
# ======================================================================
class FtsCapabilityTest(FtsBase):

    def test_C1_fts5_create_real_table(self):
        cap = probe_fts5_capability()
        self.assertTrue(cap["fts5"])
        # 索引 create() 真实创建 FTS 文件 + 虚拟表
        self.fts().create()
        self.assertTrue((self.data_dir / FTS_FILENAME).exists())
        rows = self.fts()._conn.execute(
            "SELECT name FROM sqlite_master WHERE name='fts5_discovery'").fetchall()
        self.assertEqual(len(rows), 1)

    def test_C2_tokenizer_availability(self):
        cap = probe_fts5_capability()
        self.assertIsNotNone(cap["sqlite_version"])
        self.assertTrue(cap["tokenizers"][TOKENIZER_TRIGRAM])
        self.assertTrue(cap["tokenizers"]["unicode61"])

    def test_C3_chinese_retrieval(self):
        _, _, fts = self.build_index()
        result = fts.search("审批规则")
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))
        result = fts.search("运行状态")
        self.assertIn(self.ids["mem_status"], self.candidate_ids(result))
        result = fts.search("柜体配置")
        self.assertIn(self.ids["mem_cabinet"], self.candidate_ids(result))
        result = fts.search("事务恢复")
        self.assertIn(self.ids["mem_recovery"], self.candidate_ids(result))
        # 3 字符中文词片（trigram 子串匹配）
        result = fts.search("审批规")
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))

    def test_C4_english_retrieval(self):
        _, _, fts = self.build_index()
        result = fts.search("canonical_revision")
        self.assertIn(self.ids["mem_revision"], self.candidate_ids(result))
        # 大小写不敏感
        result = fts.search("canonical_REVISION")
        self.assertIn(self.ids["mem_revision"], self.candidate_ids(result))
        # 英文子串（trigram）
        result = fts.search("canonical_revis")
        self.assertIn(self.ids["mem_revision"], self.candidate_ids(result))

    def test_C5_identifier_retrieval(self):
        _, _, fts = self.build_index()
        result = fts.search("sandbox-alpha")
        self.assertIn(self.ids["room_alpha"], self.candidate_ids(result))
        # entity_id 部分片段（trigram 子串）
        partial = self.ids["mem_approval"][:-10]
        result = fts.search(partial)
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))
        # 完整 ID
        result = fts.search(self.ids["mem_approval"])
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))
        # legacy 标识符片段
        result = fts.search("relax-approval")
        self.assertIn(self.ids["prov_alpha"], self.candidate_ids(result))

    def test_known_limit_short_chinese_recorded(self):
        # 已知限制如实记录：<3 字符 token（如中文 2 字词）两种 tokenizer 均不命中，
        # 不得假装支持。此处仅验证行为符合该限制（不报错、不误报命中）。
        _, _, fts = self.build_index()
        self.assertEqual(fts.search("审批")["candidates"], [])
        self.assertEqual(fts.search("规则")["candidates"], [])


# ======================================================================
# Extraction E1-E4
# ======================================================================
class FtsExtractionTest(FtsBase):

    def test_E1_all_seven_types_indexed(self):
        _, _, fts = self.build_index()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        by_type = {}
        for doc in docs.values():
            by_type.setdefault(doc["entity_type"], []).append(doc["entity_id"])
        for etype in ("ROOM", "MEMORY", "DECISION", "INCIDENT",
                      "PROVENANCE", "RELATION", "PROMOTION"):
            self.assertIn(etype, by_type, "缺少 %s 文档" % etype)
        # Room scope 归一化（基于实际 schema，不硬编码 fixture 名）
        self.assertEqual(docs[self.ids["room_alpha"]]["room_scope"], self.ids["room_alpha"])
        self.assertEqual(docs[self.ids["mem_approval"]]["room_scope"], self.ids["room_alpha"])
        self.assertEqual(docs[self.ids["dec_approval"]]["room_scope"], self.ids["room_alpha"])
        self.assertEqual(docs[self.ids["inc_recovery"]]["room_scope"], self.ids["room_beta"])
        # PROVENANCE.room_scope="GLOBAL" -> 解析为 GLOBAL Room
        self.assertEqual(docs[self.ids["prov_global"]]["room_scope"], self.ids["room_global"])
        # RELATION -> from 端 Room；PROMOTION -> source_room_id
        self.assertEqual(docs[self.ids["rel_supersede"]]["room_scope"], self.ids["room_alpha"])
        self.assertEqual(docs[self.ids["promo"]]["room_scope"], self.ids["room_alpha"])
        # CLOSED room 的文档保留索引（发现可用），room_status 如实标记
        self.assertEqual(docs[self.ids["mem_closed"]]["room_status"], "CLOSED")

    def test_E2_non_search_fields_excluded(self):
        _, _, fts = self.build_index()
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        mem_doc = docs[self.ids["mem_approval"]]
        _, mem_entity = self.eng.state.get(self.ids["mem_approval"])
        text = mem_doc["searchable_text"]
        self.assertNotIn(mem_entity["entity_digest"], text)      # digest 不索引
        self.assertNotIn("2026-08-10T22:23:36+08:00", text)      # created_at 不索引
        self.assertNotIn("HIGH", text)                            # confidence 不索引
        self.assertNotIn("PUBLIC", text)                          # sensitivity 不索引
        self.assertNotIn("ACTIVE", text)                          # status 常量不索引
        # 但真正有发现价值的 textual 字段必须索引
        self.assertIn("审批规则：柜体配置变更需人工审批后方可部署", text)
        self.assertIn("审批规则 | 柜体配置", text)                 # topics 数组

    def test_E3_same_entity_same_document(self):
        _, _, fts = self.build_index()
        first = fts.indexed_entities()
        fts.sync()  # 无变化增量 -> 文档不变
        second = fts.indexed_entities()
        self.assertEqual(first, second)

    def test_E4_text_correction_via_new_entity_and_relation(self):
        # 文本修正必须通过新实体 + SUPERSEDES（substantive 字段不可 in-place 修改）
        _, _, fts = self.build_index()
        mem_v2 = make_memory(
            room_id=self.ids["room_alpha"],
            claim="审批规则：柜体配置变更需人工审批后方可部署（v2 修订版）",
            topics=["审批规则"], provenance_refs=[self.ids["prov_alpha"]])
        ev = self.append("MEMORY", mem_v2)
        rel2 = make_relation(
            from_entity_type="MEMORY", from_entity_id=mem_v2["memory_id"],
            relation_type="SUPERSEDES", to_entity_type="MEMORY",
            to_entity_id=self.ids["mem_old"],
            provenance_refs=[self.ids["prov_alpha"]])
        ev2 = self.append("RELATION", rel2)
        self.proj.apply_event(ev)
        self.proj.apply_event(ev2)
        fts.sync()
        # 新文本可发现；旧实体（SUPERSEDED）仍可发现；新 relation 已索引
        result = fts.search("v2 修订版")
        self.assertIn(mem_v2["memory_id"], self.candidate_ids(result))
        result = fts.search("已被替代")
        self.assertIn(self.ids["mem_old"], self.candidate_ids(result))
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        self.assertIn(rel2["relation_id"], docs)
        self.assertEqual(docs[rel2["relation_id"]]["room_scope"], self.ids["room_alpha"])

    def test_policy_fields_exist_in_frozen_schema(self):
        # SEARCH_FIELD_POLICY 字段必须真实存在于冻结 schema（不得凭空创造字段）
        schema_dir = Path(__file__).resolve().parents[2] / "schema" / "v0.1"
        from runtime.schema_gate import ENTITY_SCHEMA_FILES
        for etype, fields in SEARCH_FIELD_POLICY.items():
            schema = json.loads(
                (schema_dir / ENTITY_SCHEMA_FILES[etype]).read_text(encoding="utf-8"))
            props = set(schema["properties"])
            for field in fields:
                self.assertIn(field, props,
                              "SEARCH_FIELD_POLICY.%s.%s 不存在于冻结 schema" % (etype, field))


# ======================================================================
# Room R1-R4
# ======================================================================
class FtsRoomScopeTest(FtsBase):

    def test_R1_allowed_room_match_returned(self):
        _, _, fts = self.build_index()
        result = fts.search("审批规则", allowed_room_scope=[self.ids["room_alpha"]])
        ids = self.candidate_ids(result)
        self.assertIn(self.ids["mem_approval"], ids)
        self.assertTrue(all(c["room_scope"] == self.ids["room_alpha"]
                            for c in result["candidates"]))
        self.assertEqual(result["scope_applied"]["mode"], "explicit")

    def test_R2_disallowed_room_detail_not_returned(self):
        _, _, fts = self.build_index()
        # 只允许 alpha：beta / closed 的 detail 一律不返回
        result = fts.search("事务恢复", allowed_room_scope=[self.ids["room_alpha"]])
        ids = self.candidate_ids(result)
        self.assertNotIn(self.ids["mem_recovery"], ids)   # beta room
        self.assertNotIn(self.ids["inc_recovery"], ids)   # beta room
        result = fts.search("柜体配置", allowed_room_scope=[self.ids["room_alpha"]])
        self.assertNotIn(self.ids["mem_closed"], ids)     # closed room
        # 同 query 在允许 beta 时能命中
        result = fts.search("事务恢复", allowed_room_scope=[self.ids["room_beta"]])
        self.assertIn(self.ids["mem_recovery"], self.candidate_ids(result))

    def test_R3_default_scope_global_plus_active_rooms(self):
        _, _, fts = self.build_index()
        result = fts.search("事务恢复")  # 默认 scope
        ids = self.candidate_ids(result)
        self.assertIn(self.ids["mem_recovery"], ids)      # beta ACTIVE
        self.assertIn(self.ids["inc_recovery"], ids)
        self.assertIn(self.ids["mem_status"], ids)        # alpha ACTIVE
        self.assertNotIn(self.ids["mem_closed"], ids)     # CLOSED 不进入默认检索
        self.assertEqual(result["scope_applied"]["mode"], "default")
        self.assertEqual(set(result["scope_applied"]["rooms"]),
                         {self.ids["room_global"], self.ids["room_alpha"],
                          self.ids["room_beta"]})
        # GLOBAL room 自身（default_detail_search=true）也可发现
        result = fts.search("全局工程记忆库")
        self.assertIn(self.ids["room_global"], self.candidate_ids(result))

    def test_R4_closed_room_explicitly_allowed(self):
        _, _, fts = self.build_index()
        default = fts.search("柜体配置")
        self.assertNotIn(self.ids["mem_closed"], self.candidate_ids(default))
        explicit = fts.search("柜体配置", allowed_room_scope=[self.ids["room_closed"]])
        self.assertIn(self.ids["mem_closed"], self.candidate_ids(explicit))
        # 显式 scope 只返回该 room：alpha 的柜体配置实体不返回
        self.assertTrue(all(c["room_scope"] == self.ids["room_closed"]
                            for c in explicit["candidates"]))


# ======================================================================
# Sync S1-S5
# ======================================================================
class FtsSyncTest(FtsBase):

    def test_S1_full_rebuild(self):
        events, cp = self.build_corpus()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        ok, errors = fts.verify()
        self.assertTrue(ok, errors)
        self.assertEqual(fts.indexed_entities().__len__(), len(self.proj.entities()))

    def test_S2_incremental_update_equals_full_rebuild(self):
        events, cp = self.build_corpus()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        # FTS A：增量 sync
        fts_a = self.fts()
        fts_a.create()
        fts_a.sync()
        # FTS B：全量 rebuild
        fts_b = self.make_index()
        fts_b.rebuild()
        self.assertEqual([(d["entity_id"], d["source_entity_digest"],
                           d["searchable_text"], d["room_scope"])
                          for d in fts_a.indexed_entities()],
                         [(d["entity_id"], d["source_entity_digest"],
                           d["searchable_text"], d["room_scope"])
                          for d in fts_b.indexed_entities()])
        for q in ("审批规则", "运行状态", "柜体配置", "事务恢复", "canonical_revision",
                  "SUPERSEDES", "sandbox-alpha"):
            self.assertEqual(self.candidate_ids(fts_a.search(q)),
                             self.candidate_ids(fts_b.search(q)))

    def test_S3_entity_digest_change_stale_detected(self):
        _, _, fts = self.build_index()
        # 篡改 search_documents.source_entity_digest（模拟索引 stale）：
        # §16 必须能 detect -> resync/rebuild，而不是返回旧文本宣称 CURRENT
        fts._conn.execute(
            "UPDATE search_documents SET source_entity_digest = ? WHERE entity_id = ?",
            ("0" * 64, self.ids["mem_approval"]))
        self.assertEqual(fts.health(), FTS_HEALTH_REBUILD_REQUIRED)
        ok, errors = fts.verify()
        self.assertFalse(ok)
        self.assertTrue(any("stale" in e for e in errors))
        with self.assertRaises(FtsIndexNotReadyError):
            fts.search("审批规则")  # REBUILD_REQUIRED 期间拒绝服务
        # resync 修复（增量路径），恢复 CURRENT
        fts.sync()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        docs = {d["entity_id"]: d for d in fts.indexed_entities()}
        _, mem = self.eng.state.get(self.ids["mem_approval"])
        self.assertEqual(docs[self.ids["mem_approval"]]["source_entity_digest"],
                         mem["entity_digest"])

    def test_S4_projection_advances_without_sync_lagging(self):
        _, _, fts = self.build_index()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        ev, _ = self.append_memory_to_projection()
        self.assertEqual(fts.health(), FTS_HEALTH_LAGGING)
        # LAGGING 期间 search 仍可用于已索引语料，但 state 如实报告 LAGGING
        result = fts.search("审批规则")
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))
        self.assertEqual(result["index_state"]["health"], FTS_HEALTH_LAGGING)
        self.assertNotIn(ev["payload"]["entity_id"],
                         [d["entity_id"] for d in fts.indexed_entities()])
        fts.sync()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        self.assertIn(ev["payload"]["entity_id"],
                      [d["entity_id"] for d in fts.indexed_entities()])

    def append_memory_to_projection(self):
        mem = make_memory(room_id=self.ids["room_alpha"],
                          claim="增量追加实体", provenance_refs=[self.ids["prov_alpha"]])
        ev = self.append("MEMORY", mem)
        self.proj.apply_event(ev)
        return ev, mem

    def test_S5_fts_failure_does_not_corrupt_projection(self):
        events, cp = self.build_corpus()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        fts = self.fts()
        fts.rebuild()
        before = self.projection_snapshot()
        # 第二连接持有 FTS 文件写锁 -> sync 超时失败
        blocker = sqlite3.connect(str(self.data_dir / FTS_FILENAME))
        blocker.execute("BEGIN IMMEDIATE")
        try:
            fts._conn.execute("PRAGMA busy_timeout=200")
            with self.assertRaises(FtsSyncError):
                fts.sync()
        finally:
            blocker.rollback()
            blocker.close()
            fts._conn.execute("PRAGMA busy_timeout=2000")
        # Projection 完全不受影响（独立文件 + 独立事务）
        after = self.projection_snapshot()
        self.assertEqual(before, after)
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)
        # FTS 仍保持原健康状态（未损坏），锁释放后 sync 恢复
        fts.sync()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)


# ======================================================================
# Search Safety Q1-Q6
# ======================================================================
class FtsSearchSafetyTest(FtsBase):

    def setUp(self):
        super().setUp()
        _, _, self.fts = self.build_index()

    def _no_crash(self, query):
        """literal search 对任何普通输入不得抛错 / 不得产生意外查询语义。"""
        result = self.fts.search(query)
        self.assertIsInstance(result["candidates"], list)
        self.assertEqual(result["query"], query)
        return result

    def test_Q1_plain_text(self):
        result = self._no_crash("审批规则")
        self.assertIn(self.ids["mem_approval"], self.candidate_ids(result))

    def test_Q2_quote(self):
        result = self._no_crash('审批 "规则"')   # 引号字面化，不产生语法语义
        self.assertEqual(result["candidates"], [])
        self._no_crash('"unterminated')         # 未闭合引号也不崩溃

    def test_Q3_parentheses(self):
        result = self._no_crash("(审批)")
        self.assertNotIn(self.ids["mem_approval"],
                         self.candidate_ids(self.fts.search("审批")))  # 括号内无 AND 语义
        self._no_crash("((审批)(规则))")

    def test_Q4_wildcard_like_input(self):
        self._no_crash("审批*")
        self._no_crash("*审批")
        self._no_crash("???")
        self._no_crash("***")

    def test_Q5_or_near_as_literal(self):
        self._no_crash("OR")
        self._no_crash("NEAR")
        self._no_crash("AND")
        self._no_crash("审批 OR 规则")   # 不按 OR 语义展开
        self.assertEqual(self._no_crash("审批 OR 规则")["candidates"], [])

    def test_Q6_malformed_raw_syntax_cannot_crash_literal_search(self):
        for q in ('a"b', '"a" NEAR', 'AND OR NOT', 'NEAR(a', 'a NEAR/5 b',
                  '"-"', '---', '审批-规则', 'MEM-123', 'col:term', 'a:b'):
            self._no_crash(q)
        # 引号加倍转义：输入内嵌引号被字面化
        self._no_crash('说"审批"规则')

    def test_blank_and_bad_params(self):
        self.assertEqual(self.fts.search("   ")["candidates"], [])
        with self.assertRaises(FtsQueryError):
            self.fts.search("x", limit=0)
        with self.assertRaises(FtsQueryError):
            self.fts.search("x", entity_types=["NOPE"])
        with self.assertRaises(FtsQueryError):
            self.fts.search(123)


# ======================================================================
# Authority A1-A4
# ======================================================================
class FtsAuthorityTest(FtsBase):

    def test_A1_result_does_not_claim_current_answer(self):
        _, _, fts = self.build_index()
        result = fts.search("审批规则")
        for candidate in result["candidates"]:
            for forbidden in ("current_answer", "authority_level", "eligibility",
                              "freshness_verdict", "as_of"):
                self.assertNotIn(forbidden, candidate)
        self.assertIn("candidate discovery only", result["note"])

    def test_A2_historical_entities_still_discoverable(self):
        _, _, fts = self.build_index()
        # SUPERSEDED / STALE 历史实体必须仍然可发现（scope 允许时）
        result = fts.search("已被替代")
        self.assertIn(self.ids["mem_old"], self.candidate_ids(result))
        self.assertEqual(
            [c["lifecycle_status"] for c in result["candidates"]
             if c["entity_id"] == self.ids["mem_old"]], ["SUPERSEDED"])
        result = fts.search("试运行状态")
        self.assertIn(self.ids["mem_stale"], self.candidate_ids(result))
        self.assertEqual(
            [c["lifecycle_status"] for c in result["candidates"]
             if c["entity_id"] == self.ids["mem_stale"]], ["ACTIVE"])

    def test_A3_rank_does_not_modify_authority(self):
        _, _, fts = self.build_index()
        # FTS 排名 = 纯 bm25 相关度；结果中无任何 authority 字段，
        # 历史（SUPERSEDED）实体可因文本命中出现在任意排名位置
        result = fts.search("旧版审批规则")
        ids = self.candidate_ids(result)
        self.assertIn(self.ids["mem_old"], ids)
        self.assertTrue(all(c["rank"] == i for i, c in enumerate(result["candidates"], 1)))
        self.assertTrue(all("authority" not in c for c in result["candidates"]))

    def test_A4_uncheckpointed_projection_revision_null(self):
        events, _ = self.build_corpus(with_checkpoint=False)
        self.apply_all(events)  # 不 bind checkpoint -> CURRENT_UNCHECKPOINTED
        fts = self.fts()
        fts.rebuild()
        meta = fts.metadata()
        self.assertIsNone(meta["source_canonical_revision"])
        self.assertIsNone(meta["source_checkpoint_digest"])
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        # 绑定后 sync -> revision 如实出现
        cp = self.eng.create_checkpoint()
        self.proj.bind_checkpoint(cp)
        fts.sync()
        meta = fts.metadata()
        self.assertEqual(meta["source_canonical_revision"], "journal:" + cp["checkpoint_digest"])
        self.assertEqual(meta["source_checkpoint_digest"], cp["checkpoint_digest"])
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)


# ======================================================================
# Rebuild B1-B5
# ======================================================================
class FtsRebuildTest(FtsBase):

    def test_B1_delete_fts_then_rebuild(self):
        _, _, fts = self.build_index()
        self.assertIn(self.ids["mem_approval"],
                      self.candidate_ids(fts.search("审批规则")))
        fts.discard()
        self.assertFalse((self.data_dir / FTS_FILENAME).exists())
        fts_b = self.make_index()
        fts_b.rebuild()  # 仅从 SQLite Projection 重建
        self.assertIn(self.ids["mem_approval"],
                      self.candidate_ids(fts_b.search("审批规则")))
        self.assertEqual(fts_b.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)

    def test_B2_rebuilt_corpus_deterministic(self):
        _, _, fts = self.build_index()
        first = [(d["entity_id"], d["entity_type"], d["room_scope"], d["room_status"],
                  d["lifecycle_status"], d["searchable_text"],
                  d["source_entity_digest"], d["updated_sequence"])
                 for d in fts.indexed_entities()]
        meta_first = fts.metadata()
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        second = [(d["entity_id"], d["entity_type"], d["room_scope"], d["room_status"],
                   d["lifecycle_status"], d["searchable_text"],
                   d["source_entity_digest"], d["updated_sequence"])
                  for d in fts_b.indexed_entities()]
        self.assertEqual(first, second)
        meta_second = fts_b.metadata()
        self.assertEqual(meta_first["last_indexed_sequence"],
                         meta_second["last_indexed_sequence"])
        self.assertEqual(meta_first["source_projection_state_digest"],
                         meta_second["source_projection_state_digest"])
        self.assertEqual(meta_first["source_canonical_revision"],
                         meta_second["source_canonical_revision"])

    def test_B3_rebuilt_results_equivalent(self):
        _, _, fts = self.build_index()
        queries = ("审批规则", "运行状态", "柜体配置", "事务恢复",
                   "canonical_revision", "SUPERSEDES", "sandbox-alpha")
        before = self.query_all(fts, queries)
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        after = self.query_all(fts_b, queries)
        for q in queries:
            self.assertEqual([(c["entity_id"], c["entity_type"], c["room_scope"])
                              for c in before[q]["candidates"]],
                             [(c["entity_id"], c["entity_type"], c["room_scope"])
                              for c in after[q]["candidates"]], q)
            self.assertEqual(before[q]["index_state"]["source_projection_state_digest"],
                             after[q]["index_state"]["source_projection_state_digest"], q)

    def test_B4_canonical_entities_unchanged_by_rebuild(self):
        _, _, fts = self.build_index()
        before = self.projection_snapshot()
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        fts_b.discard()
        fts_c = self.make_index()
        fts_c.rebuild()
        self.assertEqual(before, self.projection_snapshot())
        ok, errors = self.proj.verify()
        self.assertTrue(ok, errors)

    def test_B5_journal_unchanged(self):
        _, _, fts = self.build_index()  # 先建好语料+checkpoint（journal 全部内容已落盘）
        hashes_before = self.journal_file_hashes()
        fts.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        self.assertEqual(hashes_before, self.journal_file_hashes())
        self.assertTrue((self.data_dir / FTS_FILENAME).exists())  # 只新增 FTS 文件


# ======================================================================
# Health / Projection 依赖
# ======================================================================
class FtsHealthTest(FtsBase):

    def test_empty_index_health(self):
        fts = self.fts()
        fts.create()
        self.assertEqual(fts.health(), FTS_HEALTH_EMPTY)
        result = fts.search("任何")
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["index_state"]["health"], FTS_HEALTH_EMPTY)

    def test_unavailable_when_projection_unhealthy(self):
        _, _, fts = self.build_index()
        self.assertEqual(fts.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        # Projection 自身 REBUILD_REQUIRED -> FTS 必须 UNAVAILABLE（§10）
        self.proj._conn.execute(
            "UPDATE projection_metadata SET last_applied_sequence = -7 WHERE id = 1")
        self.assertEqual(self.proj.health(), HEALTH_REBUILD_REQUIRED)
        self.assertEqual(fts.health(), FTS_HEALTH_UNAVAILABLE)
        with self.assertRaises(FtsIndexNotReadyError):
            fts.search("审批规则")
        # FTS 也不得建立新索引于不健康投影之上
        fts2 = self.make_index()
        with self.assertRaises(FtsUnavailableError):
            fts2.rebuild()

    def test_metadata_identity(self):
        _, cp, fts = self.build_index()
        meta = fts.metadata()
        self.assertEqual(meta["fts_schema_version"], FTS_SCHEMA_VERSION)
        self.assertEqual(meta["tokenizer"], TOKENIZER_TRIGRAM)
        self.assertEqual(meta["last_indexed_sequence"],
                         self.proj.metadata()["last_applied_sequence"])
        self.assertEqual(meta["source_checkpoint_digest"], cp["checkpoint_digest"])
        self.assertEqual(meta["source_canonical_revision"],
                         "journal:" + cp["checkpoint_digest"])
        self.assertIsNotNone(meta["rebuilt_at"])
        self.assertIsNotNone(meta["updated_at"])

    def test_index_ahead_of_projection_detected(self):
        _, _, fts = self.build_index()
        # 模拟投影被删除重建（空投影，合法状态）而 FTS 未重建 -> index 领先投影
        self.proj.close()
        self.proj.discard()
        self.proj.create()
        # EMPTY 投影健康合法 -> FTS 不 UNAVAILABLE；但 FTS 文档与投影
        # （sequence/digest）不一致 -> verify 失败 -> REBUILD_REQUIRED
        self.assertEqual(fts.health(), FTS_HEALTH_REBUILD_REQUIRED)


# ======================================================================
# §18 端到端真实验收：FTS A -> DELETE -> FTS B（仅从 Projection 重建）
# ======================================================================
class FtsEndToEndTest(FtsBase):

    FIXED_QUERIES = ("审批规则", "运行状态", "柜体配置", "事务恢复",
                     "canonical_revision", "SUPERSEDES", "sandbox-alpha")

    def test_end_to_end_delete_and_rebuild_equivalence(self):
        # 1-2. Journal（中文+英文+ID 语料）-> Checkpoint
        events, cp = self.build_corpus(with_checkpoint=True)
        # 3-4. Fresh SQLite Projection -> bind
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        ok, errors = self.proj.verify(cp)
        self.assertTrue(ok, errors)
        # 5-6. Fresh FTS Index A -> rebuild（仅从 Projection）
        fts_a = self.fts()
        fts_a.rebuild()
        self.assertEqual(fts_a.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        # 7-9. 固定查询集（中文 + 英文 + ID），记录逻辑结果
        queries = self.FIXED_QUERIES + (
            self.ids["mem_approval"], self.ids["mem_approval"][:-10],
            "relax-approval", "审批规")
        results_a = self.query_all(fts_a, queries)
        for q, result in results_a.items():
            self.assertTrue(result["candidates"], "查询 %r 无候选（验收要求可发现）" % q)
        meta_a = fts_a.metadata()
        docs_a = {d["entity_id"]: (d["source_entity_digest"], d["room_scope"])
                  for d in fts_a.indexed_entities()}
        proj_before = self.projection_snapshot()
        journal_before = self.journal_file_hashes()
        # 10-11. DELETE FTS Index A
        fts_a.discard()
        self.assertFalse((self.data_dir / FTS_FILENAME).exists())
        # 12-13. 仅从 SQLite Projection 重建 FTS Index B
        fts_b = self.make_index()
        fts_b.rebuild()
        self.assertEqual(fts_b.health(), FTS_HEALTH_CURRENT_AT_PROJECTION)
        results_b = self.query_all(fts_b, queries)
        meta_b = fts_b.metadata()
        docs_b = {d["entity_id"]: (d["source_entity_digest"], d["room_scope"])
                  for d in fts_b.indexed_entities()}
        # 14. 验收断言：
        # 14a. same candidate entity IDs（同顺序：bm25 + entity_id tie-break）
        for q in queries:
            self.assertEqual(self.candidate_ids(results_a[q]),
                             self.candidate_ids(results_b[q]), q)
            self.assertEqual([c["rank"] for c in results_a[q]["candidates"]],
                             [c["rank"] for c in results_b[q]["candidates"]], q)
        # 14b. same room isolation（候选 room_scope 集合一致）
        for q in queries:
            self.assertEqual(
                sorted({c["room_scope"] for c in results_a[q]["candidates"]}),
                sorted({c["room_scope"] for c in results_b[q]["candidates"]}), q)
        # 14c. same projection identity
        for field in ("last_indexed_sequence", "source_projection_state_digest",
                      "source_checkpoint_digest", "source_canonical_revision"):
            self.assertEqual(meta_a[field], meta_b[field], field)
        # 14d. same source entity digests（索引语料一致）
        self.assertEqual(docs_a, docs_b)
        # 14e. canonical_entities / Journal 全程未变
        self.assertEqual(proj_before, self.projection_snapshot())
        self.assertEqual(journal_before, self.journal_file_hashes())

    def test_e2e_default_scope_room_isolation_stable(self):
        # 端到端同时验证默认 Room 隔离在重建后保持：CLOSED room detail 不泄露
        events, cp = self.build_corpus()
        self.apply_all(events)
        self.proj.bind_checkpoint(cp)
        fts_a = self.fts()
        fts_a.rebuild()
        r_a = fts_a.search("柜体配置")
        self.assertNotIn(self.ids["mem_closed"], self.candidate_ids(r_a))
        self.assertNotIn(self.ids["room_closed"], self.candidate_ids(r_a))
        fts_a.discard()
        fts_b = self.make_index()
        fts_b.rebuild()
        r_b = fts_b.search("柜体配置")
        self.assertEqual(self.candidate_ids(r_a), self.candidate_ids(r_b))
        self.assertNotIn(self.ids["mem_closed"], self.candidate_ids(r_b))


if __name__ == "__main__":
    unittest.main(verbosity=2)
