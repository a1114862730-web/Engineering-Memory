"""Event Envelope 定义、payload 校验、生命周期白名单与迁移校验。

冻结 Contract（GOAL-EMH-2 Stage-1 Final Correction 后）：
- required: event_id / event_type / event_schema_version / sequence_number / recorded_at /
            producer / payload / previous_event_digest / event_digest
- optional: occurred_at / actor
- 禁止: transaction_id
- event_digest = SHA-256( RFC8785-JCS( envelope 去除 event_digest 自身 ) )
- genesis: previous_event_digest = null
- event[n].previous_event_digest == event[n-1].event_digest
"""
from .ids import EVT_ID_RE, ULID_RE
from .jcs import SAFE_INT_MAX, jcs_sha256_hex
from .state_commitment import COMMITMENT_EVENT, COMMITMENT_EVENT_VERSION, validate_proof

EVENT_SCHEMA_VERSION = "0.1"
EVENT_TYPES = ("ENTITY_CREATED", "ENTITY_LIFECYCLE_UPDATED", COMMITMENT_EVENT)
PRODUCERS = ("INGESTOR", "AGENT", "HUMAN_RULING", "SYSTEM", "REPAIR_TOOL")

# G2: Runtime counters 边界（Event/Checkpoint 契约字段），自 JCS safe integer 域按字段收窄
SEQUENCE_MIN = 1                # sequence_number: [1, max]
COUNTER_MIN = 0                 # event_count / last_event_sequence: [0, max]
RUNTIME_COUNTER_MAX = SAFE_INT_MAX

# 7 类领域实体（SNAPSHOT 为 checkpoint-bound read context，不入事件流/state_digest）
ENTITY_TYPES = ("MEMORY", "DECISION", "INCIDENT", "PROVENANCE", "RELATION", "PROMOTION", "ROOM")
ID_FIELD_BY_TYPE = {
    "MEMORY": "memory_id",
    "DECISION": "decision_id",
    "INCIDENT": "incident_id",
    "PROVENANCE": "provenance_id",
    "RELATION": "relation_id",
    "PROMOTION": "promotion_id",
    "ROOM": "room_id",
}
ID_PREFIX_BY_TYPE = {
    "MEMORY": "MEM-",
    "DECISION": "DEC-",
    "INCIDENT": "INC-",
    "PROVENANCE": "PROV-",
    "RELATION": "REL-",
    "PROMOTION": "PROMO-",
    "ROOM": "ROOM-",
}

REQUIRED_ENVELOPE_FIELDS = (
    "event_id", "event_type", "event_schema_version", "sequence_number",
    "recorded_at", "producer", "payload", "previous_event_digest", "event_digest",
)
OPTIONAL_ENVELOPE_FIELDS = ("occurred_at", "actor")

# MUTATION_POLICY：lifecycle fields 允许 in-place 更新；substantive content 永不进入 changes
LIFECYCLE_WHITELIST = {
    "MEMORY": {"status", "freshness_status", "valid_to", "last_verified_at", "stale_since"},
    "DECISION": {"decision_status", "effective_to"},
    "INCIDENT": {"incident_status", "resolved_at"},
    "RELATION": {"status", "valid_to"},
    "PROMOTION": {"promotion_status", "reviewed_at", "reviewed_by", "review_refs", "promoted_entity_id"},
    "ROOM": {"status"},
    "PROVENANCE": {"verification_status"},
}
# integrity field：调用方不得通过 changes 设置（Final Correction C1）
FORBIDDEN_CHANGES_FIELDS = {"entity_digest"}

# 生命周期迁移表（契约第 6 章生命周期迁移的受控子集）
STATUS_TRANSITIONS = {
    ("MEMORY", "status"): {
        "ACTIVE": {"SUPERSEDED", "DISPUTED", "ARCHIVED"},
        "DISPUTED": {"ACTIVE", "SUPERSEDED"},
        "SUPERSEDED": {"ARCHIVED"},
    },
    ("MEMORY", "freshness_status"): {
        "FRESH": {"STALE", "NEEDS_REVERIFY"},
        "STALE": {"FRESH"},
        "NEEDS_REVERIFY": {"FRESH", "STALE"},
        "UNKNOWN": {"FRESH"},
    },
    ("DECISION", "decision_status"): {
        "PROPOSED": {"ACCEPTED", "REJECTED"},
        "ACCEPTED": {"ACTIVE"},
        "ACTIVE": {"DEPRECATED", "SUPERSEDED", "REVOKED"},
        "DEPRECATED": {"SUPERSEDED"},
        "SUPERSEDED": {"REVOKED"},
    },
    ("INCIDENT", "incident_status"): {
        "OPEN": {"MITIGATED", "RESOLVED"},
        "MITIGATED": {"RESOLVED"},
        "RESOLVED": {"CLOSED"},
    },
    ("RELATION", "status"): {
        "ACTIVE": {"SUSPENDED", "INVALIDATED"},
        "SUSPENDED": {"ACTIVE", "INVALIDATED"},
    },
    ("PROMOTION", "promotion_status"): {
        "CANDIDATE": {"UNDER_REVIEW"},
        "UNDER_REVIEW": {"APPROVED", "REJECTED"},
        "APPROVED": {"PROMOTED"},
        "PROMOTED": {"REVOKED"},
    },
    ("ROOM", "status"): {
        "ACTIVE": {"CLOSED", "ARCHIVED"},
        "CLOSED": {"ARCHIVED"},
    },
}

# 时间类 lifecycle 字段（允许 str 或 None）
_TIME_FIELDS = {"valid_to", "effective_to", "resolved_at", "last_verified_at", "stale_since", "reviewed_at"}


class EnvelopeError(ValueError):
    """事件信封 / payload 非法（写入前 REJECT）。"""


def check_event_id(event_id):
    if not isinstance(event_id, str) or not EVT_ID_RE.match(event_id):
        raise EnvelopeError("event_id 格式非法: %r" % (event_id,))


def check_entity_id(entity_type, entity_id):
    if entity_type not in ENTITY_TYPES:
        raise EnvelopeError("未知 entity_type: %r" % (entity_type,))
    prefix = ID_PREFIX_BY_TYPE[entity_type]
    if not (isinstance(entity_id, str) and entity_id.startswith(prefix) and ULID_RE.match(entity_id[len(prefix):])):
        raise EnvelopeError("entity_id %r 与 entity_type %r 前缀不匹配" % (entity_id, entity_type))


def validate_payload(event_type, payload):
    """校验事件 payload 结构（不涉及状态语义，状态语义由 CanonicalState.validate_payload 校验）。"""
    if event_type not in EVENT_TYPES:
        raise EnvelopeError("未知 event_type: %r" % (event_type,))
    if not isinstance(payload, dict):
        raise EnvelopeError("payload 必须为对象")
    if event_type == COMMITMENT_EVENT:
        validate_proof(payload)
        return
    if event_type == "ENTITY_CREATED":
        missing = {"entity_type", "entity_id", "entity"} - set(payload)
        if missing:
            raise EnvelopeError("ENTITY_CREATED payload 缺字段: %s" % sorted(missing))
        extra = set(payload) - {"entity_type", "entity_id", "entity"}
        if extra:
            raise EnvelopeError("ENTITY_CREATED payload 多余字段: %s" % sorted(extra))
        check_entity_id(payload["entity_type"], payload["entity_id"])
        entity = payload["entity"]
        if not isinstance(entity, dict) or not entity:
            raise EnvelopeError("ENTITY_CREATED entity 必须为非空对象")
        id_field = ID_FIELD_BY_TYPE[payload["entity_type"]]
        if entity.get(id_field) != payload["entity_id"]:
            raise EnvelopeError("entity.%s 与 payload.entity_id 不一致" % id_field)
    else:  # ENTITY_LIFECYCLE_UPDATED
        missing = {"entity_type", "entity_id", "changes"} - set(payload)
        if missing:
            raise EnvelopeError("ENTITY_LIFECYCLE_UPDATED payload 缺字段: %s" % sorted(missing))
        extra = set(payload) - {"entity_type", "entity_id", "changes"}
        if extra:
            raise EnvelopeError("ENTITY_LIFECYCLE_UPDATED payload 多余字段: %s" % sorted(extra))
        check_entity_id(payload["entity_type"], payload["entity_id"])
        changes = payload["changes"]
        if not isinstance(changes, dict) or not changes:
            raise EnvelopeError("changes 必须为非空对象")
        banned = set(changes) & FORBIDDEN_CHANGES_FIELDS
        if banned:
            raise EnvelopeError("changes 不得包含 integrity field: %s" % sorted(banned))
        wl = LIFECYCLE_WHITELIST[payload["entity_type"]]
        unknown = set(changes) - wl
        if unknown:
            raise EnvelopeError("changes 包含非 lifecycle 字段（substantive mutation 拒绝）: %s" % sorted(unknown))
        for field, value in changes.items():
            if field in _TIME_FIELDS:
                if value is not None and not isinstance(value, str):
                    raise EnvelopeError("changes.%s 必须为字符串或 null" % field)
            elif field == "reviewed_by":
                if not isinstance(value, str):
                    raise EnvelopeError("changes.reviewed_by 必须为字符串")
            elif field == "review_refs":
                if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
                    raise EnvelopeError("changes.review_refs 必须为字符串数组")
            elif field == "promoted_entity_id":
                if not isinstance(value, str):
                    raise EnvelopeError("changes.promoted_entity_id 必须为字符串")


def validate_transition(entity_type, field, old_value, new_value):
    """生命周期迁移校验：不合法迁移抛 EnvelopeError。"""
    key = (entity_type, field)
    table = STATUS_TRANSITIONS.get(key)
    if table is None:
        return  # 该字段无迁移表约束（如 PROVENANCE.verification_status 仅枚举/类型校验）
    if old_value not in table:
        raise EnvelopeError("生命周期迁移非法: %s.%s 当前值 %r 无已知迁移规则" % (entity_type, field, old_value))
    if new_value not in table[old_value]:
        raise EnvelopeError("生命周期迁移非法: %s.%s %r -> %r（不允许）" % (entity_type, field, old_value, new_value))


def build_envelope(event_id, event_type, sequence_number, payload, producer,
                   previous_event_digest, recorded_at, occurred_at=None, actor=None,
                   event_schema_version=EVENT_SCHEMA_VERSION):
    """构造信封（固定键序）；调用方随后补 event_digest。"""
    check_event_id(event_id)
    if event_type not in EVENT_TYPES:
        raise EnvelopeError("未知 event_type: %r" % (event_type,))
    if producer not in PRODUCERS:
        raise EnvelopeError("未知 producer: %r" % (producer,))
    if (not isinstance(sequence_number, int) or isinstance(sequence_number, bool)
            or not (SEQUENCE_MIN <= sequence_number <= RUNTIME_COUNTER_MAX)):
        raise EnvelopeError(
            "sequence_number 必须为 [%d, %d] 内整数" % (SEQUENCE_MIN, RUNTIME_COUNTER_MAX))
    validate_payload(event_type, payload)
    if previous_event_digest is not None and not (isinstance(previous_event_digest, str) and len(previous_event_digest) == 64):
        raise EnvelopeError("previous_event_digest 必须为 64 hex 或 null")
    if occurred_at is not None and not isinstance(occurred_at, str):
        raise EnvelopeError("occurred_at 必须为字符串")
    if actor is not None and not isinstance(actor, str):
        raise EnvelopeError("actor 必须为字符串")
    env = {
        "event_id": event_id,
        "event_type": event_type,
        "event_schema_version": event_schema_version,
        "sequence_number": sequence_number,
        "recorded_at": recorded_at,
        "producer": producer,
    }
    if occurred_at is not None:
        env["occurred_at"] = occurred_at
    if actor is not None:
        env["actor"] = actor
    env["payload"] = payload
    env["previous_event_digest"] = previous_event_digest
    return env


def compute_event_digest(env_without_digest):
    """event_digest = SHA-256( JCS( envelope 去除 event_digest 自身 ) )。"""
    return jcs_sha256_hex(env_without_digest)


def event_version(event_type):
    return COMMITMENT_EVENT_VERSION if event_type == COMMITMENT_EVENT else EVENT_SCHEMA_VERSION
