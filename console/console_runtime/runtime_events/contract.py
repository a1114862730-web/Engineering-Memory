"""EMH Runtime Event Contract V0.1（GOAL-EMH-NATURAL-MEMORY-FORMATION-1 / Package A）。

定位：薄、通用、与模型无关的 Runtime Event 契约。标准工程事件通过本契约
进入 Generic Collector，再经既有 Candidate 流程（EMH_MEMORY_CANDIDATE_V1）
进入 Inbox。本契约**不是** Journal envelope 的替代品，也**不建立**第二套
canonical schema：

- 本契约是操作层/采集层语义；canonical 事实（Journal/state/room/relation）
  一律由冻结 runtime 裁决；
- goal_id/task_id 属于 Runtime/Collector 上下文，不属于 canonical 实体标识；
- source/evidence 引用尽量映射到现有 provenance 枚举（ingestion 层
  SOURCE_TYPES 为 frozen 白名单）；
- supersedes 不允许作为普通字段绕过现有 Relation 机制（禁止）。

首版 domain event types（仅白名单；未知 event_type fail closed）：

  生命周期: TASK_STARTED / TASK_BLOCKED / TASK_RESUMED
             SCOPE_CHANGE_REQUESTED / SCOPE_CHANGED
             BASELINE_VERIFIED / WORKTREE_VERIFIED
  收口:      TASK_COMPLETED / GIT_CLOSEOUT / GOAL_CLOSED / GOAL_REOPENED
  决策:      DECISION
  复核:      READONLY_VERDICT / REDTEAM_VERDICT

Source Classification（4 类）：
  MACHINE_GENERATED  来自 Git / PowerShell / Execution Guard / 测试程序 /
                     文件系统 / 未来受控 runtime——机器事实，最高可信度
  AGENT_REPORTED     来自 Codex / DeepSeek / Gemini / MiMo / Hermes / Future
                     Agent——evidence 生产者，不自动提升 authority
  HUMAN_RULING       例如 DECISION / SCOPE_CHANGED approval / GOAL_CLOSED /
                     GOAL_REOPENED——治理裁决，本包不自动生成
  DERIVED            由已有事实推导出的系统性事件——不得升级为 Human Ruling
"""
from datetime import datetime

RUNTIME_EVENT_CONTRACT_ID = "EMH_RUNTIME_EVENT_V0_1"
RUNTIME_EVENT_VERSION = "0.1"

PERSISTENT_VALIDATION_REASON_CODES = frozenset((
    "INVALID_EVENT_OBJECT",
    "MISSING_REQUIRED_FIELD",
    "UNKNOWN_FIELD",
    "INVALID_CONTRACT_VERSION",
    "INVALID_EVENT_TYPE",
    "INVALID_SOURCE_TYPE",
    "INVALID_OCCURRED_AT",
    "INVALID_FIELD_TYPE",
    "INVALID_SEMANTIC_INPUT",
    "INVALID_EVENT_CONTRACT",
))

# 首版 domain event types（白名单；Collector 只处理白名单内事件）
EVENT_TYPES = (
    "TASK_STARTED",
    "TASK_BLOCKED",
    "TASK_RESUMED",
    "SCOPE_CHANGE_REQUESTED",
    "SCOPE_CHANGED",
    "TASK_COMPLETED",
    "READONLY_VERDICT",
    "REDTEAM_VERDICT",
    "DECISION",
    "BASELINE_VERIFIED",
    "WORKTREE_VERIFIED",
    "GIT_CLOSEOUT",
    "GOAL_CLOSED",
    "GOAL_REOPENED",
)
EVENT_TYPES_SET = frozenset(EVENT_TYPES)

# Source Classification（首版 4 类）
SOURCE_TYPES = (
    "MACHINE_GENERATED",
    "AGENT_REPORTED",
    "HUMAN_RULING",
    "DERIVED",
)
SOURCE_TYPES_SET = frozenset(SOURCE_TYPES)

# 必填字段（最小契约；其余字段均为 optional，缺省不要求有值）
REQUIRED_EVENT_FIELDS = (
    "runtime_event_version",
    "event_type",
    "source_type",
    "occurred_at",
    "summary",
)
OPTIONAL_EVENT_FIELDS = (
    "project_id",
    "room_id",
    "goal_id",
    "task_id",
    "actor",
    "source_ref",
    "evidence_refs",
    "metadata",
)

# 字符串型 optional 字段（值存在时必须是非空字符串）
_STRING_OPTIONAL_FIELDS = (
    "project_id", "room_id", "goal_id", "task_id", "actor", "source_ref")


class RuntimeEventError(ValueError):
    """Runtime Event 非法（写入前 REJECT；fail closed）。"""

    def __init__(self, message, *, error_code="INVALID_EVENT_CONTRACT",
                 field_name="UNKNOWN_FIELD"):
        super().__init__(message)
        self.error_code = error_code
        self.field_name = (field_name if field_name in
                           set(REQUIRED_EVENT_FIELDS + OPTIONAL_EVENT_FIELDS)
                           else "UNKNOWN_FIELD")

    def persistent_diagnostic(self):
        """返回唯一允许持久化的 validation diagnostic。

        message 可能含攻击者控制的 value，只能留在当前 call stack；durable
        runtime artifact 只能保存这里的固定 code/validator/known field。
        """
        return {
            "reason_code": self.error_code,
            "validator_class": RUNTIME_EVENT_CONTRACT_ID,
            "safe_field": self.field_name,
            "contract_version": RUNTIME_EVENT_VERSION,
        }


def safe_validation_diagnostic(exc):
    """将 validation exception 降为固定、无输入值的持久化诊断。"""
    if isinstance(exc, RuntimeEventError):
        return exc.persistent_diagnostic()
    return {
        "reason_code": "INVALID_EVENT_CONTRACT",
        "validator_class": RUNTIME_EVENT_CONTRACT_ID,
        "safe_field": "UNKNOWN_FIELD",
        "contract_version": RUNTIME_EVENT_VERSION,
    }


def normalize_persistent_validation_diagnostic(diagnostic):
    """防御性规范化持久化诊断；任何未知值都降级为固定常量。"""
    data = diagnostic if isinstance(diagnostic, dict) else {}
    reason_code = data.get("reason_code")
    if reason_code not in PERSISTENT_VALIDATION_REASON_CODES:
        reason_code = "INVALID_EVENT_CONTRACT"
    safe_fields = set(REQUIRED_EVENT_FIELDS + OPTIONAL_EVENT_FIELDS)
    safe_field = data.get("safe_field")
    if safe_field not in safe_fields:
        safe_field = "UNKNOWN_FIELD"
    return {
        "reason_code": reason_code,
        "validator_class": RUNTIME_EVENT_CONTRACT_ID,
        "safe_field": safe_field,
        "contract_version": RUNTIME_EVENT_VERSION,
    }


def _check_iso_timestamp(value, field):
    if type(value) is not str:
        raise RuntimeEventError(
            "%s 必须为 ISO-8601 字符串" % field,
            error_code="INVALID_FIELD_TYPE", field_name=field)
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RuntimeEventError(
            "%s 不是合法 ISO-8601 时间戳: %r" % (field, value),
            error_code="INVALID_OCCURRED_AT", field_name=field)


def validate_event(event):
    """完整契约校验（fail closed）：字段 / 白名单 / 格式。

    校验不修改 event；失败抛 RuntimeEventError。未知字段一律拒绝
    （与 ingestion envelope 行为一致，防止 emitter 端拼写错误静默通过）。
    """
    if type(event) is not dict:
        raise RuntimeEventError(
            "runtime event 必须为对象", error_code="INVALID_EVENT_OBJECT")
    if not all(type(key) is str for key in event):
        raise RuntimeEventError(
            "runtime event 的字段名必须为字符串",
            error_code="INVALID_FIELD_TYPE", field_name="UNKNOWN_FIELD")
    for field in REQUIRED_EVENT_FIELDS:
        if field not in event:
            raise RuntimeEventError(
                "runtime event 缺 required 字段: %s" % field,
                error_code="MISSING_REQUIRED_FIELD", field_name=field)
    unknown = set(event) - set(REQUIRED_EVENT_FIELDS) - set(OPTIONAL_EVENT_FIELDS)
    if unknown:
        raise RuntimeEventError(
            "runtime event 含未知字段: %s" % sorted(unknown),
            error_code="UNKNOWN_FIELD", field_name="UNKNOWN_FIELD")
    if (type(event["runtime_event_version"]) is not str
            or event["runtime_event_version"] != RUNTIME_EVENT_VERSION):
        raise RuntimeEventError(
            "不支持的 runtime_event_version: %r（当前 %s）"
            % (event["runtime_event_version"], RUNTIME_EVENT_VERSION),
            error_code="INVALID_CONTRACT_VERSION",
            field_name="runtime_event_version")
    if (type(event["event_type"]) is not str
            or event["event_type"] not in EVENT_TYPES_SET):
        raise RuntimeEventError(
            "未知 event_type: %r（不在 EMH_RUNTIME_EVENT_V0_1 白名单）"
            % (event["event_type"],), error_code="INVALID_EVENT_TYPE",
            field_name="event_type")
    if (type(event["source_type"]) is not str
            or event["source_type"] not in SOURCE_TYPES_SET):
        raise RuntimeEventError(
            "未知 source_type: %r（须为 4 类 Source Classification 之一）"
            % (event["source_type"],), error_code="INVALID_SOURCE_TYPE",
            field_name="source_type")
    _check_iso_timestamp(event["occurred_at"], "occurred_at")
    summary = event["summary"]
    if not (type(summary) is str and summary.strip()):
        raise RuntimeEventError(
            "summary 必须为非空字符串", error_code="INVALID_FIELD_TYPE",
            field_name="summary")
    for field in _STRING_OPTIONAL_FIELDS:
        value = event.get(field)
        if value is not None and not (type(value) is str and value):
            raise RuntimeEventError(
                "%s 必须为非空字符串或 null" % field,
                error_code="INVALID_FIELD_TYPE", field_name=field)
    evidence_refs = event.get("evidence_refs")
    if evidence_refs is not None:
        if not (type(evidence_refs) is list
                and all(type(ref) is str and ref for ref in evidence_refs)):
            raise RuntimeEventError(
                "evidence_refs 必须为字符串数组或 null",
                error_code="INVALID_FIELD_TYPE", field_name="evidence_refs")
    metadata = event.get("metadata")
    if metadata is not None and type(metadata) is not dict:
        raise RuntimeEventError(
            "metadata 必须为对象或 null", error_code="INVALID_FIELD_TYPE",
            field_name="metadata")
    return event
