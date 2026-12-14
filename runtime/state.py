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
from bisect import bisect_right
from collections import namedtuple
from collections.abc import MutableMapping
import hashlib
import json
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


_SnapshotRow = namedtuple("_SnapshotRow", "kind start end frame summary search_text",
                          defaults=(None, None))


def _snapshot_summary(kind, key, entity):
    """Immutable lookup fields, only for exact matches to verified snapshot text."""
    if kind == "MEMORY":
        if entity.get("memory_id") != key:
            return None
        room = entity.get("room_id")
        category = entity.get("memory_type")
        status = entity.get("status")
        freshness = entity.get("freshness_status")
        if type(category) is not str or type(status) is not str or type(freshness) is not str:
            return None
    elif kind == "PROVENANCE":
        if entity.get("provenance_id") != key:
            return None
        room = entity.get("room_scope")
        category = status = freshness = None
    else:
        return None
    if type(room) is not str:
        return None
    refs = entity.get("provenance_refs")
    evidence = entity.get("evidence_refs")
    for name, value in (("provenance_refs", refs), ("evidence_refs", evidence)):
        if name in entity and (type(value) is not list or len(value) > 64
                               or any(type(v) is not str for v in value)):
            return None
    return (room, category, status, freshness,
            None if refs is None else tuple(refs),
            None if evidence is None else tuple(evidence))


def _snapshot_blocks(index):
    """Immutable runs of original H4 input, never intermediate hash results."""
    if sum(len(row.frame) for row in index.values()) > 32 << 20:
        return None
    keys = sorted(index)
    blocks = []
    for start in range(0, len(keys), 256):
        batch = tuple(keys[start:start + 256])
        blocks.append((batch, b"".join(index[k].frame for k in batch)))
    rooms = tuple(k for k, row in index.items() if row.kind == "ROOM")
    return tuple(blocks), rooms


class _SnapshotEntities(MutableMapping):
    """Per-engine view. Only untouched rows can use a previously proved H4 frame."""

    def __init__(self, raw, index, blocks=None):
        self._raw = raw
        self._rows = index.copy()
        self._blocks = blocks
        self._touched = set()
        self._texts = self._digests = self._frames = None

    @classmethod
    def from_projection(cls, rows, *, frames=None):
        if frames is not None:
            # These are exact verified SQL scalars, in H4 order. Never borrow
            # mutable row dictionaries or rebuild a frame from its own suffix.
            result = cls(None, {})
            rows = tuple(rows)  # The normal caller already passes a tuple.
            result._rows = {r["entity_id"]: r["entity_type"] for r in rows}
            result._texts = {r["entity_id"]: r["canonical_json"] for r in rows}
            result._frames = frames.copy()
            return result
        # Three private scalar columns keep the immutable inputs without
        # allocating a tracked object for every entity on each writer open.
        result = cls(None, {})
        kinds = result._rows
        texts = result._texts = {}
        digests = result._digests = {}
        for key, kind, _, _, digest, raw in rows:
            kinds[key] = kind
            texts[key] = raw
            digests[key] = digest
        return result

    def update_digest(self, digest):
        # Any mutable object once returned to a caller can change again. Keep
        # its key dirty for the lifetime of this engine, even during replay.
        if self._blocks is None or len(self._touched) > len(self._rows) // 8:
            for key in sorted(self._rows):
                digest.update(self.frame(key))
            return
        changes = sorted(self._touched)
        begin = 0
        for keys, data in self._blocks[0]:
            end = bisect_right(changes, keys[-1], begin)
            if begin == end:
                digest.update(data)
                continue
            # Also include new IDs falling between or before existing blocks.
            for key in sorted(set(keys).union(changes[begin:end])):
                if key in self._rows:
                    digest.update(self.frame(key))
            begin = end
        for key in changes[begin:]:
            if key in self._rows:
                digest.update(self.frame(key))

    def _touch(self, key):
        if self._texts is not None:
            self._texts.pop(key, None)
            if self._frames is not None:
                self._frames.pop(key, None)
            else:
                self._digests.pop(key, None)
        if self._blocks is not None:
            self._touched.add(key)
            if len(self._touched) > len(self._rows) // 8:
                # A full traversal should not retain a second full key set.
                self._blocks = None
                self._touched.clear()

    def __getitem__(self, key):
        value = self._rows[key]
        if isinstance(value, _SnapshotRow):
            # Decode the exact verified slice once. Once exposed, this mutable
            # object must be hashed independently on every final-state check.
            self._touch(key)
            value = tuple(json.loads(self._raw[value.start:value.end]))
            self._rows[key] = value
        elif isinstance(value, str):
            value = (value, json.loads(self._texts[key]))
            self._touch(key)
            self._rows[key] = value
        return value

    def __setitem__(self, key, value):
        kind, entity = value
        self._touch(key)
        self._rows[key] = kind, entity

    def __delitem__(self, key):
        del self._rows[key]
        self._touch(key)

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)

    def __contains__(self, key):
        return key in self._rows

    def by_type(self, kind):
        if kind == "ROOM" and self._blocks is not None and not self._touched:
            for key in self._blocks[1]:
                yield key, self[key][1]
            return
        for key, value in self._rows.items():
            if (value if isinstance(value, str) else value[0]) == kind:
                yield key, self[key][1]

    def matching_row(self, key, kind, raw):
        """Return the untouched verified row only for byte-identical SQL text."""
        row = self._rows.get(key)
        if not isinstance(row, _SnapshotRow) or row.kind != kind or not isinstance(raw, str):
            return None
        if kind == "MEMORY":
            prefix = '["MEMORY",'
        elif kind == "PROVENANCE":
            prefix = '["PROVENANCE",'
        else:
            prefix = '["' + kind + '",'
        start = row.start + len(prefix)
        if (row.end == start + len(raw) + 1 and self._raw[row.end - 1] == "]"
                and self._raw.startswith(prefix, row.start) and self._raw.startswith(raw, start)):
            return row
        return None

    def matching_digest(self, key, kind, raw):
        row = self.matching_row(key, kind, raw)
        return row.frame[-32:] if row is not None else None

    def frame(self, key):
        value = self._rows[key]
        if isinstance(value, _SnapshotRow):
            return value.frame
        if isinstance(value, str):
            if self._frames is not None:
                return self._frames[key]
            return entity_digest_frame(value, key, self._digests[key])
        kind, entity = value
        return entity_digest_frame(kind, key, entity_digest_of(entity))


def aggregate_digest_of(entities):
    """契约 21.3 H4 aggregate digest（模块级单一实现，供 CanonicalState 与
    SQLite Projection 共同调用，保证 state_digest 机械可核对）。

    entities: dict entity_id -> (entity_type, entity dict)。
    framing：entity_id UTF-8 byte lexical 排序 + len4 framing + digest32 raw；
    对 framing bytes 直接 SHA-256（不经 JCS 序列化）。
    """
    # UTF-8 lexical order matches Unicode scalar order. Stream H4 frames
    # into one hash instead of allocating two copies of the complete input.
    digest = hashlib.sha256()
    if isinstance(entities, _SnapshotEntities):
        entities.update_digest(digest)
        return digest.hexdigest()
    for entity_id in sorted(entities):
        entity_type, entity = entities[entity_id]
        digest.update(entity_digest_frame(entity_type, entity_id, entity_digest_of(entity)))
    return digest.hexdigest()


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
        if isinstance(self._entities, _SnapshotEntities):
            # Snapshot rows already carry verified frames. A second cache
            # would lose track of exposed objects and copy every untouched ID.
            self._replay_digests = None
            return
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

    def _by_type(self, kind):
        if isinstance(self._entities, _SnapshotEntities):
            return self._entities.by_type(kind)
        return ((key, entity) for key, (t, entity) in self._entities.items() if t == kind)

    def room_entities(self):
        """Return deep-copied ROOM entities without deep-copying non-ROOM state."""
        return {key: copy.deepcopy(entity) for key, entity in self._by_type("ROOM")}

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
        for _, existing in self._by_type("RELATION"):
            if existing.get("status") != "ACTIVE":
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

    def _restore_verified_projection(self, rows, *, frames=None):
        # Each writer owns its mapping. Only immutable strings and verified
        # bytes cross readers. Once decoded the writer rehashes its own object.
        self._entities = _SnapshotEntities.from_projection(rows, frames=frames)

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
            digest = hashlib.sha256()
            for key in sorted(cache):
                digest.update(cache[key])
            return digest.hexdigest()
        return aggregate_digest_of(self._entities)
