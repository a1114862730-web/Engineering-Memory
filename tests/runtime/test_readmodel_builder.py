"""GOAL-EMH-2 Deterministic Read Model Builder v0.1 — 最低测试矩阵（§27）+ E2E（§28）。

覆盖：
  Build    B1-B4   checkpoint-bound 接受 / CURRENT_UNCHECKPOINTED 拒绝 /
                   corrupted/rebuild-required 拒绝 / 失败 build 不成为 READY
  FrontDoor F1-F4  README 生成 / EMH_FRONTDOOR_V1 存在 / 固定遍历指针有效 /
                   无 FTS-first 引导
  Room     R1-R5   GLOBAL 默认 / ACTIVE 默认 detail / CLOSED catalog 可见 /
                   CLOSED detail 排除默认 scope / 显式 CLOSED scope 可读
  History  H1-H4   SUPERSEDES lineage 正确（仅来自 Relation）/ STALE 保留 /
                   历史实体不删除 / 无 latest-wins
  Dispute  D1-D3   CONTRADICTS 保留 / 冲突 provenance 可见 / 无自动 winner
  Sanitize S1-S4   ALLOW 字段输出 / OMIT 字段缺席 / secret BLOCK + CONFIDENTIAL
                   REDACT / 无 raw canonical_json dump
  Determinism T1-T4 同输入同文件集 / 同确定性 hash / manifest canonical_revision
                   一致 / FTS 变异不改变 truth 内容
  Isolation I1-I4  Journal / Projection / FTS / github-readmodel 不变
  E2E      §28     完整候选构建 -> Front Door -> ACTIVE/CLOSED scope ->
                   history -> 删除 -> 同 Projection 重建 -> A == B

运行：python -m unittest tests.runtime.test_readmodel_builder 或直接执行本文件
"""
import hashlib
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.readmodel_builder import (
    BUILD_STATUS_BUILDING,
    BUILD_STATUS_READY,
    BUILDER_VERSION,
    BuildInvalidError,
    BuildNotPublishableError,
    ENGINEERING_RECEIPT_MARKER,
    FRONTDOOR_MARKER,
    HIGH_RISK_SECRET_PATTERNS,
    READMODEL_SCHEMA_VERSION,
    ReadModelBuilder,
    _scan_content,
    _scan_output_content,
)
from runtime.sqlite_projection import SQLiteProjection
from tests.runtime.readmodel_fixture_world import (
    GITHUB_READMODEL_DIR,
    build_world,
    journal_hashes,
    make_memory,
    projection_state,
    tree_hashes,
)

FILE_TYPES = {
    "MEMORY": "memories.json",
    "DECISION": "decisions.json",
    "INCIDENT": "incidents.json",
    "RELATION": "relations.json",
    "PROMOTION": "promotions.json",
    "PROVENANCE": "provenance.json",
}


def room_slug(room_id):
    slug = re.sub(r"[^a-z0-9]+", "-", room_id.lower()).strip("-")
    return slug or "room"


class ReadModelBuilderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.world = build_world(self.root)
        self.eng = self.world["eng"]
        self.proj = self.world["proj"]
        self.ids = self.world["ids"]
        self.out = self.root / "readmodel-out"
        self._extra_projs = []

    def tearDown(self):
        for proj in self._extra_projs:
            proj.close()
        self.proj.close()
        self.eng.close()
        self._tmp.cleanup()

    # ---- 工具 ---------------------------------------------------------------
    def build(self, projection=None, output_dir=None, commit=True):
        projection = projection or self.proj
        builder = ReadModelBuilder(projection,
                                   output_dir=str(output_dir or self.out))
        return builder.build(commit=commit)

    def content_files(self, result):
        """不含 manifest.json 的 {path: content}（manifest 含 generated_at，§15）。"""
        return {p: c for p, c in result["files"].items() if p != "manifest.json"}

    def registry(self, result):
        return json.loads(result["files"]["catalog/room-registry.json"])

    def catalog(self, result):
        return json.loads(result["files"]["catalog/catalog.json"])

    def room_doc(self, result, room_id, etype):
        return json.loads(result["files"][
            "rooms/%s/%s" % (room_slug(room_id), FILE_TYPES[etype])])

    def entry_by_id(self, result, room_id, etype, entity_id):
        doc = self.room_doc(result, room_id, etype)
        for entry in doc["entries"]:
            if entry["entity_id"] == entity_id:
                return entry
        return None

    def room_registry_row(self, result, room_id):
        for row in self.registry(result)["rooms"]:
            if row["room_id"] == room_id:
                return row
        return None

    def corpus_text(self, result):
        return "\n".join(result["files"].values())

    def append_memory(self, claim):
        memory_id = "MEM-" + ulid()
        memory = make_memory(
            memory_id, self.ids["active_room"], claim,
            provenance_refs=[self.ids["prov_a"]])
        event = self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED",
            producer="INGESTOR", payload={
                "entity_type": "MEMORY", "entity_id": memory_id,
                "entity": memory,
            })
        checkpoint = self.eng.create_checkpoint()
        self.proj.apply_event(event)
        self.proj.bind_checkpoint(checkpoint)
        return memory_id

    # ======================================================================
    # Build B1-B4
    # ======================================================================
    def test_B1_checkpoint_bound_projection_accepted(self):
        result = self.build(commit=True)
        self.assertEqual(result["build_status"], BUILD_STATUS_READY)
        self.assertEqual(result["canonical_revision"],
                         self.proj.metadata()["source_canonical_revision"])
        self.assertEqual(result["source_checkpoint_digest"],
                         self.proj.metadata()["source_checkpoint_digest"])
        self.assertEqual(result["fts_dependency"], "NONE")
        self.assertEqual(result["artifact_role"], "GENERATED_READMODEL_CANDIDATE")
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        for key in ("readmodel_schema_version", "builder_version", "canonical_revision",
                    "source_checkpoint_digest", "source_state_digest", "file_count",
                    "files", "build_status", "generated_at"):
            self.assertIn(key, manifest)
        self.assertEqual(manifest["build_status"], BUILD_STATUS_READY)
        self.assertEqual(manifest["readmodel_schema_version"], READMODEL_SCHEMA_VERSION)
        self.assertEqual(manifest["builder_version"], BUILDER_VERSION)
        self.assertEqual(manifest["artifact_role"], "GENERATED_READMODEL_CANDIDATE")
        # manifest 不再声明可变 GitHub 发布状态（发布状态 = receipt + Git commit）
        self.assertNotIn("github_publish", manifest)
        self.assertNotIn("publish_state", manifest)
        self.assertEqual(len(manifest["files"]), manifest["file_count"])
        # manifest 文件 hash 与磁盘实际文件逐一对应（manifest.json 自身不入 files）
        disk_files = tree_hashes(self.out)
        self.assertEqual(len(disk_files), manifest["file_count"] + 1)
        self.assertEqual(manifest["files"],
                         {p: h for p, h in disk_files.items() if p != "manifest.json"})

    def test_B2_uncheckpointed_rejected(self):
        # 独立目录：Journal 有事件但 Projection 从未绑定 checkpoint
        mem = make_memory("MEM-" + ulid(), "ROOM-" + ulid(), "b2 uncheckpointed",
                          provenance_refs=["PROV-" + ulid()])
        with tempfile.TemporaryDirectory() as td:
            eng2 = JournalEngine(td)
            eng2.open()
            try:
                ev = eng2.append_event(
                    event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
                    payload={"entity_type": "MEMORY", "entity_id": mem["memory_id"],
                             "entity": mem})
                proj2 = SQLiteProjection(td)
                proj2.create()
                proj2.apply_event(ev)
                # 不 bind_checkpoint -> health=CURRENT_UNCHECKPOINTED
                self.assertEqual(proj2.health(), "CURRENT_UNCHECKPOINTED")
                with self.assertRaises(BuildNotPublishableError) as ctx:
                    self.build(projection=proj2, commit=False)
                self.assertIn("BUILD_NOT_PUBLISHABLE", str(ctx.exception))
                proj2.close()
            finally:
                eng2.close()

    def test_B3_corrupted_projection_rejected(self):
        # 人为破坏 canonical 内容 -> verify digest 失败 -> health=REBUILD_REQUIRED
        rows = self.proj.entities()
        self.proj._conn.execute(
            "UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
            (json.dumps({"tampered": True}), rows[0]["entity_id"]))
        self.proj._conn.commit()
        self.assertEqual(self.proj.health(), "REBUILD_REQUIRED")
        with self.assertRaises(BuildNotPublishableError) as ctx:
            self.build(commit=False)
        self.assertIn("BUILD_NOT_PUBLISHABLE", str(ctx.exception))

    def test_B4_failed_build_does_not_become_ready(self):
        # 先成功 build -> READY
        self.build(commit=True)
        manifest_a = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest_a["build_status"], BUILD_STATUS_READY)
        # 未提交构建返回 BUILDING，不落盘
        result = self.build(commit=False)
        self.assertEqual(result["build_status"], BUILD_STATUS_BUILDING)
        # 破坏投影 -> build 抛错 -> 旧输出保持完整 READY（失败 build 不留下半份）
        rows = self.proj.entities()
        self.proj._conn.execute(
            "UPDATE canonical_entities SET canonical_json=? WHERE entity_id=?",
            (json.dumps({"tampered": True}), rows[0]["entity_id"]))
        self.proj._conn.commit()
        with self.assertRaises(BuildNotPublishableError):
            self.build(commit=True)
        manifest_after = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest_after["build_status"], BUILD_STATUS_READY)
        self.assertEqual(manifest_after["canonical_revision"],
                         manifest_a["canonical_revision"])

    # ======================================================================
    # Front Door F1-F4
    # ======================================================================
    def test_F1_readme_generated(self):
        result = self.build(commit=False)
        self.assertIn("README.md", result["files"])
        self.assertIn("EMH_FRONTDOOR_V1", result["files"]["README.md"])

    def test_F2_frontdoor_marker_present(self):
        result = self.build(commit=False)
        readme = result["files"]["README.md"]
        self.assertIn(FRONTDOOR_MARKER, readme)
        self.assertIn("EMH_SCHEMA=0.1", readme)
        self.assertIn("EMH_ARTIFACT=GENERATED_READMODEL_CANDIDATE", readme)
        self.assertNotIn("EMH_GITHUB_PUBLISH=false", readme)
        self.assertNotIn("EMH_BUILD=CANDIDATE_ONLY", readme)
        self.assertIn("catalog/publish-receipt.json", readme)

    def test_F3_fixed_traversal_pointers_valid(self):
        result = self.build(commit=False)
        files = result["files"]
        # README 声明固定顺序：README -> room registry -> catalog -> scoped detail
        readme = files["README.md"]
        for anchor in ("catalog/room-registry.json", "catalog/catalog.json"):
            self.assertIn(anchor, readme)
        # registry / catalog 全部指针可解析
        registry = self.registry(result)
        for room in registry["rooms"]:
            if room["publish_status"] != "EMITTED":
                continue
            self.assertTrue(any(p.startswith(room["detail_pointer"]) for p in files),
                            "registry detail 指针不可解析: %s" % room["detail_pointer"])
            if room["summary_pointer"]:
                self.assertIn(room["summary_pointer"], files)
        catalog = self.catalog(result)
        for room in catalog["rooms"]:
            if room.get("publish_status") == "READMODEL_PUBLISH_BLOCKED":
                continue
            self.assertTrue(any(p.startswith(room["detail_pointer"]) for p in files))
            if room["summary_pointer"]:
                self.assertIn(room["summary_pointer"], files)
            for summary in room["entity_summaries"]:
                self.assertIn(summary["detail_pointer"], files,
                              "catalog 实体指针不可解析: %s" % summary["detail_pointer"])
        # manifest 声明的 file_count 与实际一致
        manifest = json.loads(files["manifest.json"])
        self.assertEqual(manifest["file_count"], len(files) - 1)

    def test_F4_no_fts_first_bootstrap(self):
        result = self.build(commit=False)
        readme = result["files"]["README.md"].upper()
        self.assertNotIn("FTS SEARCH", readme)
        self.assertNotIn("SEARCH EVERYTHING", readme)
        # 固定顺序必须以 README 开头，不是 FTS
        self.assertLess(readme.find("CATALOG/ROOM-REGISTRY.JSON"),
                        readme.find("SEARCH"))

    # ======================================================================
    # Room R1-R5
    # ======================================================================
    def test_R1_global_room_default_scope(self):
        result = self.build(commit=False)
        row = self.room_registry_row(result, self.ids["global_room"])
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "ALWAYS")
        self.assertTrue(row["default_detail_search"])
        self.assertTrue(row["detail_in_default_scope"])
        catalog = self.catalog(result)
        g = next(r for r in catalog["rooms"] if r["room_id"] == self.ids["global_room"])
        self.assertEqual(g["search_scope"], "always")

    def test_R2_active_room_default_detail_allowed(self):
        result = self.build(commit=False)
        row = self.room_registry_row(result, self.ids["active_room"])
        self.assertEqual(row["status"], "ACTIVE")
        self.assertTrue(row["default_detail_search"])
        self.assertTrue(row["detail_in_default_scope"])
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        self.assertTrue(doc["default_scope"])
        self.assertFalse(doc["explicit_scope_required"])

    def test_R3_closed_room_catalog_visible(self):
        result = self.build(commit=False)
        registry = self.registry(result)
        closed_ids = [r["room_id"] for r in registry["rooms"]]
        self.assertIn(self.ids["closed_room"], closed_ids)  # Closed != Invisible
        row = self.room_registry_row(result, self.ids["closed_room"])
        self.assertEqual(row["status"], "CLOSED")
        self.assertTrue(row["catalog_discoverable"])
        catalog = self.catalog(result)
        c = next(r for r in catalog["rooms"] if r["room_id"] == self.ids["closed_room"])
        self.assertEqual(c["search_scope"], "catalog_only")
        self.assertIn("entity_summaries", c)
        # summary 文件存在且可读
        self.assertIn("catalog/closed-room-summaries/%s.md" % room_slug(self.ids["closed_room"]),
                      result["files"])
        summary = result["files"]["catalog/closed-room-summaries/%s.md"
                                  % room_slug(self.ids["closed_room"])]
        self.assertIn("EMH_ROOM_SUMMARY", summary)
        self.assertIn(self.ids["mem_cl"], summary)

    def test_R4_closed_detail_excluded_from_default_scope(self):
        result = self.build(commit=False)
        row = self.room_registry_row(result, self.ids["closed_room"])
        self.assertFalse(row["detail_in_default_scope"])
        doc = self.room_doc(result, self.ids["closed_room"], "MEMORY")
        self.assertFalse(doc["default_scope"])
        self.assertTrue(doc["explicit_scope_required"])
        # CLOSED room 内实体不得进入默认 scope 的 current 候选
        entry = self.entry_by_id(result, self.ids["closed_room"], "MEMORY",
                                 self.ids["mem_cl"])
        self.assertEqual(entry["eligibility"]["status"], "NOT_ELIGIBLE")
        self.assertIn("room_out_of_default_scope",
                      entry["eligibility"]["reasons"][0])

    def test_R5_explicit_closed_scope_can_read_detail(self):
        result = self.build(commit=False)
        # CLOSED detail 文件机械存在（显式 scope 请求时可读）
        doc = self.room_doc(result, self.ids["closed_room"], "MEMORY")
        self.assertTrue(doc["explicit_scope_required"])
        entry = self.entry_by_id(result, self.ids["closed_room"], "MEMORY",
                                 self.ids["mem_cl"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["publish_status"], "EMITTED")
        self.assertIn("Memory CL", entry["fields"]["claim"])

    # ======================================================================
    # History H1-H4
    # ======================================================================
    def test_H1_supersedes_lineage_correct(self):
        result = self.build(commit=False)
        # MEMORY：B SUPERSEDES A（lineage 只来自 canonical Relation，§9）
        mem_b = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_b"])
        mem_a = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_a"])
        self.assertEqual(mem_b["derived"]["supersedes"], [self.ids["mem_a"]])
        self.assertEqual(mem_a["derived"]["superseded_by"], [self.ids["mem_b"]])
        # §9：实体 fields 不持久化 supersedes/superseded_by
        self.assertNotIn("supersedes", mem_a["fields"])
        self.assertNotIn("superseded_by", mem_a["fields"])
        # DECISION：B SUPERSEDES A
        dec_b = self.entry_by_id(result, self.ids["active_room"], "DECISION", self.ids["dec_b"])
        dec_a = self.entry_by_id(result, self.ids["active_room"], "DECISION", self.ids["dec_a"])
        self.assertEqual(dec_b["derived"]["supersedes"], [self.ids["dec_a"]])
        self.assertEqual(dec_a["derived"]["superseded_by"], [self.ids["dec_b"]])
        # lineage-index.md 表达 chain（新 -> 旧）
        lineage = result["files"]["catalog/lineage-index.md"]
        self.assertIn("%s -> %s" % (self.ids["mem_b"], self.ids["mem_a"]), lineage)
        self.assertIn("%s -> %s" % (self.ids["dec_b"], self.ids["dec_a"]), lineage)

    def test_H2_stale_preserved(self):
        result = self.build(commit=False)
        mem_b = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_b"])
        self.assertEqual(mem_b["fields"]["freshness_status"], "STALE")
        self.assertEqual(mem_b["fields"]["stale_since"], "2026-04-01")
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        self.assertIn(self.ids["mem_b"], doc["sections"]["stale"])
        self.assertIn(self.ids["mem_b"], doc["sections"]["historical"])
        self.assertNotIn(self.ids["mem_b"], doc["sections"]["current_candidates"])

    def test_H3_historical_entity_not_deleted(self):
        result = self.build(commit=False)
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        ids_in_entries = [e["entity_id"] for e in doc["entries"]]
        for eid in (self.ids["mem_a"], self.ids["mem_b"], self.ids["mem_secret"],
                    self.ids["mem_conf"]):
            self.assertIn(eid, ids_in_entries)  # 历史/敏感实体都不删除
        # catalog 也保留历史实体摘要
        catalog = self.catalog(result)
        active = next(r for r in catalog["rooms"] if r["room_id"] == self.ids["active_room"])
        summaries = {s["entity_id"] for s in active["entity_summaries"]}
        self.assertIn(self.ids["mem_a"], summaries)
        self.assertIn(self.ids["mem_b"], summaries)

    def test_H4_no_latest_wins(self):
        result = self.build(commit=False)
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        current = doc["sections"]["current_candidates"]
        # mem_b（created 最新之一）因 STALE 不得成为 current
        self.assertNotIn(self.ids["mem_b"], current)
        self.assertNotIn(self.ids["mem_a"], current)
        # mem_c（FRESH + 有效 + provenance OK）才是当前候选
        self.assertIn(self.ids["mem_c"], current)
        mem_b = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_b"])
        self.assertEqual(mem_b["eligibility"]["status"], "NOT_ELIGIBLE")
        self.assertTrue(any("freshness_stale" in r for r in mem_b["eligibility"]["reasons"]))
        mem_a = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_a"])
        self.assertTrue(any("lifecycle_superseded" in r for r in mem_a["eligibility"]["reasons"]))

    # ======================================================================
    # Dispute D1-D3
    # ======================================================================
    def test_D1_contradicts_preserved(self):
        result = self.build(commit=False)
        kmap = result["files"]["catalog/knowledge-map.jsonl"]
        self.assertIn(self.ids["rel_con"], kmap)
        con_line = next(line for line in kmap.splitlines()
                        if json.loads(line)["relation_id"] == self.ids["rel_con"])
        con = json.loads(con_line)
        self.assertEqual(con["relation_type"], "CONTRADICTS")
        self.assertEqual(con["from_entity_id"], self.ids["mem_x"])
        self.assertEqual(con["to_entity_id"], self.ids["mem_y"])
        # 双方 eligibility 携带冲突伙伴
        mem_x = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_x"])
        mem_y = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_y"])
        self.assertIn(self.ids["mem_y"], mem_x["eligibility"]["conflicting_with"])
        self.assertIn(self.ids["mem_x"], mem_y["eligibility"]["conflicting_with"])

    def test_D2_conflicting_provenance_visible(self):
        result = self.build(commit=False)
        mem_x = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_x"])
        mem_y = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_y"])
        prov_x = mem_x["provenance"]
        prov_y = mem_y["provenance"]
        self.assertEqual(len(prov_x), 1)
        self.assertEqual(len(prov_y), 1)
        self.assertNotEqual(prov_x[0]["provenance_id"], prov_y[0]["provenance_id"])
        self.assertNotEqual(prov_x[0]["source_ref"], prov_y[0]["source_ref"])
        self.assertNotEqual(prov_x[0]["authority_level"], prov_y[0]["authority_level"])
        # §11：每个可展示事实可导航到 provenance
        self.assertEqual(prov_x[0]["source_type"], "TEST_RESULT")
        self.assertEqual(prov_y[0]["source_type"], "USER_RULING")
        self.assertEqual(prov_y[0]["verification_status"], "VERIFIED")

    def test_D3_no_automatic_winner(self):
        result = self.build(commit=False)
        for eid in (self.ids["mem_x"], self.ids["mem_y"]):
            entry = self.entry_by_id(result, self.ids["active_room"], "MEMORY", eid)
            self.assertEqual(entry["eligibility"]["status"],
                             "CURRENT_RULING_NOT_COMPUTED")
            self.assertFalse(entry["eligibility"]["eligible"])
            self.assertIn("human_ruling_required", entry["eligibility"]["reasons"])
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        for eid in (self.ids["mem_x"], self.ids["mem_y"]):
            self.assertIn(eid, doc["sections"]["disputed"])
            self.assertNotIn(eid, doc["sections"]["current_candidates"])

    # ======================================================================
    # Sanitization S1-S4
    # ======================================================================
    def test_S1_allowed_fields_emitted(self):
        result = self.build(commit=False)
        mem_c = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_c"])
        self.assertEqual(mem_c["publish_status"], "EMITTED")
        for key in ("memory_id", "room_id", "memory_type", "claim", "topics", "status",
                    "freshness_status", "confidence", "authority_scope", "valid_from",
                    "provenance_refs", "promotion_state", "sensitivity_class",
                    "schema_version"):
            self.assertIn(key, mem_c["fields"])
        self.assertEqual(mem_c["fields"]["claim"],
                         "Memory C: canonical state is the SQLite projection")

    def test_S2_omitted_fields_absent(self):
        result = self.build(commit=False)
        # extensions 属于 OMIT：任何实体 fields 都不得出现
        corpus = self.corpus_text(result)
        self.assertNotIn("fixture_note", corpus)
        # provenance：source_locator / content_hash / notes OMIT
        prov_a = self.entry_by_id(result, self.ids["active_room"], "PROVENANCE",
                                  self.ids["prov_a"])
        for key in ("source_locator", "content_hash", "notes"):
            self.assertNotIn(key, prov_a["fields"])
        # promotion：review_refs / cross_project_evidence OMIT
        promo = self.entry_by_id(result, self.ids["active_room"], "PROMOTION",
                                 self.ids["promo_1"])
        for key in ("review_refs", "cross_project_evidence"):
            self.assertNotIn(key, promo["fields"])
        # memory：derived lineage 字段不进 fields（§9）
        mem_a = self.entry_by_id(result, self.ids["active_room"], "MEMORY", self.ids["mem_a"])
        for key in ("supersedes", "superseded_by"):
            self.assertNotIn(key, mem_a["fields"])
        # 敏感字段不出现：secret 内容全文不得出现在任何输出
        self.assertNotIn("0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5", corpus)

    def test_S3_secret_like_fixture_blocks_or_redacts(self):
        result = self.build(commit=False)
        # 高风险 secret pattern -> READMODEL_PUBLISH_BLOCKED（宁可不生成 Detail）
        mem_secret = self.entry_by_id(result, self.ids["active_room"], "MEMORY",
                                      self.ids["mem_secret"])
        self.assertEqual(mem_secret["publish_status"], "READMODEL_PUBLISH_BLOCKED")
        self.assertEqual(mem_secret["publish_reason"], "secret_pattern_hit")
        self.assertEqual(set(mem_secret["fields"].keys()),
                         {"memory_id", "entity_digest"})  # 只留 id + digest
        # CONFIDENTIAL -> REDACT（内容不生成）
        mem_conf = self.entry_by_id(result, self.ids["active_room"], "MEMORY",
                                    self.ids["mem_conf"])
        self.assertEqual(mem_conf["publish_status"], "READMODEL_PUBLISH_BLOCKED")
        self.assertEqual(mem_conf["publish_reason"], "sensitivity_redacted")
        # 仅关键词命中 -> EMITTED + manifest 报告 flagged_keyword_only
        mem_kw = self.entry_by_id(result, self.ids["active_room"], "MEMORY",
                                  self.ids["mem_kw"])
        self.assertEqual(mem_kw["publish_status"], "EMITTED")
        manifest = json.loads(result["files"]["manifest.json"])
        blocked_ids = [b["entity_id"] for b in manifest["sanitization"]["blocked_entities"]]
        self.assertIn(self.ids["mem_secret"], blocked_ids)
        self.assertIn(self.ids["mem_conf"], blocked_ids)
        self.assertTrue(manifest["sanitization"]["flagged_keyword_only"])
        # sections.blocked 与 catalog 一致
        doc = self.room_doc(result, self.ids["active_room"], "MEMORY")
        self.assertIn(self.ids["mem_secret"], doc["sections"]["blocked"])
        self.assertIn(self.ids["mem_conf"], doc["sections"]["blocked"])

    def test_S4_no_raw_canonical_json_dump(self):
        result = self.build(commit=False)
        files = self.content_files(result)
        # 对投影中每个 canonical 实体：完整 JCS 序列化不得出现在任何输出文件
        for row in self.proj.entities():
            entity = json.loads(row["canonical_json"])
            dump = json.dumps(entity, sort_keys=True, ensure_ascii=False,
                              separators=(",", ":"))
            for path, content in files.items():
                self.assertNotIn(dump, content,
                                 "%s 包含 %s 的完整 canonical_json dump" % (path, row["entity_id"]))
        # 没有 extensions 泄漏（OMIT 字段整体缺席）
        self.assertNotIn("fixture_note", self.corpus_text(result))

    def test_S5_receipt_claim_json_escapes_are_scanned_semantically(self):
        resulting_state = {
            "blockers": [{"item": 'section="FULL" is a legal value'}],
        }
        nested = {
            "fact": 'nested {"quoted":"FULL"} and benign \\a\\ text',
        }
        claim = "\n".join((
            ENGINEERING_RECEIPT_MARKER,
            "resulting_state=" + json.dumps(
                resulting_state, ensure_ascii=False, separators=(",", ":")),
            "facts:",
            "- " + json.dumps(
                nested, ensure_ascii=False, separators=(",", ":")),
        ))
        memory_id = self.append_memory(claim)

        result = self.build(commit=False)

        entry = self.entry_by_id(
            result, self.ids["active_room"], "MEMORY", memory_id)
        self.assertEqual(entry["publish_status"], "EMITTED")
        self.assertEqual(entry["fields"]["claim"], claim)

        for value in (
                {"benign_key": "benign value"},
                {'quoted "benign" key': r"benign \a\ value"},
                {1: "non-string keys stay outside the JSON public boundary"}):
            high, _ = _scan_content(value)
            self.assertFalse(high)

    def test_S6a_unc_dict_keys_are_blocked_across_semantic_layers(self):
        unc_key = r"\\server\share"
        nested = {"outer": {unc_key: "nested"}}
        claim = "\n".join((
            ENGINEERING_RECEIPT_MARKER,
            "facts:",
            "- " + json.dumps(
                {unc_key: "claim-key"}, separators=(",", ":")),
        ))

        for value in ({unc_key: "raw"}, nested, {"claim": claim}):
            high, _ = _scan_content(value)
            self.assertIn(HIGH_RISK_SECRET_PATTERNS[7].pattern, high)

        json_content = json.dumps(
            {unc_key: "escaped-key"}, separators=(",", ":"))
        high, _ = _scan_output_content(
            "rooms/test/memories.json", json_content)
        self.assertIn(HIGH_RISK_SECRET_PATTERNS[7].pattern, high)
        high, _ = _scan_output_content(
            "catalog/knowledge-map.jsonl", json_content + "\n")
        self.assertIn(HIGH_RISK_SECRET_PATTERNS[7].pattern, high)

    def test_S6b_unc_key_blocks_builder_entity_and_claim_end_to_end(self):
        unc_key = r"\\server\share"
        memory_id = "MEM-" + ulid()
        memory = make_memory(
            memory_id, self.ids["active_room"], "benign claim",
            provenance_refs=[self.ids["prov_a"]])
        memory["extensions"] = {"metadata": {unc_key: "present"}}
        event = self.eng.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED",
            producer="INGESTOR", payload={
                "entity_type": "MEMORY", "entity_id": memory_id,
                "entity": memory,
            })
        self.proj.apply_event(event)
        claim = "\n".join((
            ENGINEERING_RECEIPT_MARKER,
            "facts:",
            "- " + json.dumps(
                {unc_key: "claim-key"}, separators=(",", ":")),
        ))
        claim_memory_id = self.append_memory(claim)

        result = self.build(commit=False)

        for blocked_id in (memory_id, claim_memory_id):
            entry = self.entry_by_id(
                result, self.ids["active_room"], "MEMORY", blocked_id)
            self.assertEqual(
                entry["publish_status"], "READMODEL_PUBLISH_BLOCKED")
            self.assertEqual(entry["publish_reason"], "secret_pattern_hit")

    def test_S6_true_unc_remains_blocked_across_semantic_layers(self):
        claims = [
            r"\\Server\Share\file.txt",
            "\n".join((
                ENGINEERING_RECEIPT_MARKER,
                "facts:",
                "- " + json.dumps(
                    {"fact": r"\\server\share\nested.txt"},
                    separators=(",", ":")),
            )),
            "\n".join((
                ENGINEERING_RECEIPT_MARKER,
                "facts:",
                "- " + json.dumps({
                    "fact": json.dumps(
                        {"path": r"\\SERVER\Share\deep.txt"},
                        separators=(",", ":")),
                }, separators=(",", ":")),
            )),
        ]
        memory_ids = [self.append_memory(claim) for claim in claims]

        result = self.build(commit=False)

        for memory_id in memory_ids:
            entry = self.entry_by_id(
                result, self.ids["active_room"], "MEMORY", memory_id)
            self.assertEqual(
                entry["publish_status"], "READMODEL_PUBLISH_BLOCKED")
            self.assertEqual(entry["publish_reason"], "secret_pattern_hit")
        high, _ = _scan_output_content(
            "rooms/test/memories.json",
            json.dumps({"value": r"\\server\share"}))
        self.assertIn(HIGH_RISK_SECRET_PATTERNS[7].pattern, high)

    def test_S7_malformed_structured_claim_falls_back_to_raw_scan(self):
        malformed = "\n".join((
            ENGINEERING_RECEIPT_MARKER,
            "facts:",
            r'- {"\\server\share":"malformed"',
        ))

        high, _ = _scan_content({"claim": malformed})

        self.assertIn(HIGH_RISK_SECRET_PATTERNS[7].pattern, high)
        with self.assertRaises(BuildInvalidError):
            _scan_output_content(
                "rooms/test/memories.json", '{"value":"unterminated}')

    # ======================================================================
    # Determinism T1-T4
    # ======================================================================
    def test_T1_same_input_same_file_set(self):
        a = self.build(commit=False)
        b = self.build(commit=False)
        self.assertEqual(sorted(self.content_files(a)), sorted(self.content_files(b)))
        self.assertEqual(sorted(a["files"]), sorted(b["files"]))

    def test_T2_same_deterministic_hashes(self):
        a = self.build(commit=False)
        b = self.build(commit=False)
        hashes_a = {p: hashlib.sha256(c.encode("utf-8")).hexdigest()
                    for p, c in self.content_files(a).items()}
        hashes_b = {p: hashlib.sha256(c.encode("utf-8")).hexdigest()
                    for p, c in self.content_files(b).items()}
        self.assertEqual(hashes_a, hashes_b)
        # manifest.files 与 output_digest 不依赖 generated_at（§15）
        self.assertEqual(a["manifest"]["files"], b["manifest"]["files"])
        self.assertEqual(a["manifest"]["output_digest"], b["manifest"]["output_digest"])

    def test_T3_manifest_canonical_revision_identical(self):
        a = self.build(commit=False)
        b = self.build(commit=False)
        self.assertEqual(a["manifest"]["canonical_revision"],
                         b["manifest"]["canonical_revision"])
        meta = self.proj.metadata()
        self.assertEqual(a["manifest"]["canonical_revision"],
                         meta["source_canonical_revision"])
        self.assertEqual(a["manifest"]["source_checkpoint_digest"],
                         meta["source_checkpoint_digest"])
        # manifest 只声明 Builder artifact role，不声称 GitHub published
        self.assertEqual(a["manifest"]["artifact_role"], "GENERATED_READMODEL_CANDIDATE")

    def test_T4_fts_ranking_mutation_does_not_alter_truth(self):
        baseline = self.build(commit=False)
        base_hashes = {p: hashlib.sha256(c.encode("utf-8")).hexdigest()
                       for p, c in self.content_files(baseline).items()}
        # 人为改变 FTS 状态：先建立真实 FTS 索引，再篡改 FTS 文件
        fts = Fts5DiscoveryIndex(str(self.root), projection=self.proj)
        fts.create()
        fts.rebuild()
        fts.close()
        fts_path = self.root / "fts5_discovery.sqlite3"
        with open(fts_path, "ab") as f:
            f.write(b"TAMPERED-RANKING-DATA")
        # 同一 canonical state 下 rebuild：truth 内容（current/historical 分类、
        # room isolation、lineage、canonical_revision）完全不变
        tampered = self.build(commit=False)
        tampered_hashes = {p: hashlib.sha256(c.encode("utf-8")).hexdigest()
                           for p, c in self.content_files(tampered).items()}
        self.assertEqual(base_hashes, tampered_hashes)
        self.assertEqual(baseline["manifest"]["canonical_revision"],
                         tampered["manifest"]["canonical_revision"])

    # ======================================================================
    # Isolation I1-I4
    # ======================================================================
    def test_I1_build_leaves_journal_unchanged(self):
        before = journal_hashes(self.root)
        self.build(commit=True)
        after = journal_hashes(self.root)
        self.assertEqual(before, after)

    def test_I2_build_leaves_projection_unchanged(self):
        before = projection_state(self.proj)
        self.build(commit=True)
        after = projection_state(self.proj)
        self.assertEqual(before, after)

    def test_I3_build_leaves_fts_unchanged(self):
        fts = Fts5DiscoveryIndex(str(self.root), projection=self.proj)
        fts.create()
        fts.rebuild()
        fts.close()
        fts_path = self.root / "fts5_discovery.sqlite3"
        before = hashlib.sha256(fts_path.read_bytes()).hexdigest()
        self.build(commit=True)
        after = hashlib.sha256(fts_path.read_bytes()).hexdigest()
        self.assertEqual(before, after)

    def test_I4_github_readmodel_unchanged(self):
        before = (tree_hashes(GITHUB_READMODEL_DIR)
                  if GITHUB_READMODEL_DIR.is_dir() else None)
        self.build(commit=True)
        after = (tree_hashes(GITHUB_READMODEL_DIR)
                 if GITHUB_READMODEL_DIR.is_dir() else None)
        self.assertEqual(before, after)

    # ======================================================================
    # E2E §28：完整候选构建 -> 验证 -> 删除 -> 同 Projection 重建
    # ======================================================================
    def test_e2e_full_cycle_deterministic_rebuild(self):
        journal_before = journal_hashes(self.root)
        projection_before = projection_state(self.proj)

        # ---- Candidate A ----
        out_a = self.root / "candidate-a"
        result_a = self.build(output_dir=out_a, commit=True)
        self.assertEqual(result_a["build_status"], BUILD_STATUS_READY)
        files_a = tree_hashes(out_a)

        # verify Front Door
        readme = (out_a / "README.md").read_text(encoding="utf-8")
        self.assertIn(FRONTDOOR_MARKER, readme)
        self.assertIn("catalog/room-registry.json", readme)
        self.assertIn("catalog/catalog.json", readme)

        # verify ACTIVE/CLOSED scope（磁盘文件）
        registry = json.loads((out_a / "catalog/room-registry.json").read_text(encoding="utf-8"))
        by_id = {r["room_id"]: r for r in registry["rooms"]}
        self.assertTrue(by_id[self.ids["global_room"]]["detail_in_default_scope"])
        self.assertTrue(by_id[self.ids["active_room"]]["detail_in_default_scope"])
        self.assertFalse(by_id[self.ids["closed_room"]]["detail_in_default_scope"])
        self.assertTrue(by_id[self.ids["closed_room"]]["summary_pointer"])
        closed_summary = out_a / by_id[self.ids["closed_room"]]["summary_pointer"]
        self.assertTrue(closed_summary.is_file())
        self.assertIn("EMH_ROOM_SUMMARY", closed_summary.read_text(encoding="utf-8"))

        # verify stale/superseded/disputed history（磁盘 detail 文件）
        active_mem = json.loads((out_a / "rooms" / room_slug(self.ids["active_room"])
                                 / "memories.json").read_text(encoding="utf-8"))
        entries = {e["entity_id"]: e for e in active_mem["entries"]}
        self.assertEqual(entries[self.ids["mem_b"]]["fields"]["freshness_status"], "STALE")
        self.assertEqual(entries[self.ids["mem_a"]]["derived"]["superseded_by"],
                         [self.ids["mem_b"]])
        self.assertEqual(entries[self.ids["mem_x"]]["eligibility"]["status"],
                         "CURRENT_RULING_NOT_COMPUTED")
        self.assertEqual(entries[self.ids["mem_y"]]["eligibility"]["status"],
                         "CURRENT_RULING_NOT_COMPUTED")
        self.assertIn(self.ids["mem_c"], active_mem["sections"]["current_candidates"])

        # ---- DELETE Candidate A ----
        shutil.rmtree(out_a)
        self.assertFalse(out_a.exists())

        # ---- 同一 Projection 重建 Candidate B ----
        out_b = self.root / "candidate-b"
        result_b = self.build(output_dir=out_b, commit=True)
        self.assertEqual(result_b["build_status"], BUILD_STATUS_READY)
        files_b = tree_hashes(out_b)

        # A == B 确定性内容（manifest.json 的 generated_at 为 §15 显式例外）
        content_a = {p: h for p, h in files_a.items() if p != "manifest.json"}
        content_b = {p: h for p, h in files_b.items() if p != "manifest.json"}
        self.assertEqual(sorted(content_a), sorted(content_b), "文件集合必须一致")
        self.assertEqual(content_a, content_b, "确定性文件 hash 必须一致")
        self.assertEqual(result_a["canonical_revision"], result_b["canonical_revision"])
        self.assertEqual(result_a["source_checkpoint_digest"],
                         result_b["source_checkpoint_digest"])
        self.assertEqual(result_a["output_digest"], result_b["output_digest"])
        # room isolation / lineage 完全一致（文件 hash 已隐含；registry 再抽查语义）
        b_registry = json.loads((out_b / "catalog/room-registry.json").read_text(encoding="utf-8"))
        self.assertEqual(registry, b_registry)

        # Journal / Projection unchanged
        self.assertEqual(journal_before, journal_hashes(self.root))
        self.assertEqual(projection_before, projection_state(self.proj))


if __name__ == "__main__":
    unittest.main()
