"""GOAL-EMH-3 Durable Canonical Admission Closure E2E（G1/G2/G3 全链真实执行）。

Durable canonical root：sandbox/alpha-canonical/（持久化路径，跨进程存在；
每次运行重建以保证可重复审计，最后一次运行状态即持久 runtime）。

Phase A（本进程）：
  bootstrap canonical world -> 真实运行事实捕获（router+normalizer 测试
  套件真实执行 stdout，新 bounded source）-> LocalFileAdapter ->
  DRY_RUN（review_packet_digest R）-> explicit approval of R ->
  immutable evidence snapshot -> COMMIT -> Journal -> Checkpoint X ->
  关闭所有句柄。

Phase B（全新子进程 durable_phase2.py，零内存态继承）：
  重开同一 root -> journal chain 校验 -> 加载 checkpoint X -> state_digest /
  canonical_revision / 事件 / 实体 / provenance 对比 -> SQLite rebuild ->
  FTS rebuild -> Read Model Candidate -> 跨进程 replay（零新事件）->
  source mutation（evidence 仍 version A）。

产出：e2e/emh3/durable-e2e-report.json（canonical JSON）。
运行：python e2e/emh3/run_durable_e2e.py
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from tests.runtime.readmodel_fixture_world import build_world  # noqa: E402

from ingestion.adapters.local_file import LocalFileAdapter  # noqa: E402
from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import (  # noqa: E402
    STATUS_COMMITTED_CHECKPOINTED, STATUS_IDEMPOTENT_REPLAY, STATUS_NOT_COMMITTED)

E2E_ROOT = Path(__file__).resolve().parent
DURABLE_ROOT = REPO_ROOT / "sandbox" / "alpha-canonical"
SOURCES_DIR = E2E_ROOT / "sources"
PHASE2 = E2E_ROOT / "durable_phase2.py"
REPORT_PATH = E2E_ROOT / "durable-e2e-report.json"

SOURCE_FILENAME = "durable-ingestion-tests-2026-08-11.txt"
RUN_UNIT = ("tests.ingestion.test_router", "tests.ingestion.test_normalizer")
CLAIM_TPL = ("GOAL-EMH-3 durable closure：router+normalizer 测试套件于 2026-08-11 "
             "真实执行，{n} 个测试全部通过（Ran {n} tests / OK）")
APPROVED_BY = "GOAL-EMH-3-durable-closure-e2e"


def step(name, fn):
    result = fn()
    print("  [ok] %s" % name)
    return result


def main():
    # ---- 0. 重建 durable canonical root（可重复审计） ----
    if DURABLE_ROOT.exists():
        shutil.rmtree(DURABLE_ROOT)
    DURABLE_ROOT.mkdir(parents=True)
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)

    # ---- 1. bootstrap sandbox-alpha canonical world ----
    world = step("bootstrap durable canonical world",
                 lambda: build_world(DURABLE_ROOT))
    world["eng"].close()
    world["proj"].close()
    active_room = world["ids"]["active_room"]

    # ---- 2. 真实运行事实捕获（new bounded evidence，canonical state 中不存在） ----
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", *RUN_UNIT, "-q"],
        cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit("真实测试执行失败（exit=%d）：%s"
                         % (proc.returncode, proc.stdout[-2000:]))
    source_bytes = proc.stdout.encode("utf-8")
    source_file = SOURCES_DIR / SOURCE_FILENAME
    source_file.write_bytes(source_bytes)
    m = re.search(r"Ran (\d+) tests", proc.stdout)
    n_tests = int(m.group(1)) if m else 0
    claim_text = CLAIM_TPL.format(n=n_tests)
    print("  [ok] 真实运行事实捕获: %s（%d bytes, Ran %d tests）"
          % (SOURCE_FILENAME, len(source_bytes), n_tests))

    # ---- 3. adapter + pipeline（root 即 durable canonical root） ----
    adapter = LocalFileAdapter()
    pipeline = IngestionPipeline(str(DURABLE_ROOT), root=str(DURABLE_ROOT),
                                 readmodel_dir=str(DURABLE_ROOT / "readmodel-candidate"))
    env = adapter.ingest(str(source_file), requested_room_id=active_room,
                         source_type="TEST_RESULT")

    # ---- 4. DRY_RUN -> review packet digest R ----
    drep = step("DRY_RUN + review packet",
                lambda: pipeline.dry_run(env, claim_text=claim_text))
    assert drep["status"] == STATUS_NOT_COMMITTED, drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "PUBLIC_SAFE", drep
    digest_r = drep["review_packet_digest"]
    assert [c["entity_type"] for c in drep["candidates"]] == ["PROVENANCE", "MEMORY"]
    print("  [ok] review_packet_digest R = %s" % digest_r)

    # ---- 5. explicit approval of R -> evidence snapshot -> COMMIT 全链 ----
    crep = step("explicit approval + immutable evidence + COMMIT",
                lambda: pipeline.approve(
                    env, claim_text=claim_text, approved_by=APPROVED_BY,
                    approval_note="first durable controlled ingestion (G1-G3 closure)"))
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["approval"]["status"] == "APPROVED", crep
    assert crep["approval"]["approved_by"] == APPROVED_BY, crep
    assert crep["approval"]["review_packet_digest"] == digest_r, crep
    assert crep["evidence"]["verify"] is True, crep
    assert crep["journal_effects"]["events_appended"] == 2, crep
    assert crep["downstream"]["projection"]["health"] == "CURRENT_AT_CHECKPOINT", crep
    assert crep["downstream"]["fts5"]["health"] == "CURRENT_AT_PROJECTION", crep
    rm = crep["downstream"]["read_model"]
    assert rm["build_status"] == "READY", rm
    store = EvidenceStore(str(DURABLE_ROOT))
    assert store.verify(env["source_content_hash"]), "evidence 机械核验失败"
    assert store.load(env["source_content_hash"]) == source_bytes, "evidence 字节不一致"

    # ---- 6. Phase A canonical 快照（重开 read-only，记录跨进程对比基线） ----
    def _phase1_snapshot():
        eng = JournalEngine(str(DURABLE_ROOT))
        eng.open(read_only=True)
        try:
            return {"canonical_revision": eng.canonical_revision(),
                    "state_digest": eng.state.aggregate_digest()}
        finally:
            eng.close()
    snap = step("Phase A canonical snapshot", _phase1_snapshot)
    # 关闭所有句柄：pipeline 无持久句柄，engine/proj 均在 commit 内关闭

    # ---- 7. Phase B：全新进程跨进程重启验证 ----
    proc2 = subprocess.run(
        [sys.executable, str(PHASE2), str(DURABLE_ROOT),
         str(DURABLE_ROOT / "readmodel-candidate"), env["ingestion_id"],
         str(source_file)],
        cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, timeout=600)
    if proc2.returncode != 0:
        raise SystemExit("Phase B 失败（exit=%d）：%s"
                         % (proc2.returncode, proc2.stdout[-4000:]))
    p2 = json.loads(proc2.stdout.strip().splitlines()[-1])
    assert p2["ok"], p2

    # ---- 8. 跨进程断言（G1：same revision/events/entities/provenance） ----
    v = p2["verify"]
    assert v["canonical_revision"] == crep["checkpoint"]["canonical_revision"], v
    assert v["canonical_revision"] == snap["canonical_revision"], v
    assert v["state_digest"] == snap["state_digest"], v
    assert v["checkpoint_id"] == crep["checkpoint"]["checkpoint_id"], v
    assert set(crep["journal_effects"]["new_event_ids"]) <= set(v["event_ids"]), v
    for cand in crep["candidates"]:
        assert any(e["entity_id"] == cand["entity_id"] for e in v["entities"]), v
    prov = next(e for e in v["entities"]
                if e["entity_id"] == crep["candidates"][0]["entity_id"])
    assert prov["entity"]["content_hash"] == env["source_content_hash"], prov
    rb = p2["rebuild"]
    assert rb["projection_health"] == "CURRENT_AT_CHECKPOINT", rb
    assert rb["fts5_health"] == "CURRENT_AT_PROJECTION", rb
    assert rb["readmodel_build_status"] == "READY", rb
    assert rb["checkpoint_digest"] == crep["checkpoint"]["canonical_revision"][len("journal:"):], rb
    rp = p2["replay"]
    assert rp["status"] == STATUS_IDEMPOTENT_REPLAY, rp
    assert rp["events_appended"] == 0 and rp["journal_unchanged"], rp
    assert p2["source_mutation"]["ok"], p2["source_mutation"]
    print("  [ok] Phase B 跨进程验证: revision/state/events/entities/provenance 全一致")
    print("  [ok] replay(跨进程)=%s evidence 不受 source 变更影响=%s"
          % (rp["status"], p2["source_mutation"]["evidence_unchanged"]))

    # ---- 9. 报告 ----
    report = {
        "goal": "GOAL-EMH-3",
        "scenario": "Durable Canonical Admission Closure",
        "durable_canonical_root": str(DURABLE_ROOT),
        "source": {"file": str(source_file), "bytes": len(source_bytes),
                   "content_hash": env["source_content_hash"],
                   "source_type": env["source_type"],
                   "claims": claim_text, "tests_run": n_tests},
        "dry_run": {"status": drep["status"],
                    "sensitivity": drep["sensitivity"]["class"],
                    "admission": drep["admission"]["decision"],
                    "review_packet_digest": digest_r,
                    "candidate_ids": [c["entity_id"] for c in drep["candidates"]]},
        "approval": {"status": crep["approval"]["status"],
                     "approved_by": crep["approval"]["approved_by"],
                     "approved_at": crep["approval"]["approved_at"],
                     "review_packet_digest": crep["approval"]["review_packet_digest"],
                     "candidate_digest": crep["approval"]["candidate_digest"],
                     "binding_source": crep["approval"]["binding_source"]},
        "evidence": {"content_hash": crep["evidence"]["content_hash"],
                     "bytes": crep["evidence"]["bytes"],
                     "path": crep["evidence"]["path"],
                     "verify": crep["evidence"]["verify"],
                     "stored_bytes": len(store.load(env["source_content_hash"]) or b"")},
        "commit": {"status": crep["status"],
                   "events_appended": crep["journal_effects"]["events_appended"],
                   "event_ids": crep["journal_effects"]["new_event_ids"],
                   "checkpoint": crep["checkpoint"],
                   "projection_health": crep["downstream"]["projection"]["health"],
                   "fts5_health": crep["downstream"]["fts5"]["health"],
                   "read_model": {"build_status": rm["build_status"],
                                  "file_count": rm["file_count"],
                                  "output_digest": rm.get("output_digest")}},
        "phase_a_snapshot": snap,
        "phase_b_restart": {
            "verify": {"ok": v["ok"], "canonical_revision": v["canonical_revision"],
                       "checkpoint_id": v["checkpoint_id"],
                       "state_digest": v["state_digest"],
                       "event_count": len(v["event_ids"])},
            "rebuild": {"projection_health": rb["projection_health"],
                        "fts5_health": rb["fts5_health"],
                        "readmodel_build_status": rb["readmodel_build_status"],
                        "readmodel_file_count": rb["readmodel_file_count"]},
            "replay": {"status": rp["status"], "events_appended": rp["events_appended"],
                       "journal_unchanged": rp["journal_unchanged"],
                       "registry_status": rp["registry_status"]},
            "source_mutation": p2["source_mutation"],
        },
        "outcome": "PASS",
    }
    REPORT_PATH.write_text(canonical_json(report) + "\n", encoding="utf-8")
    print("  [ok] %s written" % REPORT_PATH)
    print("OUTCOME: PASS — durable canonical closure 全链跨进程验证成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
