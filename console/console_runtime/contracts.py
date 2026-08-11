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
    "project_id",       # 显式 project id（如 project:quant-research-workbench）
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
DEFAULT_PROJECT_ID = "project:quant-research-workbench"  # 当前唯一真实 ACTIVE 项目
