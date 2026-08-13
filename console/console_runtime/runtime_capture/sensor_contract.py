"""Sensor Contract（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §23-§45）。

所有 Sensor 最终只生成 EMH_RUNTIME_EVENT_V0_1（禁止每个 Sensor 建自己的
Event Schema）。本模块是薄构造层：只负责把机器事实 / Agent receipt 组装
成标准 Runtime Event dict，并做最小字段白名单（§45），不执行任何业务。

第一类：Execution Guard（§24-§30）
  prepare 成功建 session -> TASK_STARTED（machine fact）
  complete PASS          -> TASK_COMPLETED（machine fact）
  complete FAIL_*        -> TASK_BLOCKED（machine fact）
  scope refresh 变化     -> SCOPE_CHANGED（当前 Guard 无统一 choke point，
                             不在代码中伪装接线）
第二类：Git / PowerShell（§31-§34）
  GIT_CLOSEOUT 必须是机器事实：post_head 存在且 worktree/staged/untracked
  全 clean、index.lock 缺席；任一不满足 -> BLOCK（不产生事件）
第三类：Agent Receipt（§35-§40）
  统一接口（stdin / JSON 文件 / 参数），actor 任意（未知 actor 不要求改
  核心代码）；authority 固定 AGENT_REPORTED / AGENT_INTERPRETATION，
  绝不自动提升为 HUMAN_RULING / CURRENT FACT / GOAL_CLOSED。
"""
import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from console_runtime.runtime_events.contract import RUNTIME_EVENT_VERSION


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_metadata(metadata, allowed_keys):
    """Sensor 侧最小字段白名单（§45）：只保留允许键；空 -> None。

    禁止把环境变量 dump / session raw JSON / full terminal / credentials /
    token 塞进 metadata——Sensor 只放必要机器事实。
    """
    if not isinstance(metadata, dict):
        return None
    allowed = [key for key in allowed_keys if key in metadata]
    return {key: metadata[key] for key in allowed} if allowed else None


# ---------------------------------------------------------------------------
# 第一类 Sensor：Execution Guard（§24-§30）
# ---------------------------------------------------------------------------
def build_guard_started_event(*, task_id, goal_id, project_id, baseline_head,
                              approved_write_count, guard_session_ref,
                              research_only, occurred_at=None,
                              session_digest=None, source_ref=None):
    """Guard prepare 成功建立 session 后 -> TASK_STARTED（§25）。

    稳定身份：guard:<task_id>:prepare:<session_digest>（§25 约定；
    调用方可显式覆盖 source_ref）。
    metadata 只允许必要机器事实，禁止塞整份 session.json 原文。
    """
    digest = session_digest or "unknown"
    return {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": occurred_at or now_iso(),
        "summary": "execution guard session established: %s" % task_id,
        "project_id": project_id,
        "goal_id": goal_id,
        "task_id": task_id,
        "source_ref": source_ref or "guard:%s:prepare:%s" % (task_id, digest),
        "metadata": sanitize_metadata({
            "baseline_head": baseline_head,
            "approved_write_count": approved_write_count,
            "guard_session_ref": guard_session_ref,
            "research_only": bool(research_only),
        }, ("baseline_head", "approved_write_count", "guard_session_ref",
            "research_only")),
    }


def build_guard_completed_event(*, task_id, goal_id, project_id, baseline_head,
                                changed_file_count, targeted_test_result,
                                guard_result, fingerprint=None,
                                guard_session_ref=None, occurred_at=None,
                                completion_digest=None, source_ref=None):
    """Guard complete 正式 PASS 后 -> TASK_COMPLETED（§30）。

    只记录 Guard 真正掌握的机器数据；Agent 自报 full tests 不得伪装成
    machine fact（本函数只接受 Guard 实测值）。
    """
    digest = completion_digest or "unknown"
    metadata = sanitize_metadata({
        "baseline_head": baseline_head,
        "changed_file_count": changed_file_count,
        "targeted_test_result": targeted_test_result,
        "guard_result": guard_result,
        "fingerprint": fingerprint,
        "guard_session_ref": guard_session_ref,
    }, ("baseline_head", "changed_file_count", "targeted_test_result",
        "guard_result", "fingerprint", "guard_session_ref"))
    return {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": "TASK_COMPLETED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": occurred_at or now_iso(),
        "summary": "execution guard completed: %s (result=%s)"
                   % (task_id, guard_result),
        "project_id": project_id,
        "goal_id": goal_id,
        "task_id": task_id,
        "source_ref": source_ref or "guard:%s:complete:%s" % (task_id, digest),
        "metadata": metadata,
    }


def build_guard_blocked_event(*, task_id, goal_id, project_id, stop_code,
                              machine_reason, guard_session_ref=None,
                              occurred_at=None, source_ref=None):
    """Guard 正式 hard-stop / FAIL 出口 -> TASK_BLOCKED（§29）。

    仅记录 stop_code / machine_reason / guard_session_ref；禁止大段终端输出。
    """
    digest = guard_session_ref or "unknown"
    return {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": "TASK_BLOCKED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": occurred_at or now_iso(),
        "summary": "execution guard blocked: %s (stop_code=%s)"
                   % (task_id, stop_code),
        "project_id": project_id,
        "goal_id": goal_id,
        "task_id": task_id,
        "source_ref": source_ref or "guard:%s:block:%s" % (task_id, digest),
        "metadata": sanitize_metadata({
            "stop_code": stop_code,
            "machine_reason": machine_reason,
            "guard_session_ref": guard_session_ref,
        }, ("stop_code", "machine_reason", "guard_session_ref")),
    }


# ---------------------------------------------------------------------------
# 第二类 Sensor：Git / PowerShell（§31-§34）
# ---------------------------------------------------------------------------
class GitFactError(ValueError):
    """Git 机器事实探测失败。"""


class GitCloseoutBlocked(GitFactError):
    """closeout 前提不满足（不产生事件；携带机器原因）。"""

    def __init__(self, facts, reasons):
        super().__init__("GIT_CLOSEOUT_BLOCKED: %s" % "; ".join(reasons))
        self.facts = facts
        self.reasons = reasons


def _git(repo, *arguments):
    """只读 git 探测（机器事实；不修改任何状态）。"""
    result = subprocess.run(
        ["git", "-C", str(repo)] + list(arguments),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30)
    return result.returncode, result.stdout.splitlines()


def git_repo_identity(repo_path):
    """稳定 repo 身份：git toplevel 规范化（Windows 大小写不敏感 -> lower）。"""
    rc, lines = _git(repo_path, "rev-parse", "--show-toplevel")
    if rc != 0 or not lines:
        raise GitFactError("不是 Git 仓库: %s" % repo_path)
    toplevel = Path(lines[-1].strip()).resolve()
    return str(toplevel).replace("\\", "/").lower()


def probe_git_facts(repo_path):
    """读取 Git 机器事实（只读；closeout 前置判定输入）。"""
    rc, head_lines = _git(repo_path, "rev-parse", "HEAD")
    head = head_lines[-1].strip() if rc == 0 and head_lines else None
    rc_b, branch_lines = _git(repo_path, "branch", "--show-current")
    branch = branch_lines[-1].strip() if rc_b == 0 and branch_lines else None
    _rc, porcelain = _git(repo_path, "status", "--porcelain=v1",
                          "--untracked-files=all")
    _rc_s, staged = _git(repo_path, "diff", "--cached", "--name-only")
    _rc_u, untracked = _git(repo_path, "ls-files", "--others",
                            "--exclude-standard")
    index_lock = (Path(repo_path) / ".git" / "index.lock").exists()
    dirty_paths = [line.strip() for line in porcelain if line.strip()]
    return {
        "repo_path": str(Path(repo_path).resolve()),
        "repo_identity": git_repo_identity(repo_path),
        "head": head,
        "branch": branch,
        "dirty_paths": dirty_paths,
        "staged": [line for line in staged if line.strip()],
        "untracked": [line for line in untracked if line.strip()],
        "index_lock": index_lock,
        "clean": (head is not None and not dirty_paths and not staged
                  and not untracked and not index_lock),
        "probed_at": now_iso(),
    }


def build_git_closeout_event(facts, *, project_id=None, goal_id=None,
                             task_id=None, occurred_at=None):
    """closeout 前置全满足才形成 GIT_CLOSEOUT（§32）；否则 GitCloseoutBlocked。

    前置：post_head 存在；worktree clean；staged empty；untracked empty；
    index.lock absent。稳定 source：git:<repo_identity>:<post_head>。
    """
    reasons = []
    if not facts.get("head"):
        reasons.append("post_head 不存在（HEAD 不可解析）")
    if facts.get("dirty_paths"):
        reasons.append("working tree 不 clean: %s"
                       % ", ".join(facts["dirty_paths"][:5]))
    if facts.get("staged"):
        reasons.append("staged 非空: %s" % ", ".join(facts["staged"][:5]))
    if facts.get("untracked"):
        reasons.append("untracked 非空: %s"
                       % ", ".join(facts["untracked"][:5]))
    if facts.get("index_lock"):
        reasons.append("index.lock 存在")
    if reasons:
        raise GitCloseoutBlocked(facts, reasons)
    identity = facts["repo_identity"]
    post_head = facts["head"]
    return {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": "GIT_CLOSEOUT",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": occurred_at or facts["probed_at"],
        "summary": "git closeout verified: %s @ %s"
                   % (identity, post_head[:12]),
        "project_id": project_id,
        "goal_id": goal_id,
        "task_id": task_id,
        "source_ref": "git:%s:%s" % (identity, post_head),
        "metadata": sanitize_metadata({
            "repo_identity": identity,
            "post_head": post_head,
            "branch": facts.get("branch"),
            "clean": True,
        }, ("repo_identity", "post_head", "branch", "clean")),
    }


# ---------------------------------------------------------------------------
# 第三类 Sensor：Agent Receipt（§35-§40）
# ---------------------------------------------------------------------------
class AgentReceiptError(ValueError):
    """Agent receipt 无法机械映射（fail closed，不猜测）。"""


# receipt_type -> event_type 机械映射（§39；未知 -> 显式错误）
RECEIPT_TYPE_TO_EVENT_TYPE = {
    "REDTEAM_VERDICT": "REDTEAM_VERDICT",
    "REDTEAM_REVIEW": "REDTEAM_VERDICT",
    "READONLY_VERDICT": "READONLY_VERDICT",
    "READONLY_REVIEW": "READONLY_VERDICT",
    "TASK_COMPLETED": "TASK_COMPLETED",
    "TASK_REPORT": "TASK_COMPLETED",
}

# §38 最小字段（全部必填）
AGENT_RECEIPT_REQUIRED_FIELDS = (
    "actor", "project", "goal", "task", "receipt_type", "summary",
    "source_ref", "occurred_at",
)


def build_agent_receipt_event(receipt):
    """Agent receipt（dict）-> Runtime Event（AGENT_REPORTED，权威不提升）。

    receipt 至少包含 §38 最小字段；允许 result / evidence_refs / metadata。
    未知 actor（future agent）无需改核心代码即可接入（§62）。
    """
    if not isinstance(receipt, dict):
        raise AgentReceiptError("agent receipt 必须为对象")
    for field in AGENT_RECEIPT_REQUIRED_FIELDS:
        value = receipt.get(field)
        if not (isinstance(value, str) and value.strip()):
            raise AgentReceiptError("agent receipt 缺 required 字段: %s" % field)
    receipt_type = receipt["receipt_type"].strip().upper()
    event_type = RECEIPT_TYPE_TO_EVENT_TYPE.get(receipt_type)
    if event_type is None:
        raise AgentReceiptError(
            "未知 receipt_type: %r（允许: %s；不猜测映射）"
            % (receipt["receipt_type"],
               ", ".join(sorted(RECEIPT_TYPE_TO_EVENT_TYPE))))
    metadata = {"authority_hint": "AGENT_INTERPRETATION"}
    extra_metadata = receipt.get("metadata")
    if isinstance(extra_metadata, dict):
        # 先合并额外字段；authority_hint 是固定事实（§40），receipt 输入
        # 不得覆盖（防止错误/恶意输入把 AGENT_REPORTED 提升为 HUMAN_RULING）
        metadata.update(extra_metadata)
        metadata["authority_hint"] = "AGENT_INTERPRETATION"
    event = {
        "runtime_event_version": RUNTIME_EVENT_VERSION,
        "event_type": event_type,
        "source_type": "AGENT_REPORTED",
        "occurred_at": receipt["occurred_at"],
        "summary": receipt["summary"],
        "project_id": receipt["project"],
        "goal_id": receipt["goal"],
        "task_id": receipt["task"],
        "actor": receipt["actor"],
        "source_ref": receipt["source_ref"],
        "metadata": metadata,
    }
    evidence_refs = receipt.get("evidence_refs")
    if evidence_refs is not None:
        event["evidence_refs"] = list(evidence_refs)
    if receipt.get("result") is not None:
        metadata["result"] = receipt["result"]
    return event
