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
from ingestion.sensitivity import (SEMANTIC_INVALID_INPUT,
                                   SEMANTIC_SECRET_BLOCKED,
                                   inspect_semantic_content)

from console_runtime.paths import run_dir
from console_runtime.runtime_events.contract import (  # noqa: E402
    RUNTIME_EVENT_VERSION, SOURCE_TYPES_SET,
    RuntimeEventError, safe_validation_diagnostic, validate_event)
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
                note="runtime_event:%s" % event["event_type"],
                runtime_event=event)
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
            runtime_event=event)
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
    - enable_real_intake: 显式授权真实 intake（Pre-B §15）。默认 False：
      非 dry-run 请求但未显式启用 -> fail closed（INTAKE_DISABLED）。
      显式注入 intake 视为 test intake 授权（与 enable_real_intake=True 等价）。
    """

    def __init__(self, ledger_path=None, write_loop=None, intake=None,
                 enable_real_intake=False):
        if ledger_path is None:
            ledger_path = str(run_dir() / LEDGER_FILENAME)
        self._dedup = SemanticDedup(ledger_path)
        self._write_loop = write_loop
        self._intake = intake if intake is not None else None
        # Pre-B §15：普通 Collector() 不得因调用方忘记参数就写真实 Candidate
        self._real_intake_enabled = bool(enable_real_intake or intake is not None)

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

    def process(self, event, *, dry_run=True):
        """受理一个 Runtime Event -> 结构化 receipt。

        dry_run=True（默认）：零写入（不创建 Candidate、不写 Journal、不写
        ledger、不修改 canonical / Read Model），但会查询 ledger 报告 duplicate。

        Pre-B §15/§16：非 dry-run 但未显式启用 real intake（enable_real_intake
        或注入 intake）-> fail closed（accepted=False / INTAKE_DISABLED）。
        Pre-B §17：真实 write 必须有稳定生产者引用（source_ref 或
        metadata.report_id），否则 REAL_WRITE_REJECTED。
        Pre-B §19-§21：真实 intake 前先原子 claim（跨进程去重 gate）；
        intake 成功 -> confirm；明确失败 -> release（允许安全 retry）。
        """
        # 1) validate（fail closed）
        try:
            validate_event(event)
        except RuntimeEventError as exc:
            diagnostic = safe_validation_diagnostic(exc)
            return _receipt(accepted=False, event={},
                            reason="VALIDATION_FAILED:%s" %
                            diagnostic["reason_code"])
        # 2) semantic secret/type gate：必须早于 dedup/mapping 的任何 JCS，
        # 并与 Bridge/WriteLoop 复用同一个 raw-leaf inspection primitive。
        inspection = inspect_semantic_content(event)
        if inspection["decision"] == SEMANTIC_SECRET_BLOCKED:
            return _receipt(accepted=False, event={}, reason="SECRET_BLOCKED")
        if inspection["decision"] == SEMANTIC_INVALID_INPUT:
            return _receipt(
                accepted=False, event={},
                reason="VALIDATION_FAILED:INVALID_SEMANTIC_INPUT")
        # 3) noise filter（机械）
        if is_noise(event):
            return _receipt(accepted=False, event=event,
                            mapped_candidate_type=EVENT_TYPE_TO_CANDIDATE_TYPE[
                                event["event_type"]],
                            noise_filtered=True,
                            candidate_would_be_created=False,
                            reason="NOISE_FILTERED: summary 命中保守机械模式")
        # 4) semantic dedup 预检（只读；dry-run 只查询 ledger，不写入）
        duplicate = self._dedup.contains(event)
        # 5) mapping
        candidate_type = EVENT_TYPE_TO_CANDIDATE_TYPE[event["event_type"]]
        if duplicate:
            return _receipt(
                accepted=True, event=event, mapped_candidate_type=candidate_type,
                duplicate=True, candidate_would_be_created=False,
                reason="DUPLICATE_RUNTIME_EVENT: %s"
                       % stable_event_key(event),
                dry_run=dry_run, event_key=stable_event_key(event))
        # 6) HUMAN_RULING：治理裁决必须人工通道（fail closed，不自动 intake）
        if event["source_type"] == "HUMAN_RULING":
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="HUMAN_RULING 事件必须经人工通道；Collector 拒绝自动 "
                       "intake（Collector 不是事实源）",
                dry_run=dry_run, event_key=stable_event_key(event))
        params = build_candidate_params(event)
        # 7) dry-run：观察模式提前返回（零写入）
        if dry_run:
            return _receipt(
                accepted=True, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=True, reason="DRY_RUN",
                dry_run=True, event_key=stable_event_key(event))
        # 8) real intake gate（Pre-B §15/§16：漏参数只能少写，不能多写）
        if not self._real_intake_enabled:
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="INTAKE_DISABLED: real intake 未显式启用（Collector "
                       "enable_real_intake=False 且未注入 intake）",
                dry_run=False, event_key=stable_event_key(event))
        # 9) stable producer identity（Pre-B §17：真实 write 必须稳定引用）
        if not (event.get("source_ref")
                or (event.get("metadata") or {}).get("report_id")):
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="REAL_WRITE_REJECTED: 真实 write 必须带稳定生产者引用 "
                       "（source_ref 或 metadata.report_id）",
                dry_run=False, event_key=stable_event_key(event))
        # 10) 跨进程原子 claim（Pre-B §19：只有 claim 成功者进入 intake）
        key = self._dedup.claim(event)
        if key is None:
            return _receipt(
                accepted=True, event=event, mapped_candidate_type=candidate_type,
                duplicate=True, candidate_would_be_created=False,
                reason="DUPLICATE_RUNTIME_EVENT: %s" % stable_event_key(event),
                dry_run=False, event_key=stable_event_key(event))
        # 11) intake（claim 后执行；失败 -> release 允许安全 retry）
        try:
            candidate = self._get_intake()(event, params)
        except Exception as exc:
            self._dedup.release(event)
            return _receipt(
                accepted=False, event=event, mapped_candidate_type=candidate_type,
                candidate_would_be_created=False,
                reason="INTAKE_FAILED",
                event_key=stable_event_key(event))
        # 12) 受理成功 -> confirm（PENDING -> CONFIRMED）
        self._dedup.confirm(event, candidate.get("candidate_id"))
        return _receipt(
            accepted=True, event=event, mapped_candidate_type=candidate_type,
            candidate_would_be_created=True,
            reason="CANDIDATE_CREATED",
            candidate_id=candidate.get("candidate_id"),
            event_key=key)
