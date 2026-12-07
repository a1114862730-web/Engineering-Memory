"""受控测试 Canonical State Builder：事件流 → in-memory canonical state → H4 aggregate state_digest。

- ENTITY_CREATED: G1 full frozen schema validation -> runtime invariants -> digest 校验
  全过才入库；entity_digest 由 runtime 计算（调用方提供时验证，不得伪造）
- ENTITY_LIFECYCLE_UPDATED: 白名单 changes -> transition -> dry-run 应用 ->
  preimage 排除 entity_digest（H1）-> 确定性重算 -> FULL resulting schema validation
  -> 通过才接受（apply 与 dry-run 确定性一致，保证每个已接受事件后的 canonical
  entity 都满足冻结 schema）
- state_digest = 契约 21.3 H4 framing（entity_id UTF-8 byte lexical 排序）
- SNAPSHOT 不入事件流、不入 state_digest（checkpoint-bound read context 裁决）
"""
import copy
import hashlib
import struct

from .envelope import ID_FIELD_BY_TYPE, FORBIDDEN_CHANGES_FIELDS, LIFECYCLE_WHITELIST, validate_transition
from .jcs import jcs_sha256
from .schema_gate import SchemaGate

# 实体 digest：digest_preimage(entity) = entity 去除 entity_digest 自身（H1）
ENTITY_DIGEST_FIELD = "entity_digest"
SYMMETRIC_RELATION_TYPES = frozenset(("CONTRADICTS", "RELATES_TO"))


class StateError(ValueError):
    """状态语义非法（写入前 REJECT）。"""


class DuplicateEntityError(StateError):
    """重复创建同一实体。"""


def entity_digest_of(entity):
    """H1 digest：SHA-256( JCS( entity 去除 entity_digest 自身 ) )。"""
    preimage = {k: v for k, v in entity.items() if k != ENTITY_DIGEST_FIELD}
    return jcs_sha256(preimage)


def entity_digest_frame(entity_type, entity_id, raw_digest):
    """Canonical H4 leaf from an entity's independently computed H1 digest."""
    kind = entity_type.encode("utf-8")
    key = entity_id.encode("utf-8")
    return struct.pack(">I", len(kind)) + kind + struct.pack(">I", len(key)) + key + raw_digest


def aggregate_digest_of(entities):
    """契约 21.3 H4 aggregate digest（模块级单一实现，供 CanonicalState 与
    SQLite Projection 共同调用，保证 state_digest 机械可核对）。

    entities: dict entity_id -> (entity_type, entity dict)。
    framing：entity_id UTF-8 byte lexical 排序 + len4 framing + digest32 raw；
    对 framing bytes 直接 SHA-256（不经 JCS 序列化）。
    """
    items = sorted(entities.items(), key=lambda kv: kv[0].encode("utf-8"))
    buf = bytearray()
    for entity_id, (entity_type, entity) in items:
        buf += entity_digest_frame(entity_type, entity_id, entity_digest_of(entity))
    # H4：对 framing bytes 直接做 SHA-256（不经 JCS 序列化）
    return hashlib.sha256(bytes(buf)).hexdigest()


class CanonicalState:
    """in-memory canonical state：entity_id -> (entity_type, entity dict)。"""

    def __init__(self, schema_gate=None):
        self._entities = {}  # entity_id -> (entity_type, entity)
        # G1: full canonical schema gate（默认自建；engine 传入共享实例避免重复加载）
        self._schema_gate = schema_gate if schema_gate is not None else SchemaGate()
        # Engine-owned replay-only per-entity H4 framing cache: disabled by
        # default and explicitly cleared before JournalEngine.open() returns.
        self._replay_digests = None
        # Verified per-entity canonical JSON cache for private bulk restoration:
        # entity_id -> (entity_type, canonical_json_str, raw_digest_32, entity_ref).
        # Invalidated for any entity touched by restore_entity/_apply_create/_apply_update.
        self._canonical_json_by_id = {}

    def enable_replay_digest_cache(self):
        """Enable incremental per-entity digest tracking during local replay."""
        cache = {}
        for entity_id, (entity_type, entity) in self._entities.items():
            cache[entity_id] = entity_digest_frame(entity_type, entity_id, entity_digest_of(entity))
        self._replay_digests = cache

    def disable_replay_digest_cache(self):
        """Clear incremental digest cache so future aggregate_digest() recomputes."""
        self._replay_digests = None

    # ---- 查询 ----
    def has(self, entity_id):
        return entity_id in self._entities

    def get(self, entity_id):
        ent = self._entities.get(entity_id)
        return None if ent is None else copy.deepcopy(ent)

    def room_entities(self):
        """Return deep-copied ROOM entities without deep-copying non-ROOM state."""
        return {
            entity_id: copy.deepcopy(entity)
            for entity_id, (entity_type, entity) in self._entities.items()
            if entity_type == "ROOM"
        }

    def entity_ids(self):
        return list(self._entities)

    def entity_count(self):
        return len(self._entities)

    # ---- 校验（不修改）----
    def validate_payload(self, event_type, payload):
        if event_type == "STATE_COMMITMENT":
            from .state_commitment import verify_state
            verify_state(payload, self)
            return
        if event_type == "ENTITY_CREATED":
            self._validate_create(payload)
        else:
            self._validate_update(payload)

    def _validate_create(self, payload):
        entity_type = payload["entity_type"]
        entity_id = payload["entity_id"]
        entity = payload["entity"]
        # G1: full frozen schema validation（结构事实源 = schema/v0.1 文件）——
        # 在 runtime/event invariants 与 digest 校验之前（与任务书顺序一致）
        self._schema_gate.validate_entity(entity_type, entity)
        if entity_id in self._entities:
            raise DuplicateEntityError("实体已存在，禁止重复创建: %s" % entity_id)
        if entity_type == "RELATION":
            self._validate_relation_create(entity)
        stored = entity.get(ENTITY_DIGEST_FIELD)
        if stored is not None:
            if not isinstance(stored, str) or len(stored) != 64:
                raise StateError("entity_digest 必须为 64 hex 或 null")
            recomputed = entity_digest_of(entity).hex()
            if stored != recomputed:
                raise StateError("ENTITY_CREATED entity_digest 校验失败（内容被篡改）")

    def _validate_relation_create(self, relation):
        """冻结 relation world invariants 的 create-time 机械 gate。

        JournalEngine 在持有 single-writer lock 时调用本方法，因此端点检查与
        relation 冲突检查观察的是同一 canonical state；所有检查均发生在 append
        前。SUPERSEDES 的方向契约是 from=new -> to=old。这里不以 ULID、created_at
        或其他时间字段猜测新旧，只拒绝机械可证的反向矛盾声明。
        """
        relation_id = relation["relation_id"]
        from_id = relation["from_entity_id"]
        to_id = relation["to_entity_id"]

        for side in ("from", "to"):
            endpoint_id = relation[side + "_entity_id"]
            declared_type = relation[side + "_entity_type"]
            endpoint = self._entities.get(endpoint_id)
            if endpoint is None:
                raise StateError(
                    "[I5] relation %s %s 端 %s:%s 不存在（dangling）"
                    % (relation_id, side, declared_type, endpoint_id)
                )
            actual_type, _ = endpoint
            if actual_type != declared_type:
                raise StateError(
                    "[L12] relation %s %s 端声明类型 %s 与 canonical 实际类型 %s 不一致"
                    % (relation_id, side, declared_type, actual_type)
                )

        if from_id == to_id:
            raise StateError(
                "[I1] relation %s from==to（self-reference 禁止）" % relation_id
            )

        # 冻结 schema 允许保留 SUSPENDED/INVALIDATED 历史；冲突判定仅针对
        # 同时 ACTIVE 的 canonical relation。
        if relation["status"] != "ACTIVE":
            return

        relation_type = relation["relation_type"]
        for existing_type, existing in self._entities.values():
            if existing_type != "RELATION" or existing.get("status") != "ACTIVE":
                continue
            existing_relation_type = existing.get("relation_type")
            existing_from = existing.get("from_entity_id")
            existing_to = existing.get("to_entity_id")

            if (
                existing_relation_type == relation_type
                and existing_from == from_id
                and existing_to == to_id
            ):
                raise StateError(
                    "relation %s 与 active relation %s 重复: %s %s %s"
                    % (
                        relation_id,
                        existing.get("relation_id"),
                        from_id,
                        relation_type,
                        to_id,
                    )
                )

            is_reverse = existing_from == to_id and existing_to == from_id
            if (
                is_reverse
                and relation_type in SYMMETRIC_RELATION_TYPES
                and existing_relation_type == relation_type
            ):
                raise StateError(
                    "[L10] relation %s %s 反向重复；active canonical relation %s 已存在"
                    % (relation_id, relation_type, existing.get("relation_id"))
                )
            if (
                is_reverse
                and relation_type == "SUPERSEDES"
                and existing_relation_type == "SUPERSEDES"
            ):
                raise StateError(
                    "[S6] relation %s 违反 SUPERSEDES from=new -> to=old："
                    "与 active canonical relation %s 构成反向矛盾声明"
                    % (relation_id, existing.get("relation_id"))
                )

    def _validate_update(self, payload):
        entity_type = payload["entity_type"]
        entity_id = payload["entity_id"]
        changes = payload["changes"]
        entry = self._entities.get(entity_id)
        if entry is None:
            raise StateError("ENTITY_LIFECYCLE_UPDATED 目标实体不存在: %s" % entity_id)
        cur_type, cur_entity = entry
        if cur_type != entity_type:
            raise StateError("实体类型不一致: %s != %s" % (cur_type, entity_type))
        for field, new_value in changes.items():
            if field in FORBIDDEN_CHANGES_FIELDS:
                raise StateError("changes 不得包含 integrity field: %s" % field)
            if field not in LIFECYCLE_WHITELIST[entity_type]:
                raise StateError("changes 包含非 lifecycle 字段: %s" % field)
            old_value = cur_entity.get(field)
            validate_transition(entity_type, field, old_value, new_value)
        # G1: resulting-state validation——dry-run 应用 changes -> preimage 排除
        # entity_digest（H1）-> 确定性重算 digest -> FULL resulting schema validation；
        # 通过才允许接受（_apply_update 与 dry-run 确定性一致）
        entity = copy.deepcopy(cur_entity)
        for field, new_value in changes.items():
            entity[field] = new_value
        entity.pop(ENTITY_DIGEST_FIELD, None)
        entity[ENTITY_DIGEST_FIELD] = entity_digest_of(entity).hex()
        self._schema_gate.validate_entity(entity_type, entity)

    # ---- 持久化恢复（SQLite Projection 加载路径）----
    def restore_entity(self, entity_id, entity_type, entity, *, _already_cloned=False):
        """从已验证投影恢复实体到内存状态（不做校验；仅由 SQLite Projection
        open/rebuild 路径调用，数据已通过 schema gate 与 digest 验证）。"""
        cloned = entity if _already_cloned else copy.deepcopy(entity)
        self._entities[entity_id] = (entity_type, cloned)
        self._canonical_json_by_id.pop(entity_id, None)
        if self._replay_digests is not None:
            self._replay_digests[entity_id] = entity_digest_frame(entity_type, entity_id, entity_digest_of(cloned))

    def restore_bulk(self, items):
        """Engine-private bulk restore from already-verified, already-detached items.

        Each item is (entity_id, entity_type, detached_entity, canonical_json_str, raw_digest_32).
        """
        entities = self._entities
        cjson_map = self._canonical_json_by_id
        replay = self._replay_digests
        for entity_id, entity_type, entity, cjson_str, raw_digest in items:
            entities[entity_id] = (entity_type, entity)
            if cjson_str is not None and raw_digest is not None:
                cjson_map[entity_id] = (entity_type, cjson_str, raw_digest, entity)
            else:
                cjson_map.pop(entity_id, None)
            if replay is not None:
                rd = raw_digest if raw_digest is not None else entity_digest_of(entity)
                replay[entity_id] = entity_digest_frame(entity_type, entity_id, rd)

    # ---- 应用（假定已 validate_payload；供重放/append 后调用）----
    def apply_event(self, event_type, payload):
        if event_type == "STATE_COMMITMENT":
            return  # Proof record advances Journal identity, not domain state.
        if event_type == "ENTITY_CREATED":
            self._apply_create(payload)
        else:
            self._apply_update(payload)

    def _apply_create(self, payload):
        entity_type = payload["entity_type"]
        entity_id = payload["entity_id"]
        entity = copy.deepcopy(payload["entity"])
        raw_digest = None
        if entity.get(ENTITY_DIGEST_FIELD) is None:
            raw_digest = entity_digest_of(entity)
            entity[ENTITY_DIGEST_FIELD] = raw_digest.hex()  # runtime 计算 integrity field
        elif self._replay_digests is not None:
            raw_digest = entity_digest_of(entity)
        self._entities[entity_id] = (entity_type, entity)
        self._canonical_json_by_id.pop(entity_id, None)
        if self._replay_digests is not None:
            self._replay_digests[entity_id] = entity_digest_frame(entity_type, entity_id, raw_digest)

    def _apply_update(self, payload):
        entity_type = payload["entity_type"]
        entity_id = payload["entity_id"]
        changes = payload["changes"]
        _, cur = self._entities[entity_id]
        entity = copy.deepcopy(cur)
        for field, new_value in changes.items():
            entity[field] = copy.deepcopy(new_value)
        # C1: 移除旧 entity_digest → 确定性重算 → 持久化结果实体
        entity.pop(ENTITY_DIGEST_FIELD, None)
        raw_digest = entity_digest_of(entity)
        entity[ENTITY_DIGEST_FIELD] = raw_digest.hex()
        self._entities[entity_id] = (entity_type, entity)
        self._canonical_json_by_id.pop(entity_id, None)
        if self._replay_digests is not None:
            self._replay_digests[entity_id] = entity_digest_frame(entity_type, entity_id, raw_digest)

    # ---- H4 aggregate digest ----
    def aggregate_digest(self):
        """契约 21.3：entity_id UTF-8 byte lexical 排序 + len4 framing + digest32 raw
        （模块级 aggregate_digest_of 单一实现，与 SQLite Projection 机械一致）。"""
        cache = self._replay_digests
        if cache is not None and len(cache) == len(self._entities) and cache.keys() == self._entities.keys():
            # UTF-8 byte order matches Unicode scalar order for these validated IDs.
            ordered = (cache[key] for key in sorted(cache))
            return hashlib.sha256(b"".join(ordered)).hexdigest()
        return aggregate_digest_of(self._entities)
