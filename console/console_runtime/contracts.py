"""GOAL-EMH-9 正式契约：EMH_MEMORY_CANDIDATE_V1 / EMH_RECALL_REQUEST_V1 /
EMH_CONTEXT_PACK_V1（Interaction Runtime 与 UI/CLI/API 的共享语义）。

设计原则：
- 契约只表达操作层语义；canonical 事实（Journal/state/room/relation）一律由
  冻结 runtime 裁决，本层不重复定义 truth。
- candidate 状态机：DETECTED -> PREPARED -> READY_FOR_REVIEW -> APPROVED /
  REJECTED / STALE / FAILED（REJECTED/STALE/FAILED 为 terminal；APPROVED 后
  canonical commit 结果写入 candidate 审计字段）。
- Recall intent 第一版枚举固定，禁止自由生成不可控 intent。
- Context Pack 必须 deterministic：相同 canonical_revision + query + scope +
  budget 重复运行得到相同结果（全排序 + JCS）。
"""
from collections import namedtuple

# ---------------------------------------------------------------------------
# Candidate 契约
# ---------------------------------------------------------------------------
CANDIDATE_CONTRACT_VERSION = "EMH_MEMORY_CANDIDATE_V1"

# candidate_type 第一版枚举（操作层分类；canonical 摄入实体类型由现有
# Normalizer 决定：PROVENANCE + MEMORY，memory_type 按候选类型映射）
CANDIDATE_TYPES = (
    "DECISION",        # 决策候选（claim = 决策陈述；memory_type=POLICY）
    "INCIDENT",        # 事件/事故候选（memory_type=EVENT）
    "RUNTIME_OBSERVATION",  # 运行时观察候选（memory_type=FACT）
    "TASK_CLOSEOUT",   # 任务收尾候选（memory_type=SUMMARY）
    "EXPLICIT_REMEMBER",    # 显式记住候选（memory_type=FACT/POLICY）
)

# candidate 状态机（第一版）
CANDIDATE_STATUSES = (
    "DETECTED",          # 进入 Inbox，尚未校验
    "PREPARED",          # 全链校验通过（admission+sensitivity+normalize），
                         # 但 review packet 尚未呈现/批准
    "READY_FOR_REVIEW",  # review packet 已生成，等待用户 approve/reject
    "APPROVED",          # 已批准且 canonical commit 完成
    "REJECTED",          # 用户拒绝（terminal）
    "STALE",             # approval binding 失效（terminal；可重新 prepare）
    "FAILED",            # prepare/approve 校验失败（terminal）
)

# 每个 candidate_type 的默认 memory_type 映射（写入 canonical 时的 MEMORY 类型）
MEMORY_TYPE_BY_CANDIDATE_TYPE = {
    "DECISION": "POLICY",
    "INCIDENT": "EVENT",
    "RUNTIME_OBSERVATION": "FACT",
    "TASK_CLOSEOUT": "SUMMARY",
    "EXPLICIT_REMEMBER": "FACT",
}

# ---------------------------------------------------------------------------
# Receipt semantic spine
# ---------------------------------------------------------------------------
# This is the single receipt_type -> Candidate/Canonical/Recall mapping used by
# the Receipt Gateway, read-time compatibility bridges and public write
# contract.  Receipt types remain open at the receipt schema boundary, so an
# unknown token has an explicit fail-closed semantic profile instead of being
# silently promoted to TASK_CLOSEOUT.
RECEIPT_SEMANTIC_PROFILE_VERSION = "EMH_RECEIPT_SEMANTIC_PROFILE_V1"

ReceiptSemanticProfile = namedtuple(
    "ReceiptSemanticProfile",
    (
        "candidate_type", "claim_domain", "canonical_entity_type",
        "canonical_memory_type", "recall_intents",
        "current_context_eligibility", "retrospective",
        "true_goal_closeout", "current_context_effect",
        "required_resulting_state_fields",
    ),
)

CURRENT_CONTEXT_LANE_STATES = (
    "ACTIONABLE",
    "EXTERNAL_WAIT",
    "INTERNAL_BLOCKED",
)
MAINLINE_NAVIGATION_REQUIRED_FIELDS = (
    "active_goal",
    "lane_state",
    "current_phase",
    "latest_decision",
    "next_action",
    "blockers",
)
CURRENT_CONTEXT_PROJECTION_READABLE_FIELDS = (
    "active_goal",
    "current_phase",
    "latest_decision",
    "next_action",
    "blockers",
    "parallel_lanes",
)


def _receipt_profile(candidate_type, claim_domain, recall_intents, *,
                     current_context_eligibility, retrospective,
                     true_goal_closeout=False,
                     current_context_effect="ENGINEERING_FACT_ONLY",
                     required_resulting_state_fields=()):
    return ReceiptSemanticProfile(
        candidate_type=candidate_type,
        claim_domain=claim_domain,
        canonical_entity_type="MEMORY",
        canonical_memory_type=MEMORY_TYPE_BY_CANDIDATE_TYPE[candidate_type],
        recall_intents=tuple(recall_intents),
        current_context_eligibility=current_context_eligibility,
        retrospective=bool(retrospective),
        true_goal_closeout=bool(true_goal_closeout),
        current_context_effect=current_context_effect,
        required_resulting_state_fields=tuple(
            required_resulting_state_fields),
    )


_CURRENT_ENGINEERING = _receipt_profile(
    "EXPLICIT_REMEMBER", "INTERPRETATION", ("CURRENT_CONTEXT", "HISTORY"),
    current_context_eligibility="DIRECT", retrospective=False)
_MAINLINE_NAVIGATION = _receipt_profile(
    "EXPLICIT_REMEMBER", "INTERPRETATION", ("CURRENT_CONTEXT", "HISTORY"),
    current_context_eligibility="DIRECT", retrospective=False,
    current_context_effect="EXPLICIT_PRIMARY_MAINLINE",
    required_resulting_state_fields=MAINLINE_NAVIGATION_REQUIRED_FIELDS)
_HISTORICAL_ENGINEERING = _receipt_profile(
    "EXPLICIT_REMEMBER", "INTERPRETATION", ("HISTORY", "EVIDENCE"),
    current_context_eligibility="CONDITIONAL", retrospective=True)
_DECISION = _receipt_profile(
    "DECISION", "INTERPRETATION", ("DECISION", "HISTORY", "WHY"),
    current_context_eligibility="DIRECT", retrospective=False)
_POLICY_DECISION = _receipt_profile(
    "DECISION", "POLICY", ("DECISION", "HISTORY", "WHY"),
    current_context_eligibility="DIRECT", retrospective=False)
_INCIDENT_HISTORY = _receipt_profile(
    "INCIDENT", "RUNTIME", ("INCIDENT", "HISTORY", "WHY", "TIMELINE"),
    current_context_eligibility="CONDITIONAL", retrospective=True)
_RUNTIME_OBSERVATION = _receipt_profile(
    "RUNTIME_OBSERVATION", "RUNTIME", ("EVIDENCE", "HISTORY", "TIMELINE"),
    current_context_eligibility="CONDITIONAL", retrospective=True)
_TRUE_GOAL_CLOSEOUT = _receipt_profile(
    "TASK_CLOSEOUT", "INTERPRETATION", ("HISTORY", "TIMELINE"),
    current_context_eligibility="INELIGIBLE", retrospective=True,
    true_goal_closeout=True)

RECEIPT_SEMANTIC_PROFILES = {
    # This is the sole explicit authority for selecting the project mainline.
    "MAINLINE_NAVIGATION": _MAINLINE_NAVIGATION,

    # Active construction records may supply explicit current goal state.
    "CONSTRUCTION": _CURRENT_ENGINEERING,
    "FIX": _CURRENT_ENGINEERING,
    "TASK_ADMISSION": _CURRENT_ENGINEERING,

    # Review/completion records remain recallable history but are not current
    # engineering-state authority merely because their Candidate is approved.
    "TASK_COMPLETED": _HISTORICAL_ENGINEERING,
    "TASK_EXECUTION_RECEIPT": _HISTORICAL_ENGINEERING,
    "READ_ONLY_INVESTIGATION": _HISTORICAL_ENGINEERING,
    "READ_ONLY_REVIEW": _HISTORICAL_ENGINEERING,
    "ARCHITECTURE_RED_TEAM": _HISTORICAL_ENGINEERING,

    # Decision-bearing receipt types use the existing DECISION Candidate; only
    # the explicit policy reconciliation route has POLICY claim-domain status.
    "ARCHITECTURE_DESIGN": _DECISION,
    "GOAL_TREE_RECONCILIATION": _DECISION,
    "POLICY_RECONCILIATION": _POLICY_DECISION,

    # Incident/runtime records have distinct Canonical memory semantics.
    "INCIDENT_HISTORY": _INCIDENT_HISTORY,
    "ENGINEERING_USAGE_FRICTION": _INCIDENT_HISTORY,
    "RUNTIME_ACCEPTANCE": _RUNTIME_OBSERVATION,
    "SELF_USAGE_TEST": _RUNTIME_OBSERVATION,
    "VERIFICATION": _RUNTIME_OBSERVATION,

    # This is the only receipt_type with true TASK_CLOSEOUT semantics.
    "GOAL_CLOSEOUT": _TRUE_GOAL_CLOSEOUT,
}

UNKNOWN_RECEIPT_SEMANTIC_PROFILE = _receipt_profile(
    "EXPLICIT_REMEMBER", "INTERPRETATION", ("HISTORY", "EVIDENCE"),
    current_context_eligibility="CONDITIONAL", retrospective=True)

# Read-time compatibility map for legacy receipt entities ingested before
# semantic routing was finalized. Public distributions ship empty by default;
# private deployments may inject deployment-specific entity overrides locally.
LEGACY_RECEIPT_SEMANTIC_OVERRIDES = {}


def receipt_semantic_profile(receipt_type):
    """Return (profile, known) for an exact normalized receipt_type token."""
    normalized = str(receipt_type or "").strip().upper()
    profile = RECEIPT_SEMANTIC_PROFILES.get(normalized)
    if profile is None:
        return UNKNOWN_RECEIPT_SEMANTIC_PROFILE, False
    return profile, True


def receipt_candidate_type(receipt):
    """Resolve Candidate semantics without open-ended role/content inference."""
    profile, known = receipt_semantic_profile(receipt.get("receipt_type"))
    # Preserve the established failed/blocked/evidence-gap incident behavior,
    # while GOAL_CLOSEOUT remains the sole true TASK_CLOSEOUT route.
    result = ((receipt.get("outcome") or {}).get("result") or "").upper()
    if known and not profile.true_goal_closeout and result in (
            "FAILED", "BLOCKED", "EVIDENCE_GAP"):
        return "INCIDENT"
    return profile.candidate_type


def receipt_type_from_claim(claim):
    """Read the exact Gateway claim header; never infer from free text."""
    if not isinstance(claim, str):
        return None
    for line in claim.splitlines():
        if line.startswith("receipt_type="):
            value = line.partition("=")[2].strip()
            return value if value else None
    return None


def receipt_semantic_contract(profile):
    """Return a JSON-safe public view of a semantic profile."""
    return {
        "candidate_type": profile.candidate_type,
        "claim_domain": profile.claim_domain,
        "canonical_semantic": {
            "entity_type": profile.canonical_entity_type,
            "memory_type": profile.canonical_memory_type,
        },
        "recall_semantic": list(profile.recall_intents),
        "current_context_eligibility": profile.current_context_eligibility,
        "current_context_force_include": False,
        "history_or_retrospective": profile.retrospective,
        "true_goal_closeout": profile.true_goal_closeout,
        "current_context_effect": profile.current_context_effect,
        "required_resulting_state_fields": list(
            profile.required_resulting_state_fields),
    }

# Candidate 必填字段（EMH_MEMORY_CANDIDATE_V1 最小契约；缺省值由 store 填充）
CANDIDATE_REQUIRED_FIELDS = (
    "candidate_id",
    "candidate_type",
    "project_id",
    "room_id",
    "claim",
    "claim_domain",
    "evidence",
    "created_at",
    "candidate_digest",
    "status",
)
CANDIDATE_EVIDENCE_FIELDS = (
    "source_type",
    "source_ref",
    "source_revision",
    "content_hash",
    "observation_time",
)

# ---------------------------------------------------------------------------
# Recall 契约
# ---------------------------------------------------------------------------
RECALL_CONTRACT_VERSION = "EMH_RECALL_REQUEST_V1"

RECALL_INTENTS = (
    "CURRENT_CONTEXT",  # 默认：当前项目事实 + 关键约束 + 当前决策
    "HISTORY",          # 历史：STALE/SUPERSEDED/incident chain/relations
    "WHY",              # 因果深挖：provenance + evidence + relation chain
    "DECISION",         # 决策专查（含 lineage）
    "INCIDENT",         # 事件专查
    "EVIDENCE",         # 证据/来源专查
    "PROVENANCE",       # 来源身份、authority 与 content hash 专查
    "TIMELINE",         # project/room scoped canonical event timeline
)

# intent -> 是否允许 L3 Deep History（默认只允许 WHY/HISTORY/EVIDENCE 加载）
DEEP_HISTORY_INTENTS = ("WHY", "HISTORY", "EVIDENCE", "PROVENANCE", "TIMELINE")

RECALL_REQUEST_FIELDS = (
    "query",
    "project_id",       # 显式 project id（如 project:example）
    "intent",           # RECALL_INTENTS 之一
    "budget",           # 最大上下文字符数（context_chars 上限）
    "include_history",  # bool：显式要求历史（等价 intent=HISTORY 作用域）
    "include_provenance",  # bool：是否在 included 项附带 provenance 摘要
    "closed_room_ids",  # 显式历史深挖的 CLOSED/ARCHIVED Room 白名单
)

DEFAULT_RECALL_BUDGET = 8000  # 默认 Context Pack 预算（字符）
MAX_RECALL_BUDGET = 32000
MAX_RECALL_QUERY_CHARS = 2048
MAX_RECALL_CLOSED_ROOMS = 8

CONTEXT_PACK_CONTRACT_VERSION = "EMH_CONTEXT_PACK_V1"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
PROJECT_CONTEXT_REQUIRED = "PROJECT_CONTEXT_REQUIRED"
