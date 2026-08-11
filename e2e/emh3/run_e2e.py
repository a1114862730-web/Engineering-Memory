"""GOAL-EMH-3 真实 E2E：受控真实摄入管道全链执行（§20/§21/§30）。

执行（每次重建 e2e/emh3 sandbox，保证可重复审计）：
  1. bootstrap：以 readmodel_fixture_world 建立 sandbox-alpha canonical world
     （journal + checkpoint + projection）——既有 canonical state，非新 ingestion；
  2. 真实运行事实：真实执行 ingestion 测试子集并捕获 stdout -> source 文件
     （new bounded evidence source，canonical state 中不存在，无 secret）；
  3. LocalFileAdapter -> Ingestion Envelope -> DRY_RUN -> review packet；
  4. explicit approve -> COMMIT -> Journal Events -> Checkpoint ->
     SQLite Projection -> FTS5 -> Read Model Candidate；
  5. 同一 bundle 重放 -> 零新 canonical mutation；
  6. synthetic-secret bundle -> SECRET_BLOCKED + Journal unchanged。

产出：e2e/emh3/e2e-report.json（canonical JSON）+ 控制台步骤摘要。
运行：python e2e/emh3/run_e2e.py
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from tests.runtime.readmodel_fixture_world import (  # noqa: E402
    build_world, journal_hashes)

from ingestion.adapters.local_file import LocalFileAdapter  # noqa: E402
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402

E2E_ROOT = Path(__file__).resolve().parent
CANONICAL_DIR = E2E_ROOT / "canonical"
SOURCES_DIR = E2E_ROOT / "sources"
PIPELINE_ROOT = E2E_ROOT
READMODEL_DIR = E2E_ROOT / "readmodel-candidate"
REPORT_PATH = E2E_ROOT / "e2e-report.json"

SOURCE_FILENAME = "ingestion-tests-2026-08-11.txt"
SECRET_FILENAME = "synthetic-secret-bundle.txt"

RUN_UNIT = ("tests.ingestion.test_envelope", "tests.ingestion.test_sensitivity")
CLAIM_TPL = ("GOAL-EMH-3 ingestion test suite（envelope+sensitivity）"
             "于 2026-08-11 真实执行，{n} 个测试全部通过（Ran {n} tests / OK）")


def step(name, fn):
    result = fn()
    print("  [ok] %s" % name)
    return result


def main():
    report = {"goal": "GOAL-EMH-3", "scenario": "First Controlled Real Ingestion",
              "run_at": None}

    # ---- 0. 重建 sandbox（可重复执行） ----
    for p in (CANONICAL_DIR, SOURCES_DIR, READMODEL_DIR):
        if p.exists():
            shutil.rmtree(p)
    CANONICAL_DIR.mkdir(parents=True)
    SOURCES_DIR.mkdir(parents=True)

    # ---- 1. bootstrap canonical world ----
    world = step("bootstrap sandbox-alpha canonical world", lambda: build_world(CANONICAL_DIR))
    world["eng"].close()
    world["proj"].close()
    active_room = world["ids"]["active_room"]

    # ---- 2. 真实运行事实：捕获真实测试执行 stdout ----
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", *RUN_UNIT, "-q"],
        cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit("真实测试执行失败（exit=%d）：%s"
                         % (proc.returncode, proc.stdout[-2000:]))
    # unittest 的 TextTestRunner 默认 stream 是 stderr：合并捕获为 source bytes
    source_bytes = proc.stdout.encode("utf-8")
    source_file = SOURCES_DIR / SOURCE_FILENAME
    source_file.write_bytes(source_bytes)
    import re
    m = re.search(r"Ran (\d+) tests", proc.stdout)
    n_tests = int(m.group(1)) if m else 0
    claim_text = CLAIM_TPL.format(n=n_tests)
    print("  [ok] 真实运行事实捕获: %s（Ran %d tests, OK）" % (source_file.name, n_tests))

    # ---- 3. adapter + pipeline ----
    adapter = LocalFileAdapter()
    pipeline = IngestionPipeline(str(CANONICAL_DIR), root=str(PIPELINE_ROOT),
                                 readmodel_dir=str(READMODEL_DIR))
    before_all = journal_hashes(CANONICAL_DIR)

    # ---- 4. DRY_RUN + review packet ----
    env = adapter.ingest(str(source_file), requested_room_id=active_room,
                         source_type="TEST_RESULT")
    drep = step("DRY_RUN", lambda: pipeline.dry_run(env, claim_text=claim_text))
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "PUBLIC_SAFE", drep
    assert [c["entity_type"] for c in drep["candidates"]] == ["PROVENANCE", "MEMORY"]
    assert journal_hashes(CANONICAL_DIR) == before_all, "dry_run 不得写 journal"
    print("  [ok] review packet: admission=%s sensitivity=%s candidates=%d"
          % (drep["admission"]["decision"], drep["sensitivity"]["class"],
             len(drep["candidates"])))

    # ---- 5. explicit approve -> COMMIT 全链 ----
    crep = step("explicit approve + COMMIT",
                lambda: pipeline.approve(env, claim_text=claim_text,
                                         approval_note="E2E real run approve"))
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["journal_effects"]["events_appended"] == 2, crep
    assert crep["downstream"]["projection"]["health"] == "CURRENT_AT_CHECKPOINT", crep
    assert crep["downstream"]["fts5"]["health"] == "CURRENT_AT_PROJECTION", crep
    rm = crep["downstream"]["read_model"]
    assert rm["build_status"] == "READY", rm
    assert rm["canonical_revision"] == crep["checkpoint"]["canonical_revision"], rm
    prov_id = crep["candidates"][0]["entity_id"]
    mem_id = crep["candidates"][1]["entity_id"]

    # canonical 重开验证
    def _verify_canonical():
        eng = JournalEngine(str(CANONICAL_DIR))
        eng.open(read_only=True)
        try:
            p = eng.state.get(prov_id)
            m_ = eng.state.get(mem_id)
            assert p is not None and p[0] == "PROVENANCE", p
            assert m_ is not None and m_[0] == "MEMORY", m_
            assert eng.canonical_revision() == crep["checkpoint"]["canonical_revision"]
            return {"provenance": p[1]["provenance_id"], "memory": m_[1]["memory_id"],
                    "canonical_revision": eng.canonical_revision(),
                    "state_digest": eng.state.aggregate_digest()}
        finally:
            eng.close()
    canonical = step("canonical reopen verification", _verify_canonical)
    jh_after_commit = journal_hashes(CANONICAL_DIR)

    # ---- 6. replay 同一 bundle ----
    rrep = step("replay same bundle",
                lambda: pipeline.approve(env, claim_text=claim_text))
    assert rrep["status"] == "IDEMPOTENT_REPLAY", rrep
    assert rrep["journal_effects"]["events_appended"] == 0, rrep
    assert journal_hashes(CANONICAL_DIR) == jh_after_commit, "重放必须零新事件"
    assert pipeline.registry.get(env["ingestion_id"])["status"] == STATUS_COMMITTED_CHECKPOINTED

    # ---- 7. synthetic-secret bundle ----
    secret_file = SOURCES_DIR / SECRET_FILENAME
    secret_file.write_bytes(
        b"POWERSHELL_FACT demo db password = hunter2 "
        b"api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5\n")
    secret_env = adapter.ingest(str(secret_file), requested_room_id=active_room,
                                source_type="POWERSHELL_FACT")
    jh_before_secret = journal_hashes(CANONICAL_DIR)
    srep = step("synthetic-secret bundle",
                lambda: pipeline.approve(secret_env, claim_text="secret block demo"))
    assert srep["status"] == "SECRET_BLOCKED", srep
    assert srep["journal_effects"]["events_appended"] == 0, srep
    assert journal_hashes(CANONICAL_DIR) == jh_before_secret, "SECRET_BLOCKED 必须零 append"

    # ---- 8. 报告 ----
    report.update({
        "canonical_root": str(CANONICAL_DIR),
        "active_room": active_room,
        "source": {"file": str(source_file),
                   "bytes": len(source_bytes),
                   "content_hash": env["source_content_hash"],
                   "source_type": env["source_type"],
                   "claims": claim_text,
                   "tests_run": n_tests},
        "dry_run": {"status": drep["status"],
                    "sensitivity": drep["sensitivity"]["class"],
                    "admission": drep["admission"]["decision"],
                    "candidate_ids": [c["entity_id"] for c in drep["candidates"]]},
        "commit": {"status": crep["status"],
                   "events_appended": crep["journal_effects"]["events_appended"],
                   "event_ids": crep["journal_effects"]["new_event_ids"],
                   "checkpoint": crep["checkpoint"],
                   "projection_health": crep["downstream"]["projection"]["health"],
                   "fts5_health": crep["downstream"]["fts5"]["health"],
                   "read_model": {"output_dir": rm["output_dir"],
                                  "build_status": rm["build_status"],
                                  "file_count": rm["file_count"],
                                  "output_digest": rm.get("output_digest")}},
        "canonical_verify": canonical,
        "replay": {"status": rrep["status"], "events_appended": 0,
                   "registry_status": pipeline.registry.get(
                       env["ingestion_id"])["status"]},
        "secret_block": {"status": srep["status"], "events_appended": 0,
                         "journal_unchanged": True,
                         "source_content_hash": secret_env["source_content_hash"]},
        "outcome": "PASS",
    })
    REPORT_PATH.write_text(canonical_json(report) + "\n", encoding="utf-8")
    print("  [ok] e2e-report.json written (%s)" % REPORT_PATH)
    print("OUTCOME: PASS — 全链真实执行成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
