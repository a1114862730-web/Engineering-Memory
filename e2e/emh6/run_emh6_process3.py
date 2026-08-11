"""GOAL-EMH-6 Process 3：Observation C（真实 Runtime Receipt，point-in-time）。

重新打开 canonical-main（Process 2 已 checkpoint R2 并 close）-> 只读记录 R2
-> operator 显式 read-only 执行（git status -sb --untracked-files=all + git
rev-parse HEAD，RuntimeReceiptAdapter 不执行命令）-> receipt 文件（含
observation_time）-> DRY_RUN -> explicit approval -> COMMIT -> checkpoint -> close。

§9 temporal semantics：claim 只描述 observation_time 时刻的状态 X；同时修正
GOAL-EMH-5 carry-forward 的 observation_time report 字段错位（仅 report
compatibility 层；Canonical Schema 不动）。
产出：e2e/emh6/reports/process3-report.json、e2e/emh6/sources/runtime-receipt-*.txt
运行：python e2e/emh6/run_emh6_process3.py
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.engine import now_iso  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402

from common import (  # noqa: E402
    CANONICAL_ROOT, CLAIM_C, FrictionCounter, QUANT_REPO, QUANT_ROOM_ID,
    REPORTS_DIR, REVIEW_NOTE_C, REVIEWER, SOURCES_DIR, open_ro, registry_entries,
    snapshot, write_json,
)
from ingestion.adapters.runtime_receipt import RuntimeReceiptAdapter  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED  # noqa: E402

REPORT2 = REPORTS_DIR / "process2-report.json"


def capture_receipt():
    """operator 显式 read-only 执行（§8：runtime adapter 自身不执行命令）。"""
    cmds = [["git", "-C", str(QUANT_REPO), "status", "-sb", "--untracked-files=all"],
            ["git", "-C", str(QUANT_REPO), "rev-parse", "HEAD"]]
    outputs = []
    for cmd in cmds:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              shell=False, timeout=60)
        if proc.returncode != 0:
            raise SystemExit("read-only git 命令失败: %s" % proc.stdout[-2000:])
        outputs.append(proc.stdout.decode("utf-8", errors="replace").rstrip())
    status_out, head_out = outputs
    obs_time = now_iso()
    receipt = "\n".join([
        "EMH_RUNTIME_OPERATIONAL_RECEIPT",
        "receipt_kind: RUNTIME_RECEIPT",
        "observation_time: %s" % obs_time,
        "repository: quant-research-workbench",
        "remote: https://github.com/a1114862730-web/quant-research-workbench.git",
        "commands:",
        "  - git status -sb --untracked-files=all",
        "  - git rev-parse HEAD",
        "git_status_output:",
        "\n".join("  " + ln for ln in status_out.splitlines()),
        "git_rev_parse_head_output:",
        "  %s" % head_out,
        "",
    ])
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    receipt_file = SOURCES_DIR / "runtime-receipt-quant-git-2026-08-11-emh6.txt"
    receipt_file.write_bytes(receipt.encode("utf-8"))
    return receipt_file, obs_time, status_out, head_out


def main():
    print("== GOAL-EMH-6 Process 3: Observation C (runtime receipt) ==")
    friction = FrictionCounter("process3")
    p2 = json.loads(REPORT2.read_text(encoding="utf-8"))
    r2_expected = p2["final_r2"]

    eng = open_ro()
    try:
        r2 = snapshot(eng)
    finally:
        eng.close()
    friction.step("reopen canonical-main + R2 只读核验（跨进程一致性）")
    assert r2 == r2_expected, (r2, r2_expected)
    print("    R2 (reopened)  = %s" % r2["canonical_revision"])
    print("    R2 state_digest= %s" % r2["state_digest"])

    # ---- read-only runtime capture（operator 层执行）----
    friction.step("read-only runtime capture (git status -sb + git rev-parse HEAD)")
    receipt_file, obs_time, status_out, head_out = capture_receipt()
    friction.file(receipt_file)
    print("    receipt file = %s（%d bytes）" % (receipt_file.name,
                                                 receipt_file.stat().st_size))
    print("    observation_time = %s" % obs_time)

    # ---- adapter -> DRY_RUN ----
    friction.step("RuntimeReceiptAdapter ingest + DRY_RUN + review packet 审阅")
    adapter = RuntimeReceiptAdapter()
    result = adapter.ingest(
        str(receipt_file), receipt_kind="RUNTIME_RECEIPT",
        requested_room_id=QUANT_ROOM_ID,
        source_ref="runtime-receipt://quant-research-workbench/"
                   "git-working-tree-2026-08-11-emh6")
    env = result.to_envelope()
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    drep = pipeline.dry_run(env, claim_text=CLAIM_C, memory_type="FACT",
                            confidence="HIGH")
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "PUBLIC_SAFE", drep
    assert drep["journal_effects"]["events_appended"] == 0, drep
    digest_r = drep["review_packet_digest"]
    print("    source_ref     = %s" % env["source_ref"])
    print("    content_hash   = %s" % env["source_content_hash"])
    print("    review_packet_digest = %s" % digest_r)
    print("    review packet: %s" % canonical_json(drep["review_packet"]))
    friction.step("review 裁决：temporal observation semantics 保留；PUBLIC_SAFE")

    # ---- approval -> COMMIT ----
    friction.step("approve + COMMIT (approved_by=GOAL-EMH-6-human-review-session)")
    crep = pipeline.approve(
        env, claim_text=CLAIM_C, memory_type="FACT", confidence="HIGH",
        approved_by=REVIEWER, approval_note=REVIEW_NOTE_C)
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

    # ---- R3 快照 ----
    eng = open_ro()
    try:
        r3 = snapshot(eng)
    finally:
        eng.close()
    assert r3["canonical_revision"] == crep["checkpoint"]["canonical_revision"], r3
    assert r3["event_count"] == r2["event_count"] + 2, r3
    print("    R3 canonical_revision = %s" % r3["canonical_revision"])
    print("    R3 state_digest      = %s" % r3["state_digest"])

    report = {
        "goal": "GOAL-EMH-6", "process": 3, "observation": "C",
        "type": "RUNTIME_OBSERVATION",
        "source": {
            "receipt_file": receipt_file.name,
            "source_ref": env["source_ref"],
            "content_hash": env["source_content_hash"],
            "bytes": env["payload"]["source_byte_count"],
        },
        # §9 修正：observation_time 取自 receipt 文件内 observation_time 字段
        #（GOAL-EMH-5 phaseA-report 曾误将 branch_line 存入 observation_time；
        #  此处为 ingestion/report compatibility layer 修正，Canonical Schema 未改）
        "observation_time": obs_time,
        "observation_time_field_fixed": True,
        "git_status": {"branch_line": status_out.splitlines()[0],
                       "modified": [ln.strip() for ln in status_out.splitlines()
                                    if ln.startswith(" M ")],
                       "untracked": [ln.strip() for ln in status_out.splitlines()
                                     if ln.startswith("??")],
                       "head": head_out},
        "temporal_semantics": "claim 仅描述 observation_time 时刻的 working tree 状态",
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
        "final_r3": r3,
        "friction": friction.to_dict(len(registry_entries())),
    }
    write_json(REPORTS_DIR / "process3-report.json", report)
    print("OUTCOME: PASS — Process 3 closed (observation C committed, checkpoint R3)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
