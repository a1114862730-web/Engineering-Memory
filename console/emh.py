"""EMH CLI（GOAL-EMH-9 §24）：emh status/projects/rooms/search/context/candidate。

- 薄 CLI：直接调用 console_runtime（与 API 同层，同一数据事实源）；
- candidate approve 必须显式确认 candidate_digest + review_packet_digest
  （交互式；禁止 auto-approve）；
- 读命令（status/projects/rooms/search/context/candidate show）零副作用。
"""
import argparse
import json
import sys
from pathlib import Path

# 引导：工作区根（D:\Engineering-Memory）加入 sys.path（runtime/ingestion 包所在）
_WORKSPACE = str(Path(__file__).resolve().parents[1])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from console_runtime.candidate_store import CandidateStore
from console_runtime.canonical import CanonicalSession
from console_runtime.contracts import DEFAULT_RECALL_BUDGET
from console_runtime.health import build_health
from console_runtime.paths import canonical_root, run_dir
from console_runtime.projects import known_projects, resolve_project
from console_runtime.recall import RecallEngine
from console_runtime.write_loop import WriteLoop


def _loop():
    return WriteLoop()


def _store():
    return CandidateStore(run_dir() / "candidates.jsonl")


# ---------------------------------------------------------------------------
# 读命令
# ---------------------------------------------------------------------------
def cmd_status(_args):
    health = build_health()
    print("EMH Console V1 — System Health")
    print("  canonical_root : %s" % health["canonical_root"])
    print("  revision       : %s" % health["canonical"]["revision"])
    print("  sequence       : %d" % health["canonical"]["sequence"])
    print("  state_digest   : %s" % health["canonical"]["state_digest"])
    print("  sqlite         : %s" % health["sqlite"].get("health")
          if isinstance(health["sqlite"], dict) else health["sqlite"])
    print("  fts            : %s" % health["fts"].get("health")
          if isinstance(health["fts"], dict) else health["fts"])
    print("  read_model     : %s" % health["read_model"].get("status"))
    print("  candidates     : total=%d needs_review=%d pending=%d"
          % (health["candidates"]["total"], health["candidates"]["needs_review"],
             health["candidates"]["pending"]))
    print("  rejected_attempts: %s" % (health["rejected_attempts"] or "{}"))
    if health.get("latest_failure"):
        lf = health["latest_failure"]
        print("  latest_failure : %s [%s] %s" % (lf["ingestion_id"], lf["status"],
                                                 lf.get("error") or ""))
    return 0


def cmd_projects(_args):
    with CanonicalSession(canonical_root()) as canon:
        for p in known_projects(canonical=canon):
            print("%-40s %s" % (p["project_id"], p.get("title", "")))
            for d in p.get("directories", []):
                print("    dir: %s" % d)
    return 0


def cmd_rooms(_args):
    with CanonicalSession(canonical_root()) as canon:
        for room in canon.rooms():
            print("%-40s %-8s %-8s %s" % (room["room_id"], room["room_type"],
                                          room.get("status"),
                                          room.get("title", "")))
    return 0


def cmd_search(args):
    with CanonicalSession(canonical_root()) as canon:
        result = canon.fts.search(args.query, limit=args.limit)
        for c in result.get("candidates", []):
            print("%s %s  %s" % (c["entity_type"], c["entity_id"],
                                 c.get("excerpt", "").replace("\n", " ")[:100]))
        print("-- %d candidates (scope=%s)" % (
            len(result.get("candidates", [])), result.get("scope_applied")))
    return 0


def cmd_context(args):
    req = {"query": args.query, "intent": args.intent, "budget": args.budget,
           "include_history": args.history, "include_provenance": args.provenance}
    if args.project:
        req["project_id"] = args.project
    pack = RecallEngine(canonical_root()).recall(req)
    print("EMH_CONTEXT_PACK_V1")
    print("  project      : %s (%s)" % (pack["project"]["project_id"],
                                        pack["project"]["method"]))
    print("  intent       : %s" % pack["intent"])
    print("  revision     : %s" % pack["canonical_revision"])
    print("  context_chars: %d" % pack["context_chars"])
    print("  scope rooms  : %s" % ", ".join(
        r["room_id"] for r in pack["scope"]["rooms"]))
    for bucket in ("memories", "decisions", "incidents", "constraints"):
        items = pack["included"][bucket]
        print("  included.%s : %d" % (bucket, len(items)))
        for item in items[:args.detail]:
            claim = item.get("claim") or item.get("title") or item.get("decision")
            print("      %s  %s" % (item["entity_id"], (claim or "")[:110]))
    for bucket in ("stale", "superseded", "closed_room", "wrong_project", "budget"):
        items = pack["excluded"][bucket]
        if items:
            print("  excluded.%s: %d" % (bucket, len(items)))
    return 0


# ---------------------------------------------------------------------------
# candidate 子命令
# ---------------------------------------------------------------------------
def cmd_candidate(args):
    return CANDIDATE_SUBCOMMANDS[args.candidate_action](args)


def _candidate_list(args):
    store = _store()
    candidates = store.all(status=args.status, candidate_type=args.candidate_type)
    if not candidates:
        print("（无 candidate%s）" % (" status=" + args.status if args.status else ""))
        return 0
    for c in candidates:
        print("%-26s %-20s %-17s %-16s %s" % (
            c["candidate_id"], c["candidate_type"], c["status"],
            c["project_id"], c["claim"][:60]))
    return 0


def _candidate_show(args):
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    print(json.dumps(c, ensure_ascii=False, indent=2))
    return 0


def _candidate_prepare(args):
    result = _loop().prepare(args.candidate_id)
    print("status=%s" % result["status"])
    if result.get("prepare_report"):
        report = result["prepare_report"]
        print("  sensitivity : %s" % report.get("sensitivity", {}).get("class"))
        print("  admission   : %s" % report.get("admission", {}).get("decision"))
        print("  review_packet_digest: %s" % report.get("review_packet_digest"))
        for cand in report.get("candidates", []):
            print("  candidate   : %s %s" % (cand["entity_type"], cand["entity_id"]))
    for err in result.get("errors", []):
        print("  error: %s" % err, file=sys.stderr)
    return 0


def _candidate_approve(args):
    """显式确认 digest 后才批准（禁止 auto-approve）。"""
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    if c["status"] != "READY_FOR_REVIEW":
        print("candidate 状态 %s，必须先 prepare（READY_FOR_REVIEW 才可批准）"
              % c["status"], file=sys.stderr)
        return 1
    print("候选内容: %s" % c["claim"])
    print("candidate_digest      : %s" % c["candidate_digest"])
    print("review_packet_digest  : %s" % c["review_packet_digest"])
    print("批准将触发 canonical commit（journal + checkpoint + SQLite + FTS + "
          "Read Model）")
    print("输入两个 digest 确认（每行一个；Ctrl-C 取消）：")
    try:
        d1 = input("candidate_digest> ").strip()
        d2 = input("review_packet_digest> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if not d1 or not d2:
        print("digest 不得为空；已取消", file=sys.stderr)
        return 1
    result = _loop().approve(
        args.candidate_id, candidate_digest_confirm=d1,
        review_packet_digest_confirm=d2, approved_by=args.approved_by)
    print("status=%s" % result["status"])
    if result.get("canonical_refs"):
        refs = result["canonical_refs"]
        print("  canonical_revision: %s" % refs.get("canonical_revision"))
        print("  checkpoint_id     : %s" % refs.get("checkpoint_id"))
        print("  memory_id         : %s" % refs.get("memory_id"))
        print("  provenance_id     : %s" % refs.get("provenance_id"))
    return 0


def _candidate_reject(args):
    store = _store()
    c = store.get(args.candidate_id)
    if c is None:
        print("candidate 不存在: %s" % args.candidate_id, file=sys.stderr)
        return 1
    print("拒绝: %s" % c["claim"][:120])
    print("输入原因（Enter 直接取消）：")
    try:
        reason = input("reason> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if not reason:
        print("原因为空；已取消", file=sys.stderr)
        return 1
    updated = _loop().reject(args.candidate_id, reason)
    print("status=%s" % updated["status"])
    return 0


def cmd_remember(args):
    """explicit remember：`emh remember <claim> --source <path> --project <pid>`。"""
    if not args.source:
        print("必须提供 --source <file>（证据文件；只投递 Candidate，不直接写 "
              "Journal）", file=sys.stderr)
        return 1
    loop = _loop()
    candidate = loop.intake_file(
        args.source, source_type=args.source_type,
        candidate_type="EXPLICIT_REMEMBER", claim=args.claim,
        claim_domain=args.claim_domain, project_id=args.project,
        working_dir=args.working_dir, sensitivity_hint=args.sensitivity_hint,
        note="emh remember")
    print("candidate=%s status=%s room=%s" % (
        candidate["candidate_id"], candidate["status"], candidate["room_id"]))
    print("claim=%s" % candidate["claim"])
    print("（被动投递完成；journal 零写入。接下来: emh candidate prepare %s）"
          % candidate["candidate_id"])
    return 0


CANDIDATE_SUBCOMMANDS = {
    "list": _candidate_list,
    "show": _candidate_show,
    "prepare": _candidate_prepare,
    "approve": _candidate_approve,
    "reject": _candidate_reject,
}


# ---------------------------------------------------------------------------
# Runtime Capture Bridge（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §21/§22）
# 统一机器入口：capture / capture-agent-receipt / capture-flush / capture-status
# 输出结构化 JSON（stdout，机器可解析）；默认 dry-run，--commit 才真写。
# ---------------------------------------------------------------------------
def _capture_bridge():
    from console_runtime.runtime_capture.bridge import RuntimeCaptureBridge
    return RuntimeCaptureBridge()


def _emit_json(result):
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("accepted") else 1


def cmd_capture(args):
    """capture 一条 Runtime Event（Pre-B：默认 dry-run；--commit 显式真写）。"""
    from console_runtime.runtime_events.emitter import now_iso
    event = {
        "runtime_event_version": "0.1",
        "event_type": args.event_type,
        "source_type": args.source_type,
        "summary": args.summary,
        # dry-run 观察模式缺省取当前 UTC（与 emitter CLI 一致）；真实写
        # （--commit）必须显式 occurred_at（Pre-B §17，bridge 层强制）
        "occurred_at": args.occurred_at or (now_iso() if not args.commit
                                            else None),
    }
    for key in ("occurred_at", "project_id", "room_id", "goal_id",
                "task_id", "actor", "source_ref"):
        value = getattr(args, key.replace("-", "_"), None)
        if value:
            event[key] = value
    if args.metadata_json:
        try:
            metadata = json.loads(args.metadata_json)
        except json.JSONDecodeError as exc:
            print("metadata-json 不是合法 JSON: %s" % exc, file=sys.stderr)
            return 2
        if not isinstance(metadata, dict):
            print("metadata-json 必须为 JSON 对象", file=sys.stderr)
            return 2
        event["metadata"] = metadata
    result = _capture_bridge().capture(
        event, commit=args.commit, submit=not args.no_submit)
    return _emit_json(result)


def cmd_capture_agent_receipt(args):
    """Agent Receipt（stdin / JSON 文件 / --receipt-json）-> Runtime Event。

    统一接口（§37）；authority 固定 AGENT_REPORTED / AGENT_INTERPRETATION，
    绝不自动提升（§36）。
    """
    from console_runtime.runtime_capture.sensor_contract import (
        AgentReceiptError, build_agent_receipt_event)
    if args.receipt_json == "-":
        raw = sys.stdin.read()
    else:
        path = Path(args.receipt_json)
        if not path.is_file():
            print("receipt 文件不存在: %s" % path, file=sys.stderr)
            return 2
        try:
            # utf-8-sig：容错 Windows PowerShell 写文件时的 UTF-8 BOM
            # （complete_task.ps1 / emit_agent_receipt.ps1 落盘 receipt）
            raw = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print("receipt 读取失败: %s" % exc, file=sys.stderr)
            return 2
    try:
        receipt = json.loads(raw)
    except json.JSONDecodeError as exc:
        print("receipt 不是合法 JSON: %s" % exc, file=sys.stderr)
        return 2
    try:
        event = build_agent_receipt_event(receipt)
    except AgentReceiptError as exc:
        result = {"accepted": False, "outbox_status": "REJECT",
                  "reason": "AGENT_RECEIPT_INVALID",
                  "dry_run": not args.commit}
        return _emit_json(result)
    result = _capture_bridge().capture(
        event, commit=args.commit, submit=not args.no_submit)
    return _emit_json(result)


def cmd_capture_flush(args):
    """flush pending（§19/§49）：遍历 pending -> submit -> receipt -> cleanup。

    退出码（红队 §12 整改）：全部成功（ACKNOWLEDGED / ACKNOWLEDGED_DUPLICATE /
    FILTERED）或空队列 -> 0；存在 PENDING（可重试）或 QUARANTINED（永久失败）
    -> 2（显式 partial / permanent failure 状态）。机器调用不得误判成功。
    """
    from console_runtime.runtime_capture.outbox import (
        STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE, STATUS_FILTERED)
    result = _capture_bridge().flush()
    ok = all(r["outbox_status"] in (STATUS_ACKNOWLEDGED,
                                     STATUS_ACKNOWLEDGED_DUPLICATE,
                                     STATUS_FILTERED)
             for r in result["results"]) if result["results"] else True
    result["flush_ok"] = ok
    print(json.dumps(result, ensure_ascii=False))
    return 0 if ok else 2


def cmd_capture_git_closeout(args):
    """Git closeout 机器事实 capture（§15/§16：generic EMH Git Fact Sensor）。

    只读探测 closeout 前置判定（post_head 存在 / worktree clean / staged
    empty / untracked empty / index.lock absent），全部满足才形成
    GIT_CLOSEOUT；任一不满足 -> 结构化 BLOCKED 输出（exit 3），不产生事件。
    与 emh.py capture 同层（同一 RuntimeCaptureBridge 数据事实源）。
    """
    from console_runtime.runtime_capture.sensor_contract import (
        GitCloseoutBlocked, GitFactError, build_git_closeout_event,
        probe_git_facts)
    try:
        facts = probe_git_facts(args.repo_root)
        event = build_git_closeout_event(
            facts, project_id=args.project_id, goal_id=args.goal_id,
            task_id=args.task_id)
    except GitCloseoutBlocked as exc:
        print(json.dumps({
            "accepted": False,
            "outbox_status": "BLOCKED",
            "event_type": "GIT_CLOSEOUT",
            "reason": "GIT_CLOSEOUT_BLOCKED",
            "reasons": exc.reasons,
            "facts": {"head": exc.facts.get("head"),
                      "branch": exc.facts.get("branch"),
                      "clean": exc.facts.get("clean")},
        }, ensure_ascii=False))
        return 3
    except GitFactError as exc:
        print("git closeout 探测失败: %s" % exc, file=sys.stderr)
        return 2
    result = _capture_bridge().capture(
        event, commit=args.commit, submit=not args.no_submit)
    return _emit_json(result)


def cmd_capture_status(args):
    """通用只读 status（§48）：计数 + 最近 submit / error，不读全部 payload。"""
    print(json.dumps(_capture_bridge().status(), ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(prog="emh", description="EMH CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="系统健康").set_defaults(fn=cmd_status)
    sub.add_parser("projects", help="已知项目").set_defaults(fn=cmd_projects)
    sub.add_parser("rooms", help="Room 列表").set_defaults(fn=cmd_rooms)

    p = sub.add_parser("search", help="FTS 搜索")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("context", help="Recall Context Pack")
    p.add_argument("query")
    p.add_argument("--project", default=None)
    p.add_argument("--intent", default="CURRENT_CONTEXT",
                   choices=["CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION",
                            "INCIDENT", "EVIDENCE"])
    p.add_argument("--budget", type=int, default=DEFAULT_RECALL_BUDGET)
    p.add_argument("--history", action="store_true")
    p.add_argument("--provenance", action="store_true")
    p.add_argument("--detail", type=int, default=10)
    p.set_defaults(fn=cmd_context)

    p = sub.add_parser("remember", help="Explicit Remember（投递 Candidate）")
    p.add_argument("claim")
    p.add_argument("--source", default=None, help="证据文件路径")
    p.add_argument("--source-type", default="DOCUMENT")
    p.add_argument("--project", default=None)
    p.add_argument("--working-dir", default=None)
    p.add_argument("--claim-domain", default="INTERPRETATION")
    p.add_argument("--sensitivity-hint", default=None)
    p.set_defaults(fn=cmd_remember)

    p = sub.add_parser("candidate", help="Candidate 队列操作")
    csub = p.add_subparsers(dest="candidate_action", required=True)
    cl = csub.add_parser("list", help="列出 candidates")
    cl.add_argument("--status", default=None)
    cl.add_argument("--candidate-type", default=None)
    cl.set_defaults(fn=cmd_candidate)
    cs = csub.add_parser("show", help="显示 candidate 详情")
    cs.add_argument("candidate_id")
    cs.set_defaults(fn=cmd_candidate)
    cp = csub.add_parser("prepare", help="全链校验生成 Review Packet")
    cp.add_argument("candidate_id")
    cp.set_defaults(fn=cmd_candidate)
    ca = csub.add_parser("approve", help="显式确认 digest 后批准（禁 auto-approve）")
    ca.add_argument("candidate_id")
    ca.add_argument("--approved-by", default="cli-user")
    ca.set_defaults(fn=cmd_candidate)
    cr = csub.add_parser("reject", help="拒绝 candidate")
    cr.add_argument("candidate_id")
    cr.set_defaults(fn=cmd_candidate)

    # Runtime Capture Bridge（§21：capture / flush / status）
    p = sub.add_parser("capture", help="Capture 一条 Runtime Event（默认 dry-run）")
    p.add_argument("--event-type", required=True,
                   choices=["TASK_STARTED", "TASK_BLOCKED", "TASK_RESUMED",
                            "SCOPE_CHANGE_REQUESTED", "SCOPE_CHANGED",
                            "TASK_COMPLETED", "READONLY_VERDICT",
                            "REDTEAM_VERDICT", "DECISION", "BASELINE_VERIFIED",
                            "WORKTREE_VERIFIED", "GIT_CLOSEOUT", "GOAL_CLOSED",
                            "GOAL_REOPENED"])
    p.add_argument("--source-type", required=True,
                   choices=["MACHINE_GENERATED", "AGENT_REPORTED",
                            "HUMAN_RULING", "DERIVED"])
    p.add_argument("--summary", required=True)
    p.add_argument("--occurred-at", default=None,
                   help="ISO-8601（真实 capture 必须显式提供）")
    p.add_argument("--project-id", default=None)
    p.add_argument("--room-id", default=None)
    p.add_argument("--goal-id", default=None)
    p.add_argument("--task-id", default=None)
    p.add_argument("--actor", default=None)
    p.add_argument("--source-ref", default=None)
    p.add_argument("--metadata-json", default=None)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="只校验/预测，零写入（默认）")
    mode.add_argument("--commit", action="store_true",
                      help="显式真实 capture（persist outbox + best-effort submit）")
    p.add_argument("--no-submit", action="store_true",
                   help="outbox-only（capture 后不投递；受控探针用）")
    p.set_defaults(fn=cmd_capture)

    p = sub.add_parser("capture-agent-receipt",
                       help="Agent Receipt -> Runtime Event（stdin/文件）")
    p.add_argument("--receipt-json", default="-",
                   help="receipt JSON 文件路径或 -（stdin，默认）")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="只校验/预测，零写入（默认）")
    mode.add_argument("--commit", action="store_true",
                      help="显式真实 capture")
    p.add_argument("--no-submit", action="store_true")
    p.set_defaults(fn=cmd_capture_agent_receipt)

    sub.add_parser("capture-flush", help="flush pending -> submit -> receipt") \
        .set_defaults(fn=cmd_capture_flush)
    sub.add_parser("capture-status", help="Outbox 只读状态") \
        .set_defaults(fn=cmd_capture_status)

    p = sub.add_parser("capture-git-closeout",
                       help="Git closeout 机器事实（generic；前置判定）")
    p.add_argument("--repo-root", required=True,
                   help="Git 仓库根（只读探测，不修改任何状态）")
    p.add_argument("--project-id", default=None)
    p.add_argument("--goal-id", default=None)
    p.add_argument("--task-id", default=None)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="只校验/预测，零写入（默认）")
    mode.add_argument("--commit", action="store_true",
                      help="显式真实 capture（persist outbox + best-effort submit）")
    p.add_argument("--no-submit", action="store_true",
                   help="outbox-only（capture 后不投递；受控探针用）")
    p.set_defaults(fn=cmd_capture_git_closeout)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
