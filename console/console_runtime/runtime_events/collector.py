"""Generic Collector（GOAL-EMH-NATURAL-MEMORY-FORMATION-1 / Package A §7）。

职责仅限：
  receive -> validate -> normalize -> noise_filter -> semantic_dedup
  -> event_to_candidate_mapping -> existing intake

Collector 不是新的事实源。禁止：auto approve / auto promote / auto supersede
/ auto close goal / auto judge PASS / 直接 Journal append / 直接 SQLite write
/ 直接 Read Model write。

Event -> Candidate 映射复用现有 CANDIDATE_TYPES（禁止为 Runtime Event
复制 TASK_STARTED_CANDIDATE 等新类型）：

  生命周期类（TASK_STARTED/TASK_BLOCKED/TASK_RESUMED/SCOPE_CHANGE_REQUESTED/
  SCOPE_CHANGED/BASELINE_VERIFIED/WORKTREE_VERIFIED）   -> RUNTIME_OBSERVATION
  收口类（TASK_COMPLETED/GIT_CLOSEOUT/GOAL_CLOSED/GOAL_REOPENED） -> TASK_CLOSEOUT
  决策类（DECISION）                                    -> DECISION
  复核（READONLY_VERDICT/REDTEAM_VERDICT）              -> RUNTIME_OBSERVATION
   （verdict 的 PASS 只是 evidence producer 输出；不自动创建 Current Fact）

Source Classification -> 既有受控通道：
  MACHINE_GENERATED / DERIVED  -> RuntimeReceiptAdapter
     （receipt_kind 映射到 frozen source_type：RUNTIME_RECEIPT）
  AGENT_REPORTED               -> AgentReportAdapter（AGENT_REPORT，
     authority_hint 固定 AGENT_INTERPRETATION，绝不自动提升）
  HUMAN_RULING                 -> 首版拒绝自动 intake（人工通道），fail closed

首版降噪 = 显式 event_type 白名单 + 显式 producer emission（Collector 不
监听终端所有文本）+ 保守机械模式过滤（rg no match / quoting error /
pytest progress / debug 输出 / one-off retry 等）。
"""
import hashlib
import re

from runtime.jcs import canonical_json

from console_runtime.paths import run_dir
from console_runtime.runtime_events.contract import (  # noqa: E402
    RUNTIME_EVENT_VERSION, SOURCE_TYPES_SET,
    RuntimeEventError, validate_event)
from console_runtime.runtime_events.dedup import (  # noqa: E402
    LEDGER_FILENAME, SemanticDedup, stable_event_key)

# ---------------------------------------------------------------------------
# Event -> Candidate Type 映射（复用 EMH_MEMORY_CANDIDATE_V1 既有类型）
# ---------------------------------------------------------------------------
CANDIDATE_TYPE_RUNTIME_OBSERVATION = "RUNTIME_OBSERVATION"
CANDIDATE_TYPE_TASK_CLOSEOUT = "TASK_CLOSEOUT"
CANDIDATE_TYPE_DECISION = "DECISION"

EVENT_TYPE_TO_CANDIDATE_TYPE = {
    # 生命周期类
    "TASK_STARTED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "TASK_BLOCKED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "TASK_RESUMED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "SCOPE_CHANGE_REQUESTED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "SCOPE_CHANGED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "BASELINE_VERIFIED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "WORKTREE_VERIFIED": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    # 收口类
    "TASK_COMPLETED": CANDIDATE_TYPE_TASK_CLOSEOUT,
    "GIT_CLOSEOUT": CANDIDATE_TYPE_TASK_CLOSEOUT,
    "GOAL_CLOSED": CANDIDATE_TYPE_TASK_CLOSEOUT,
    "GOAL_REOPENED": CANDIDATE_TYPE_TASK_CLOSEOUT,
    # 决策类
    "DECISION": CANDIDATE_TYPE_DECISION,
    # 复核（verdict producer 输出；不自动 promotion）
    "READONLY_VERDICT": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
    "REDTEAM_VERDICT": CANDIDATE_TYPE_RUNTIME_OBSERVATION,
}

# candidate 默认 claim_domain（与 write_loop 测试既有用法对齐）
CLAIM_DOMAIN_BY_CANDIDATE_TYPE = {
    "DECISION": "POLICY",
    "TASK_CLOSEOUT": "INTERPRETATION",
    "RUNTIME_OBSERVATION": "INTERPRETATION",
}

# Source Classification -> 既有受控通道（receipt_kind 均为 frozen
# provenanceSourceType 枚举成员；None = 不走 runtime receipt 通道）
SOURCE_TYPE_TO_RECEIPT_KIND = {
    "MACHINE_GENERATED": "RUNTIME_RECEIPT",
    "DERIVED": "RUNTIME_RECEIPT",
    "AGENT_REPORTED": None,   # AgentReportAdapter 通道（AGENT_REPORT）
    "HUMAN_RULING": None,     # 治理裁决：拒绝自动 intake（人工通道）
}

# ---------------------------------------------------------------------------
# Noise Filter v0（非常保守的机械过滤；不尝试复杂 AI 判断）
# ---------------------------------------------------------------------------
NOISE_PATTERNS = (
    re.compile(r"^\s*rg:?\s+no matches? found", re.IGNORECASE),
    re.compile(r"^\s*single shell quoting error", re.IGNORECASE),
    re.compile(r"^\s*pytest\b.*\b(running|collecting|setup|teardown|progress)\b",
               re.IGNORECASE),
    re.compile(r"^\s*temporary debug output", re.IGNORECASE),
    re.compile(r"^\s*temporary sql print", re.IGNORECASE),
    re.compile(r"^\s*one-off retry", re.IGNORECASE),
    re.compile(r"^\s*PS[^>]*>", re.IGNORECASE),  # 普通命令回显提示符
)


def is_noise(event):
    """机械噪声检查：metadata.noise=True 或 summary 命中保守模式表。"""
    metadata = event.get("metadata") or {}
    if metadata.get("noise") is True:
        return True
    summary = event.get("summary") or ""
    return any(pattern.search(summary) for pattern in NOISE_PATTERNS)


# ---------------------------------------------------------------------------
# Event -> Candidate 参数（claim / claim_domain / evidence）
# ---------------------------------------------------------------------------
def build_claim(event):
    """确定性机械 claim：[goal/task 上下文] <summary>。"""
    context = []
    if event.get("goal_id"):
        context.append(event["goal_id"])
    if event.get("task_id"):
        context.append(event["task_id"])
    if context:
        return "[%s] %s" % ("/".join(context), event["summary"])
    return event["summary"]


def build_candidate_params(event):
    """Runtime Event -> CandidateStore.create 参数（纯函数，零写入）。"""
    candidate_type = EVENT_TYPE_TO_CANDIDATE_TYPE[event["event_type"]]
    receipt_kind = SOURCE_TYPE_TO_RECEIPT_KIND[event["source_type"]]
    claim_domain = CLAIM_DOMAIN_BY_CANDIDATE_TYPE[candidate_type]
    event_digest = hashlib.sha256(
        canonical_json(event).encode("utf-8")).hexdigest()
    evidence = {
        "source_type": (receipt_kind or "AGENT_REPORT"),
        "source_ref": event.get("source_ref")
        or "runtime-event://%s/%s" % (event["event_type"], event_digest[:16]),
        "source_revision": (event.get("metadata") or {}).get("source_revision"),
        "content_hash": event_digest,
        "observation_time": event["occurred_at"],
        "source_filename": "runtime-event-%s.json" % event_digest[:16],
    }
    return {
        "candidate_type": candidate_type,
        "project_id": event.get("project_id"),
        "claim": build_claim(event),
        "claim_domain": claim_domain,
        "evidence": evidence,
        "event_digest": event_digest,
    }


# ---------------------------------------------------------------------------
# 默认 intake：既有 WriteLoop 受控通道（薄接线；不修改后半段 pipeline）
# ---------------------------------------------------------------------------
def default_intake_factory(write_loop):
    """构造默认 intake 回调：按 Source Classification 选既有通道。"""
    def intake(event, params):
        if event["source_type"] == "AGENT_REPORTED":
            report_id = (event.get("metadata") or {}).get(
                "report_id") or event_digest_short(event)
            return write_loop.intake_agent_report(
                canonical_json(event).encode("utf-8"),
                agent_name=(event.get("actor") or (event.get("metadata") or {})
                            .get("agent_name") or "runtime-emitter"),
                report_id=report_id,
                source_revision=params["evidence"]["source_revision"],
                candidate_type=params["candidate_type"],
                claim=params["claim"], claim_domain=params["claim_domain"],
                project_id=params["project_id"],
                sensitivity_hint="NONE",
                source_filename=params["evidence"]["source_filename"],
                note="runtime_event:%s" % event["event_type"])
        receipt_kind = SOURCE_TYPE_TO_RECEIPT_KIND[event["source_type"]]
        return write_loop.intake_runtime_receipt(
            canonical_json(event).encode("utf-8"),
            receipt_kind=receipt_kind,
            candidate_type=params["candidate_type"],
            claim=params["claim"], claim_domain=params["claim_domain"],
            project_id=params["project_id"],
            source_ref=params["evidence"]["source_ref"],
            source_revision=params["evidence"]["source_revision"],
            sensitivity_hint="NONE",
            source_filename=params["evidence"]["source_filename"],
            note="runtime_event:%s" % event["event_type"],
            runtime_event={
                "event_type": event["event_type"],
                "source_type": event["source_type"],
                "goal_id": event.get("goal_id"),
                "task_id": event.get("task_id"),
                "occurred_at": event.get("occurred_at"),
            })
    return intake


def event_digest_short(event):
    digest = hashlib.sha256(canonical_json(event).encode("utf-8")).hexdigest()
    return digest[:16]


def _receipt(*, accepted, event, mapped_candidate_type=None, noise_filtered=False,
             duplicate=False, candidate_would_be_created=False, reason=None,
             candidate_id=None, dry_run=False, event_key=None):
    return {
        "accepted": accepted,
        "event_type": event.get("event_type"),
        "source_type": event.get("source_type"),
        "mapped_candidate_type": mapped_candidate_type,
        "noise_filtered": noise_filtered,
        "duplicate": duplicate,
        "candidate_would_be_created": candidate_would_be_created,
        "reason": reason,
        "candidate_id": candidate_id,
        "dry_run": dry_run,
        "event_key": event_key,
    }


class Collector:
    """Generic Collector：validate -> noise -> dedup -> mapping -> intake。

    - ledger_path: 去重 ledger（JSONL）；缺省 console/run/runtime_event_ledger.jsonl
    - write_loop: 默认 intake 用的 WriteLoop；缺省惰性构建（真实路径）
    - intake: 自定义 intake 回调（测试/fixture 注入；签名 intake(event, params)
      -> candidate dict）。缺省 = default_intake_factory(write_loop)
    """

    def __init__(self, ledger_path=None, write_loop=None, intake=None):
        if ledger_path is None:
            ledger_path = str(run_dir() / LEDGER_FILENAME)
        self._dedup = SemanticDedup(ledger_path)
        self._write_loop = write_loop
        self._intake = intake if intake is not None else None

    @property
    def dedup(self):
        return self._dedup

    def _get_intake(self):
        if self._intake is None:
            self._intake = default_intake_factory(self._loop())
        return self._intake

    def _loop(self):
        if self._write_loop is None:
            from console_runtime.write_loop import WriteLoop
            self._write_loop = WriteLoop()
        return self._write_loop

    def process(self, event, *, dry_run=False):
        """受理一个 Runtime Event -> 结构化 receipt。

        dry_run=True：零写入（不创建 Candidate、不写 Journal、不写 ledger、
        不修改 canonical / Read Model），但会查询 ledger 报告 duplicate。
        """
        # 1) validate（fail closed）
        try:
            validate_event(event)
        except RuntimeEventError as exc:
            return _receipt(accepted=False, event=event,
                            reason="VALIDATION_FAILED: %s" % exc)
        # 2) noise filter（机械）
        if is_noise(event):
            return _receipt(accepted=False, event=event,
                            mapped_candidate_type=EVENT_TYPE_TO_CANDIDATE_TYPE[
                                event["event_type"]],
                            noise_filtered=True,
                            candidate_would_be_created=False,
                            reason="NOISE_FILTERED: summary 命中保守机械模式")
        # 3) semantic dedup（dry-run 只查询 ledger，不写入）
        duplicate = self._dedup.contains(event)
        # 4) mapping
        candidate_type = EVENT_TYPE_TO_CANDIDATE_TYPE[event["event_type"]]
        if duplicate:
            return _receipt(
                accepted=True, event=event, mapped_candidate_type=candidate_type,
                duplicate=True, candidate_would_be_created=False,
                reason="DUPLICATE_RUNTIME_EVENT: %s"
                       % stable_event_key(event),
                dry_run=dry_run, event_key=stable_event_key(event))
        # 5) HUMAN_RULING：治理裁决必须人工通道（fail closed，不自动 intake）
        if event["source_type"] == "HUMAN_RULING":
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="HUMAN_RULING 事件必须经人工通道；Collector 拒绝自动 "
                       "intake（Collector 不是事实源）",
                dry_run=dry_run, event_key=stable_event_key(event))
        # 6) intake（dry-run 提前返回，不创建）
        params = build_candidate_params(event)
        if dry_run:
            return _receipt(
                accepted=True, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=True, reason="DRY_RUN",
                dry_run=True, event_key=stable_event_key(event))
        try:
            candidate = self._get_intake()(event, params)
        except Exception as exc:
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="INTAKE_FAILED: %r" % (exc,),
                event_key=stable_event_key(event))
        # 7) 受理成功 -> 记录 dedup（仅非 dry-run）
        key = self._dedup.record(event, candidate.get("candidate_id"))
        return _receipt(
            accepted=True, event=event, mapped_candidate_type=candidate_type,
            candidate_would_be_created=True,
            reason="CANDIDATE_CREATED",
            candidate_id=candidate.get("candidate_id"),
            event_key=key)
