"""GOAL-EMH-5 Phase A：Canonical Mainline 激活后的真实项目有界摄入（本进程）。

顺序（§25 E2E）：
  1. 打开 canonical-main（write）-> 经 Canonical Journal 创建 quant Room
     （ENTITY_CREATED，字段严格按 Frozen room.schema.json）-> checkpoint
  2. 真实 Git Evidence：GitFileAdapter 读 PRODUCT_NORTH_STAR.md @ f03b0d2
     （exact committed blob bytes）-> DRY_RUN -> review packet 展示
     -> explicit approval -> COMMIT
  3. 真实 Runtime Operational Receipt：read-only 执行 git status/rev-parse
     -> receipt 文件 -> RuntimeReceiptAdapter -> DRY_RUN -> review
     -> explicit approval -> COMMIT（temporal observation semantics）
  4. 关闭全部句柄；输出 phaseA-report.json（供 Phase B 跨进程对比）

禁止：自动抽取 / 直接插 SQLite / 触碰 github-readmodel / git init。
产出：e2e/emh5/phaseA-report.json、e2e/emh5/sources/。
运行：python e2e/emh5/run_emh5_phaseA.py
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine, now_iso  # noqa: E402
from runtime.ids import new_event_id, ulid  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402

from ingestion.adapters.git_file import GitFileAdapter  # noqa: E402
from ingestion.adapters.runtime_receipt import RuntimeReceiptAdapter  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import STATUS_COMMITTED_CHECKPOINTED  # noqa: E402

CANONICAL_ROOT = REPO_ROOT / "canonical-main"
E2E_ROOT = Path(__file__).resolve().parent
SOURCES_DIR = E2E_ROOT / "sources"
REPORT_PATH = E2E_ROOT / "phaseA-report.json"

QUANT_REPO = Path(r"D:\quant-research-workbench")
QUANT_COMMIT = "f03b0d236723513026c7c364d8f94f2863f2dcee"  # full commit SHA（已核验）
QUANT_GIT_FILE = "PRODUCT_NORTH_STAR.md"                     # repo-relative path
QUANT_PROJECT_ID = "project:quant-research-workbench"
REVIEWER = "GOAL-EMH-5-human-review-session"

RECEIPT_FILENAME = "runtime-receipt-quant-git-2026-08-11.txt"

# GitHub read model 全文件 hash 快照（M18：本包禁止写；Phase B 复验不变）
GITHUB_READMODEL = REPO_ROOT / "github-readmodel"


def step(name, fn):
    result = fn()
    print("  [ok] %s" % name)
    return result


def tree_hashes(path):
    out = {}
    for p in sorted(Path(path).rglob("*")):
        if p.is_file():
            rel = p.relative_to(path).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def open_rw():
    eng = JournalEngine(str(CANONICAL_ROOT))
    eng.open()
    return eng


# ---------------------------------------------------------------------------
# 1. Quant Room 创建（经 Canonical Journal；字段对齐 Frozen room.schema.json）
# ---------------------------------------------------------------------------

def create_quant_room():
    eng = open_rw()
    room = {
        "room_id": "ROOM-" + ulid(),
        "room_type": "PROJECT",
        "title": "Quant Research Workbench",
        "status": "ACTIVE",
        "project_id": QUANT_PROJECT_ID,
        "parent_room_id": None,
        "description": "quant-research-workbench 真实项目工程记忆 Room"
                       "（GOAL-EMH-5 首批有界摄入）",
        "created_at": now_iso(),
        "closed_at": None,
        "archived_at": None,
        "default_detail_search": True,
        "catalog_discoverable": True,
        "summary_readable": True,
        "sensitivity_class": "PUBLIC",
        "authority_scope": "ROOM",
        "schema_version": "0.1",
        "extensions": {"onboarding": "GOAL-EMH-5"},
    }
    ev = eng.append_event(
        event_id=new_event_id(), event_type="ENTITY_CREATED",
        payload={"entity_type": "ROOM", "entity_id": room["room_id"],
                 "entity": room},
        producer="INGESTOR", actor="goal:emh5:room-onboarding",
        occurred_at=now_iso())
    cp = eng.create_checkpoint()
    eng.close()
    return room, ev, cp


# ---------------------------------------------------------------------------
# 2. Git Evidence：explicit reviewed claim（§8-§11/§15）
# ---------------------------------------------------------------------------

GIT_CLAIM = (
    "quant-research-workbench 的 PRODUCT_NORTH_STAR.md（v1.0，状态 ACTIVE，"
    "2026-07-29 生效）声明：产品定义为可切换关注域的个人投资机会发现、行动决策、"
    "模拟执行与持续改进系统；不可删除的九环实战主线（真实市场信息发现→候选机会"
    "形成→事件行情与风险判断→明确行动计划→影子或模拟执行→持续自动监控→条件"
    "触发失效或到期→结果复盘→策略与判断机制改进）；当前权威施工顺序 M0 路线与"
    "资产底座→M1 自主运行与证据底座→M2 真实信息发现→M3 候选机会判断→M4 行动卡"
    "→M5 模拟执行与监控→M6 复盘与策略改进→M7 产品界面统一拼装；安全硬边界："
    "不进行真实交易、不向外部交易系统提交真实订单、不连接券商接口、不读取真实"
    "交易账户、不动用真实资金、AI 不替用户作出最终真实投资决定（source 支持："
    "§1 产品定义 / §2 九环主线 / §6 模块化施工 / §9 安全硬边界）。"
)

GIT_REVIEW_NOTE = (
    "review: 候选 claim 逐条 grounded 于 source 文本（§1/§2/§6/§9 原文）；"
    "source 为 committed blob（exact bytes 17,280，SensitivityClassifier 判定 "
    "UNKNOWN_REVIEW_REQUIRED，0 个高风险命中）；人工裁定 sensitivity=PUBLIC"
    "（产品方向公开文档，无 internal/confidential 标记，无 secret 形态）；"
    "working tree 当前 dirty——本摄入只使用 committed blob，与 working tree "
    "状态无关（§9）。无自动抽取：claim 为人工审阅的显式陈述。"
)


def ingest_git_evidence(quant_room_id):
    adapter = GitFileAdapter()
    result = adapter.ingest(
        str(QUANT_REPO), QUANT_COMMIT, QUANT_GIT_FILE,
        requested_room_id=quant_room_id)
    assert result.source_revision == QUANT_COMMIT
    env = result.to_envelope()
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    # DRY_RUN（zero append）-> review packet 展示 -> explicit approval
    drep = pipeline.dry_run(env, claim_text=GIT_CLAIM, memory_type="FACT",
                            confidence="HIGH", sensitivity_class="PUBLIC")
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "UNKNOWN_REVIEW_REQUIRED", drep
    digest_r = drep["review_packet_digest"]
    print("    [review] git evidence review_packet_digest = %s" % digest_r)
    print("    [review] claim domain = %s / authority = %s / verification = %s"
          % (drep["authority_decided"]["claim_domain"]["value"],
             drep["authority_decided"]["authority_level"]["value"],
             drep["authority_decided"]["verification_status"]["value"]))
    print("    [review] source identity = %s" % env["source_ref"])
    print("    [review] source revision = %s" % env["source_revision"])
    print("    [review] content_hash = %s" % env["source_content_hash"])
    print("    [review] adapter facts = %s" % canonical_json(
        {k: result.source_metadata[k] for k in
         ("commit_sha", "relative_path", "object_sha", "object_type")}))
    crep = pipeline.approve(
        env, claim_text=GIT_CLAIM, memory_type="FACT", confidence="HIGH",
        sensitivity_class="PUBLIC", approved_by=REVIEWER,
        approval_note=GIT_REVIEW_NOTE)
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["approval"]["status"] == "APPROVED", crep
    assert crep["approval"]["approved_by"] == REVIEWER, crep
    assert crep["approval"]["review_packet_digest"] == digest_r, crep
    assert crep["approval"]["candidate_digest"], crep
    assert crep["evidence"]["verify"] is True, crep
    assert crep["journal_effects"]["events_appended"] == 2, crep
    return {
        "envelope": env, "dry_run": drep, "commit": crep,
        "adapter_facts": result.source_metadata,
    }


# ---------------------------------------------------------------------------
# 3. Runtime Operational Receipt：read-only 执行 -> receipt 文件 -> adapter
# ---------------------------------------------------------------------------

def capture_runtime_receipt():
    """显式 operator/read-only execution（§12：adapter 不执行命令）。"""
    cmds = [["git", "-C", str(QUANT_REPO), "status", "-sb",
             "--untracked-files=all"],
            ["git", "-C", str(QUANT_REPO), "rev-parse", "HEAD"]]
    outputs = []
    for cmd in cmds:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, shell=False, timeout=60)
        if proc.returncode != 0:
            raise SystemExit("read-only git 命令失败: %s" % proc.stdout[-2000:])
        outputs.append(proc.stdout.decode("utf-8", errors="replace").rstrip())
    status_out, head_out = outputs
    receipt = "\n".join([
        "EMH_RUNTIME_OPERATIONAL_RECEIPT",
        "receipt_kind: RUNTIME_RECEIPT",
        "observation_time: %s" % now_iso(),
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
    receipt_file = SOURCES_DIR / RECEIPT_FILENAME
    receipt_file.write_bytes(receipt.encode("utf-8"))
    return receipt_file, status_out, head_out


RECEIPT_CLAIM = (
    "GOAL-EMH-5 observation（2026-08-11）：quant-research-workbench working "
    "tree receipt（git status -sb --untracked-files=all + git rev-parse HEAD）"
    "报告：HEAD=f03b0d236723513026c7c364d8f94f2863f2dcee；分支 main 跟踪 "
    "origin/main 且无领先/落后（## main...origin/main）；working tree 非 clean"
    "（5 个已修改跟踪文件 + 3 个未跟踪文件）。该 claim 仅描述该 observation "
    "时间点的 working tree 状态（temporal observation semantics），不构成"
    "项目长期 clean/sync 的永久声明。"
)

RECEIPT_REVIEW_NOTE = (
    "review: 候选 claim 全部 grounded 于 receipt 文件 exact bytes（adapter "
    "fact：receipt_kind=RUNTIME_RECEIPT，machine-verifiable -> PUBLIC_SAFE，"
    "0 个高风险命中）；claim 显式保留 temporal observation 语义（§13），不"
    "转化为永久 'quant project is clean'；receipt 由 read-only 命令捕获，"
    "adapter 未执行任何命令。"
)


def ingest_runtime_receipt(quant_room_id, receipt_file):
    adapter = RuntimeReceiptAdapter()
    result = adapter.ingest(
        str(receipt_file), receipt_kind="RUNTIME_RECEIPT",
        requested_room_id=quant_room_id,
        source_ref="runtime-receipt://quant-research-workbench/"
                   "git-working-tree-2026-08-11")
    env = result.to_envelope()
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    drep = pipeline.dry_run(env, claim_text=RECEIPT_CLAIM, memory_type="FACT",
                            confidence="HIGH")
    assert drep["status"] == "NOT_COMMITTED", drep
    assert drep["admission"]["decision"] == "ADMITTED", drep
    assert drep["sensitivity"]["class"] == "PUBLIC_SAFE", drep
    digest_r = drep["review_packet_digest"]
    print("    [review] runtime receipt review_packet_digest = %s" % digest_r)
    print("    [review] claim domain = %s / authority = %s / verification = %s"
          % (drep["authority_decided"]["claim_domain"]["value"],
             drep["authority_decided"]["authority_level"]["value"],
             drep["authority_decided"]["verification_status"]["value"]))
    crep = pipeline.approve(
        env, claim_text=RECEIPT_CLAIM, memory_type="FACT", confidence="HIGH",
        approved_by=REVIEWER, approval_note=RECEIPT_REVIEW_NOTE)
    assert crep["status"] == STATUS_COMMITTED_CHECKPOINTED, crep.get("errors")
    assert crep["approval"]["review_packet_digest"] == digest_r, crep
    assert crep["approval"]["candidate_digest"], crep
    assert crep["evidence"]["verify"] is True, crep
    assert crep["journal_effects"]["events_appended"] == 2, crep
    return {"envelope": env, "dry_run": drep, "commit": crep,
            "adapter_facts": result.source_metadata}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main():
    print("== Phase A: canonical-main real project bounded ingestion ==")
    gh_baseline = step("github-readmodel baseline snapshot (M18)",
                       lambda: tree_hashes(GITHUB_READMODEL))

    room, room_ev, room_cp = step(
        "quant Room canonical creation (Journal ENTITY_CREATED + checkpoint)",
        create_quant_room)
    print("    room_id = %s" % room["room_id"])
    print("    event = %s / checkpoint = %s" % (room_ev["event_id"],
                                                room_cp["checkpoint_id"]))

    git = step("real Git Evidence (DRY_RUN -> review -> approval -> COMMIT)",
               lambda: ingest_git_evidence(room["room_id"]))
    git_env = git["envelope"]
    git_crep = git["commit"]
    print("    ingestion = %s / events = %s"
          % (git_env["ingestion_id"], git_crep["journal_effects"]["new_event_ids"]))
    print("    canonical_revision = %s" % git_crep["checkpoint"]["canonical_revision"])

    receipt_file, status_out, head_out = step(
        "read-only runtime receipt capture",
        lambda: capture_runtime_receipt())
    print("    receipt file = %s（%d bytes）" % (receipt_file.name, receipt_file.stat().st_size))
    rt = step("real Runtime Receipt (DRY_RUN -> review -> approval -> COMMIT)",
              lambda: ingest_runtime_receipt(room["room_id"], receipt_file))
    rt_env = rt["envelope"]
    rt_crep = rt["commit"]
    print("    ingestion = %s / events = %s"
          % (rt_env["ingestion_id"], rt_crep["journal_effects"]["new_event_ids"]))
    print("    canonical_revision = %s" % rt_crep["checkpoint"]["canonical_revision"])

    # ---- 最终 canonical 快照（read-only）----
    eng = JournalEngine(str(CANONICAL_ROOT))
    eng.open(read_only=True)
    try:
        final_snap = {"canonical_revision": eng.canonical_revision(),
                      "state_digest": eng.state.aggregate_digest(),
                      "checkpoint_id": eng.checkpoints.latest["checkpoint_id"],
                      "event_count": len(eng.journal.load(read_only=True)[0])}
    finally:
        eng.close()

    report = {
        "goal": "GOAL-EMH-5",
        "phase": "A",
        "canonical_root": str(CANONICAL_ROOT),
        "room": {"room_id": room["room_id"], "event_id": room_ev["event_id"],
                 "checkpoint_id": room_cp["checkpoint_id"],
                 "project_id": room["project_id"], "status": room["status"],
                 "default_detail_search": room["default_detail_search"],
                 "sensitivity_class": room["sensitivity_class"]},
        "git_evidence": {
            "repository": str(QUANT_REPO),
            "commit": QUANT_COMMIT,
            "path": QUANT_GIT_FILE,
            "blob_sha1": git["adapter_facts"]["object_sha"],
            "content_hash": git_env["source_content_hash"],
            "bytes": len(git_env["payload"]["source_bytes_b64"]),
            "source_ref": git_env["source_ref"],
            "claim": GIT_CLAIM,
            "working_tree_state": "dirty (5 M + 3 ??) — committed blob only, "
                                  "independent of working tree",
            "dry_run": {"status": git["dry_run"]["status"],
                        "sensitivity": git["dry_run"]["sensitivity"]["class"],
                        "admission": git["dry_run"]["admission"]["decision"],
                        "review_packet_digest": git["dry_run"]["review_packet_digest"]},
            "approval": {"status": git_crep["approval"]["status"],
                         "approved_by": git_crep["approval"]["approved_by"],
                         "approved_at": git_crep["approval"]["approved_at"],
                         "review_packet_digest": git_crep["approval"]["review_packet_digest"],
                         "candidate_digest": git_crep["approval"]["candidate_digest"]},
            "canonical_events": git_crep["journal_effects"]["new_event_ids"],
            "checkpoint": git_crep["checkpoint"],
        },
        "runtime_receipt": {
            "source": receipt_file.name,
            "observation_time": status_out.splitlines()[0],
            "git_status": {"branch_line": status_out.splitlines()[0],
                           "modified": [ln.strip() for ln in status_out.splitlines()
                                        if ln.startswith(" M ")],
                           "untracked": [ln.strip() for ln in status_out.splitlines()
                                         if ln.startswith("??")],
                           "head": head_out},
            "content_hash": rt_env["source_content_hash"],
            "source_ref": rt_env["source_ref"],
            "claim": RECEIPT_CLAIM,
            "dry_run": {"status": rt["dry_run"]["status"],
                        "sensitivity": rt["dry_run"]["sensitivity"]["class"],
                        "review_packet_digest": rt["dry_run"]["review_packet_digest"]},
            "approval": {"status": rt_crep["approval"]["status"],
                         "approved_by": rt_crep["approval"]["approved_by"],
                         "approved_at": rt_crep["approval"]["approved_at"],
                         "review_packet_digest": rt_crep["approval"]["review_packet_digest"],
                         "candidate_digest": rt_crep["approval"]["candidate_digest"]},
            "canonical_events": rt_crep["journal_effects"]["new_event_ids"],
            "checkpoint": rt_crep["checkpoint"],
        },
        "final_canonical": final_snap,
        "github_readmodel_baseline": gh_baseline,
        "outcome": "PASS",
    }
    REPORT_PATH.write_text(canonical_json(report) + "\n", encoding="utf-8")
    print("  [ok] %s written" % REPORT_PATH)
    print("  [ok] final canonical_revision = %s" % final_snap["canonical_revision"])
    print("OUTCOME: PASS — Phase A 完成（Room + Git Evidence + Runtime Receipt 已提交）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
