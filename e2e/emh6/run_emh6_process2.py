"""GOAL-EMH-6 Process 2：Observation B（真实历史 Git revision deaec13）。

重新打开 canonical-main（Process 1 已 checkpoint R1 并 close）-> 只读记录 R1
-> GitFileAdapter 读 PRODUCT_NORTH_STAR.md @ deaec13（新增 §1.1 PRODUCT_CORE_GATE
的真实历史版本）-> DRY_RUN -> review packet（含 possible historical evolution
提示）-> explicit approval -> COMMIT -> checkpoint -> close。

§7：A→B 内容真实不同，不自动 SUPERSEDES；历史与当前 observation 分别保留。
产出：e2e/emh6/reports/process2-report.json
运行：python e2e/emh6/run_emh6_process2.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.jcs import canonical_json  # noqa: E402

from common import (  # noqa: E402
    CANONICAL_ROOT, CLAIM_B, COMMIT_A, COMMIT_B, FrictionCounter, GIT_PATH,
    QUANT_REPO, QUANT_ROOM_ID, REPORTS_DIR, REVIEW_NOTE_B, REVIEWER, open_ro,
    registry_entries, snapshot, write_json,
)
from ingestion.adapters.git_file import GitFileAdapter  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED  # noqa: E402

REPORT1 = REPORTS_DIR / "process1-report.json"


def main():
    print("== GOAL-EMH-6 Process 2: Observation B (git revision deaec13) ==")
    friction = FrictionCounter("process2")
    p1 = json.loads(REPORT1.read_text(encoding="utf-8"))
    r1_expected = p1["final_r1"]

    eng = open_ro()
    try:
        r1 = snapshot(eng)
    finally:
        eng.close()
    friction.step("reopen canonical-main + R1 只读核验（跨进程一致性）")
    # 跨进程：Process 1 的 R1 必须原样重现（durable restart，零状态继承）
    assert r1 == r1_expected, (r1, r1_expected)
    print("    R1 (reopened)  = %s" % r1["canonical_revision"])
    print("    R1 state_digest= %s" % r1["state_digest"])

    # ---- source capture：真实 committed blob @ deaec13 ----
    friction.step("GitFileAdapter source capture (commit deaec13, PRODUCT_NORTH_STAR.md)")
    adapter = GitFileAdapter()
    result = adapter.ingest(str(QUANT_REPO), COMMIT_B, GIT_PATH,
                            requested_room_id=QUANT_ROOM_ID)
    assert result.source_revision == COMMIT_B, result.source_revision
    env = result.to_envelope()
    meta = result.source_metadata
    print("    source_ref     = %s" % env["source_ref"])
    print("    source_revision= %s" % env["source_revision"])
    print("    content_hash   = %s" % env["source_content_hash"])
    print("    blob_sha1      = %s" % meta["object_sha"])
    print("    bytes          = %s" % env["payload"]["source_byte_count"])
    # §5：revision identity 必须不同（即使内容巧合相同也保持 SAME_CONTENT_NEW_SOURCE_REVISION）
    assert env["source_revision"] != p1["source"]["commit"], "revision 必须不同"
    assert env["source_content_hash"] != p1["source"]["content_hash"], \
        "observation B 与 A 内容不同（真实历史 diff：新增 §1.1）"

    # ---- DRY_RUN ----
    friction.step("DRY_RUN + review packet 审阅（含 possible historical evolution 提示）")
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    drep = pipeline.dry_run(env, claim_text=CLAIM_B, memory_type="FACT",
                            confidence="HIGH", sensitivity_class="PUBLIC")
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "UNKNOWN_REVIEW_REQUIRED", drep
    assert drep["journal_effects"]["events_appended"] == 0, drep
    digest_r = drep["review_packet_digest"]
    print("    review_packet_digest = %s" % digest_r)
    print("    review packet: %s" % canonical_json(drep["review_packet"]))
    # §7：review 阶段显式提示 possible historical evolution（不自动 SUPERSEDES）
    print("    [review-hint] possible historical evolution: observation A (cb6eeda)"
          " 与 B (deaec13) 内容不同（B 新增 §1.1 PRODUCT_CORE_GATE）——不自动生成"
          " SUPERSEDES；canonical relation 仅可由人工裁决。")
    friction.step("review 裁决：claim grounded；sensitivity 人工裁定 PUBLIC；"
                  "historical evolution 提示已记录，不自动 SUPERSEDES")

    # ---- approval -> COMMIT ----
    friction.step("approve + COMMIT (approved_by=GOAL-EMH-6-human-review-session)")
    crep = pipeline.approve(
        env, claim_text=CLAIM_B, memory_type="FACT", confidence="HIGH",
        sensitivity_class="PUBLIC", approved_by=REVIEWER,
        approval_note=REVIEW_NOTE_B)
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["approval"]["status"] == "APPROVED", crep
    assert crep["approval"]["review_packet_digest"] == digest_r, crep
    assert crep["approval"]["candidate_digest"], crep
    assert crep["evidence"]["verify"] is True, crep
    assert crep["journal_effects"]["events_appended"] == 2, crep
    friction.file(crep["receipt_path"])
    friction.file(crep["evidence"]["path"])
    print("    ingestion_id   = %s" % env["ingestion_id"])
    print("    events         = %s" % crep["journal_effects"]["new_event_ids"])
    print("    checkpoint     = %s" % crep["checkpoint"]["checkpoint_id"])
    print("    revision       = %s" % crep["checkpoint"]["canonical_revision"])

    # ---- R2 快照 ----
    eng = open_ro()
    try:
        r2 = snapshot(eng)
    finally:
        eng.close()
    assert r2["canonical_revision"] == crep["checkpoint"]["canonical_revision"], r2
    assert r2["event_count"] == r1["event_count"] + 2, r2
    print("    R2 canonical_revision = %s" % r2["canonical_revision"])
    print("    R2 state_digest      = %s" % r2["state_digest"])

    report = {
        "goal": "GOAL-EMH-6", "process": 2, "observation": "B",
        "type": "GIT_FILE_HISTORICAL",
        "source": {
            "repository": str(QUANT_REPO),
            "remote": "https://github.com/a1114862730-web/quant-research-workbench.git",
            "commit": COMMIT_B, "path": GIT_PATH,
            "blob_sha1": meta["object_sha"],
            "content_hash": env["source_content_hash"],
            "source_ref": env["source_ref"],
            "bytes": env["payload"]["source_byte_count"],
        },
        "source_revision_A": COMMIT_A,
        "source_revision_B": COMMIT_B,
        "revision_identity": {"source_revision_A != source_revision_B": True},
        "content_identity": {"content_hash_A != content_hash_B": True},
        "possible_historical_evolution": {
            "noted_in_review": True,
            "automatic_supersession": "DISABLED",
            "canonical_supersedes_relation": "NOT_REQUIRED",
        },
        "dry_run": {"status": drep["status"],
                    "sensitivity": drep["sensitivity"]["class"],
                    "admission": drep["admission"]["decision"],
                    "review_packet_digest": digest_r},
        "approval": {"status": crep["approval"]["status"],
                     "approved_by": crep["approval"]["approved_by"],
                     "approved_at": crep["approval"]["approved_at"],
                     "review_packet_digest": crep["approval"]["review_packet_digest"],
                     "candidate_digest": crep["approval"]["candidate_digest"]},
        "canonical_events": crep["journal_effects"]["new_event_ids"],
        "checkpoint": crep["checkpoint"],
        "final_r2": r2,
        "friction": friction.to_dict(len(registry_entries())),
    }
    write_json(REPORTS_DIR / "process2-report.json", report)
    print("OUTCOME: PASS — Process 2 closed (observation B committed, checkpoint R2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
