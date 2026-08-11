"""GOAL-EMH-6 Process 1：Observation A（真实历史 Git revision cb6eeda）。

只读记录基线 R0（GOAL-EMH-5 封板状态）-> GitFileAdapter 读
PRODUCT_NORTH_STAR.md @ cb6eeda（exact committed blob bytes）-> DRY_RUN
-> review packet 展示 -> explicit approval -> COMMIT -> checkpoint -> close。

本进程结束后立即退出（零状态继承）；Process 2 重新打开 canonical-main。
产出：e2e/emh6/reports/process1-report.json
运行：python e2e/emh6/run_emh6_process1.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.jcs import canonical_json  # noqa: E402

from common import (  # noqa: E402
    CANONICAL_ROOT, CLAIM_A, COMMIT_A, FrictionCounter, GIT_PATH, QUANT_PROJECT_ID,
    QUANT_REPO, QUANT_ROOM_ID, REPORTS_DIR, REVIEW_NOTE_A, REVIEWER, open_ro,
    registry_entries, snapshot, write_json,
)
from ingestion.adapters.git_file import GitFileAdapter  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED  # noqa: E402


def main():
    print("== GOAL-EMH-6 Process 1: Observation A (git revision cb6eeda) ==")
    friction = FrictionCounter("process1")
    eng = open_ro()
    try:
        r0 = snapshot(eng)
    finally:
        eng.close()
    friction.step("baseline R0 只读记录 (canonical_revision/state_digest/sequence)")
    print("    R0 canonical_revision = %s" % r0["canonical_revision"])
    print("    R0 state_digest      = %s" % r0["state_digest"])
    print("    R0 sequence          = %s" % r0["last_event_sequence"])
    # GOAL-EMH-5 封板基线断言（R0 不变即继续从已封板 world 出发）
    assert r0["canonical_revision"] == \
        "journal:ad515df169f6d3c73c426056087157beb982dbee09fc98cbad8ef96c54e90571", r0
    assert r0["state_digest"] == \
        "d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc", r0
    assert r0["last_event_sequence"] == 35, r0
    assert r0["checkpoint_id"] == "CHK-01KZQ41TH2F9N2A8B7CHATQBF3", r0

    # ---- source capture：真实 committed blob @ cb6eeda ----
    friction.step("GitFileAdapter source capture (commit cb6eeda, PRODUCT_NORTH_STAR.md)")
    adapter = GitFileAdapter()
    result = adapter.ingest(str(QUANT_REPO), COMMIT_A, GIT_PATH,
                            requested_room_id=QUANT_ROOM_ID)
    assert result.source_revision == COMMIT_A, result.source_revision
    env = result.to_envelope()
    meta = result.source_metadata
    print("    source_ref     = %s" % env["source_ref"])
    print("    source_revision= %s" % env["source_revision"])
    print("    content_hash   = %s" % env["source_content_hash"])
    print("    blob_sha1      = %s" % meta["object_sha"])
    print("    bytes          = %s" % env["payload"]["source_byte_count"])

    # ---- DRY_RUN：zero append + review packet ----
    friction.step("DRY_RUN + review packet 审阅")
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    drep = pipeline.dry_run(env, claim_text=CLAIM_A, memory_type="FACT",
                            confidence="HIGH", sensitivity_class="PUBLIC")
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "UNKNOWN_REVIEW_REQUIRED", drep
    assert drep["journal_effects"]["events_appended"] == 0, drep
    digest_r = drep["review_packet_digest"]
    print("    review_packet_digest = %s" % digest_r)
    print("    review packet: %s" % canonical_json(drep["review_packet"]))
    friction.step("review 裁决：claim grounded 于 source 原文；sensitivity 人工裁定 PUBLIC")

    # ---- explicit approval -> COMMIT -> checkpoint（pipeline 内部）----
    friction.step("approve (approved_by=GOAL-EMH-6-human-review-session) + COMMIT")
    crep = pipeline.approve(
        env, claim_text=CLAIM_A, memory_type="FACT", confidence="HIGH",
        sensitivity_class="PUBLIC", approved_by=REVIEWER,
        approval_note=REVIEW_NOTE_A)
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["approval"]["status"] == "APPROVED", crep
    assert crep["approval"]["approved_by"] == REVIEWER, crep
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

    # ---- 只读快照 R1 + report ----
    eng = open_ro()
    try:
        r1 = snapshot(eng)
    finally:
        eng.close()
    assert r1["canonical_revision"] == crep["checkpoint"]["canonical_revision"], r1
    assert r1["event_count"] == r0["event_count"] + 2, r1
    print("    R1 canonical_revision = %s" % r1["canonical_revision"])
    print("    R1 state_digest      = %s" % r1["state_digest"])

    report = {
        "goal": "GOAL-EMH-6", "process": 1, "observation": "A",
        "type": "GIT_FILE_HISTORICAL",
        "source": {
            "repository": str(QUANT_REPO),
            "remote": "https://github.com/a1114862730-web/quant-research-workbench.git",
            "commit": COMMIT_A, "path": GIT_PATH,
            "blob_sha1": meta["object_sha"],
            "content_hash": env["source_content_hash"],
            "source_ref": env["source_ref"],
            "bytes": env["payload"]["source_byte_count"],
        },
        "baseline_r0": r0,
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
        "final_r1": r1,
        "friction": friction.to_dict(len(registry_entries())),
    }
    write_json(REPORTS_DIR / "process1-report.json", report)
    print("OUTCOME: PASS — Process 1 closed (observation A committed, checkpoint R1)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
