"""GOAL-EMH-2 §28 真实 E2E：Journal -> Checkpoint X -> Fresh SQLite Projection X
-> Builder -> Read Model Candidate A -> 验证 -> DELETE -> 同 Projection 重建
-> Candidate B -> A == B 确定性等价 + Journal/Projection/FTS/github-readmodel 不变。

输出：<workspace>/readmodel/generated-v0.1/（Builder artifact，绝不写 github-readmodel/）。
运行：python readmodel/e2e_build_candidate.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # D:\Engineering-Memory

from runtime.readmodel_builder import (
    BUILD_STATUS_READY,
    FRONTDOOR_MARKER,
    ReadModelBuilder,
)
from tests.runtime.readmodel_fixture_world import (
    GITHUB_READMODEL_DIR,
    build_world,
    journal_hashes,
    projection_state,
    tree_hashes,
)

WORKSPACE = Path(__file__).resolve().parents[1]
OUTPUT_DIR = WORKSPACE / "readmodel" / "generated-v0.1"


def room_slug(room_id):
    import re
    slug = re.sub(r"[^a-z0-9]+", "-", room_id.lower()).strip("-")
    return slug or "room"


def main():
    report = {"e2e": {}, "validation": {}, "isolation": {}, "determinism": {}}
    with tempfile.TemporaryDirectory() as td:
        world = build_world(td)
        eng, proj, ids, checkpoint = (world["eng"], world["proj"],
                                      world["ids"], world["checkpoint"])
        try:
            # ---- 不变性基线 ----
            journal_before = journal_hashes(world["data_dir"])
            projection_before = projection_state(proj)
            gh_before = tree_hashes(GITHUB_READMODEL_DIR)
            report["e2e"]["canonical_revision"] = proj.metadata()["source_canonical_revision"]
            report["e2e"]["source_checkpoint_digest"] = proj.metadata()["source_checkpoint_digest"]
            report["e2e"]["projection_health"] = proj.health()
            report["e2e"]["checkpoint_created_at"] = checkpoint["created_at"]

            # ---- Candidate A ----
            builder = ReadModelBuilder(proj, output_dir=str(OUTPUT_DIR))
            result_a = builder.build(commit=True)
            assert result_a["build_status"] == BUILD_STATUS_READY
            report["e2e"]["candidate_a"] = {
                "output_dir": result_a["output_dir"],
                "file_count": result_a["file_count"],
                "output_digest": result_a["output_digest"],
                "generated_at": result_a["generated_at"],
            }
            files_a = tree_hashes(OUTPUT_DIR)

            # ---- verify Front Door ----
            readme = (OUTPUT_DIR / "README.md").read_text(encoding="utf-8")
            assert FRONTDOOR_MARKER in readme, "README 缺少 EMH_FRONTDOOR_V1"
            assert "catalog/room-registry.json" in readme
            assert "catalog/catalog.json" in readme
            assert "EMH_ARTIFACT=GENERATED_READMODEL_CANDIDATE" in readme
            report["validation"]["frontdoor"] = "PASS (README -> registry -> catalog -> scoped detail)"

            # ---- verify ACTIVE/CLOSED scope ----
            registry = json.loads((OUTPUT_DIR / "catalog/room-registry.json")
                                  .read_text(encoding="utf-8"))
            by_id = {r["room_id"]: r for r in registry["rooms"]}
            assert by_id[ids["global_room"]]["detail_in_default_scope"] is True
            assert by_id[ids["active_room"]]["detail_in_default_scope"] is True
            assert by_id[ids["closed_room"]]["detail_in_default_scope"] is False
            summary = (OUTPUT_DIR / by_id[ids["closed_room"]]["summary_pointer"])
            assert summary.is_file() and "EMH_ROOM_SUMMARY" in summary.read_text(encoding="utf-8")
            report["validation"]["room_policy"] = ("PASS (GLOBAL/ACTIVE default; "
                                                   "CLOSED catalog+summary discoverable, "
                                                   "detail explicit-only)")

            # ---- verify stale / superseded / disputed history ----
            mem_doc = json.loads((OUTPUT_DIR / "rooms" / room_slug(ids["active_room"])
                                  / "memories.json").read_text(encoding="utf-8"))
            entries = {e["entity_id"]: e for e in mem_doc["entries"]}
            assert entries[ids["mem_b"]]["fields"]["freshness_status"] == "STALE"
            assert entries[ids["mem_a"]]["derived"]["superseded_by"] == [ids["mem_b"]]
            assert entries[ids["mem_b"]]["derived"]["supersedes"] == [ids["mem_a"]]
            assert entries[ids["mem_x"]]["eligibility"]["status"] == "CURRENT_RULING_NOT_COMPUTED"
            assert entries[ids["mem_y"]]["eligibility"]["status"] == "CURRENT_RULING_NOT_COMPUTED"
            assert ids["mem_c"] in mem_doc["sections"]["current_candidates"]
            assert ids["mem_b"] in mem_doc["sections"]["stale"]
            assert ids["mem_a"] in mem_doc["sections"]["superseded"]
            assert ids["mem_x"] in mem_doc["sections"]["disputed"]
            lineage = (OUTPUT_DIR / "catalog/lineage-index.md").read_text(encoding="utf-8")
            assert "%s -> %s" % (ids["mem_b"], ids["mem_a"]) in lineage
            report["validation"]["history"] = ("PASS (supersession lineage / stale / "
                                               "disputed no-winner / no latest-wins)")

            # ---- sanitization 抽查 ----
            manifest = json.loads((OUTPUT_DIR / "manifest.json").read_text(encoding="utf-8"))
            blocked_ids = [b["entity_id"] for b in manifest["sanitization"]["blocked_entities"]]
            assert ids["mem_secret"] in blocked_ids and ids["mem_conf"] in blocked_ids
            report["validation"]["sanitization"] = (
                "PASS (secret BLOCK / CONFIDENTIAL REDACT; blocked=%d)" % len(blocked_ids))

            # ---- DELETE Candidate A ----
            shutil.rmtree(OUTPUT_DIR)
            assert not OUTPUT_DIR.exists()

            # ---- Candidate B（同一 Projection 重建）----
            result_b = builder.build(commit=True)
            assert result_b["build_status"] == BUILD_STATUS_READY
            files_b = tree_hashes(OUTPUT_DIR)
            report["e2e"]["candidate_b"] = {
                "file_count": result_b["file_count"],
                "output_digest": result_b["output_digest"],
                "generated_at": result_b["generated_at"],
            }

            # ---- A == B 确定性等价（manifest.json 的 generated_at 为 §15 显式例外）----
            content_a = {p: h for p, h in files_a.items() if p != "manifest.json"}
            content_b = {p: h for p, h in files_b.items() if p != "manifest.json"}
            assert sorted(content_a) == sorted(content_b), "文件集合不一致"
            assert content_a == content_b, "确定性文件 hash 不一致"
            assert result_a["canonical_revision"] == result_b["canonical_revision"]
            assert result_a["source_checkpoint_digest"] == result_b["source_checkpoint_digest"]
            assert result_a["output_digest"] == result_b["output_digest"]
            registry_b = json.loads((OUTPUT_DIR / "catalog/room-registry.json")
                                    .read_text(encoding="utf-8"))
            assert registry == registry_b, "Room isolation 不一致"
            lineage_b = (OUTPUT_DIR / "catalog/lineage-index.md").read_text(encoding="utf-8")
            assert lineage == lineage_b, "historical lineage 不一致"
            report["determinism"] = {
                "files_equal": True,
                "hashes_equal": True,
                "canonical_revision_identical": True,
                "room_isolation_identical": True,
                "lineage_identical": True,
                "excluded_from_compare": ["manifest.json(generated_at)"],
                "file_count": len(content_b),
            }

            # ---- 不变性 ----
            assert journal_before == journal_hashes(world["data_dir"]), "Journal 被修改"
            assert projection_before == projection_state(proj), "Projection 被修改"
            assert gh_before == tree_hashes(GITHUB_READMODEL_DIR), "github-readmodel 被修改"
            report["isolation"] = {
                "journal_unchanged": True,
                "projection_unchanged": True,
                "github_readmodel_unchanged": True,
            }
        finally:
            proj.close()
            eng.close()

    # ---- 最终报告 ----
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("\nE2E PASS: readmodel/generated-v0.1/ 为最终 candidate B（artifact_role=GENERATED_READMODEL_CANDIDATE）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
