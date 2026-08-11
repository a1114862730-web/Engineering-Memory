"""GOAL-EMH-5 Phase 1：Canonical Mainline 受控文件系统迁移（§2/§3/§23）。

迁移前仅当 Phase 0 机械证明 continuation（APPROVE_RELOCATION）才执行：

  1. copy sandbox/alpha-canonical/ -> canonical-main/（完整目录镜像）
  2. 迁移后逐文件 SHA-256 与 Phase 0 快照字节级对比（Journal/Checkpoint/head/
     SQLite/evidence/ingestion 全部一致）
  3. read-only 重开 canonical-main：Journal 链 + checkpoint 链 + state_digest
     重建比对 + canonical_revision 一致
  4. 六项 identical 断言（§3）全部通过后，删除原 sandbox/alpha-canonical，
     在 sandbox/ 下留下迁移记录（工程文档，不产生任何 Canonical Event）
  5. 任何一步失败 -> MAINLINE_CONTINUITY_NOT_PROVEN -> STOP（不删除原目录）

产出：e2e/emh5/relocation-report.json
运行：python e2e/emh5/relocate_mainline.py
"""
import hashlib
import json
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402

SRC = REPO_ROOT / "sandbox" / "alpha-canonical"
DST = REPO_ROOT / "canonical-main"
VERIFY_REPORT = Path(__file__).resolve().parent / "mainline-verify-report.json"
REPORT_PATH = Path(__file__).resolve().parent / "relocation-report.json"


def file_hashes(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def open_snapshot(root):
    """read-only 打开 root 并取 canonical 事实（revision/state_digest/事件/实体集）。"""
    eng = JournalEngine(str(root))
    eng.open(read_only=True)
    try:
        events = eng.journal.load(read_only=True)[0]
        cp = eng.checkpoints.latest
        return {
            "canonical_revision": eng.canonical_revision(),
            "checkpoint_id": cp["checkpoint_id"],
            "checkpoint_digest": cp["checkpoint_digest"],
            "state_digest": eng.state.aggregate_digest(),
            "event_count": len(events),
            "event_digests": [ev["event_digest"] for ev in events],
            "entity_set": sorted(eng.state.entity_ids()),
            "journal_bytes": (root / "events.jsonl").read_bytes(),
        }
    finally:
        eng.close()


def main():
    print("== Phase 1: Canonical Mainline controlled relocation ==")
    verify = json.loads(VERIFY_REPORT.read_text(encoding="utf-8"))
    if verify["checkpoint"]["canonical_revision"] is None:
        raise SystemExit("Phase 0 未通过——禁止迁移（MAINLINE_CONTINUITY_NOT_PROVEN）")
    if DST.exists():
        raise SystemExit("目标路径已存在，拒绝覆盖: %s" % DST)

    # ---- 1. copy 完整目录镜像 ----
    shutil.copytree(SRC, DST)
    print("  [ok] copytree %s -> %s" % (SRC, DST))

    # ---- 2. 迁移后逐文件 SHA-256 对比（字节级 identical）----
    before = verify["file_snapshot"]
    after = file_hashes(DST)
    missing = sorted(set(before) - set(after))
    extra = sorted(set(after) - set(before))
    differ = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    if missing or extra or differ:
        raise SystemExit(
            "文件字节不一致（MAINLINE_CONTINUITY_NOT_PROVEN）：missing=%s extra=%s differ=%s"
            % (missing, extra, differ))
    print("  [ok] 迁移后文件字节级 identical: %d files" % len(after))

    # ---- 3. read-only 重开 DST：canonical 事实一致 ----
    src_snap = open_snapshot(SRC)
    dst_snap = open_snapshot(DST)
    checks = {
        "journal_bytes_identical": src_snap["journal_bytes"] == dst_snap["journal_bytes"],
        "event_digests_identical": src_snap["event_digests"] == dst_snap["event_digests"],
        "checkpoint_digests_identical":
            src_snap["checkpoint_digest"] == dst_snap["checkpoint_digest"],
        "canonical_revision_identical":
            src_snap["canonical_revision"] == dst_snap["canonical_revision"],
        "state_digest_identical": src_snap["state_digest"] == dst_snap["state_digest"],
        "entity_set_identical": src_snap["entity_set"] == dst_snap["entity_set"],
    }
    if not all(checks.values()):
        raise SystemExit("canonical 事实不一致（MAINLINE_CONTINUITY_NOT_PROVEN）: %s" % checks)
    print("  [ok] 六项 identical 全部通过: %s" % checks)

    # ---- 4. 删除原目录（验证通过后；迁移记录留在 sandbox/）----
    shutil.rmtree(SRC)
    (REPO_ROOT / "sandbox" / "alpha-canonical.RELOCATED.md").write_text(
        "GOAL-EMH-5: sandbox/alpha-canonical 已受控迁移至 canonical-main/\n"
        "（canonical_revision=%s，字节级 identical，零新 Canonical Event）。\n"
        "详细证明：e2e/emh5/relocation-report.json。\n" % dst_snap["canonical_revision"],
        encoding="utf-8")
    print("  [ok] 原 sandbox/alpha-canonical 已移除（迁移记录保留）")

    # ---- 5. 报告 ----
    report = {
        "goal": "GOAL-EMH-5",
        "phase": "1-relocation",
        "source_root": str(SRC),
        "target_root": str(DST),
        "source_snapshot": {k: v for k, v in src_snap.items()
                            if k != "journal_bytes" and k != "event_digests"},
        "target_snapshot": {k: v for k, v in dst_snap.items()
                            if k != "journal_bytes" and k != "event_digests"},
        "file_compare": {"file_count": len(after), "missing": missing,
                         "extra": extra, "differ": differ},
        "six_identity_checks": checks,
        "new_canonical_events_created": 0,
        "outcome": "PASS",
    }
    REPORT_PATH.write_text(canonical_json(report) + "\n", encoding="utf-8")
    print("  [ok] %s written" % REPORT_PATH)
    print("OUTCOME: PASS — canonical-main 激活（零新 Canonical Event）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
