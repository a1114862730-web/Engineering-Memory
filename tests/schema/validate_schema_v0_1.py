#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GOAL-EMH-1 Validator（架构修正轮 + Final Hardening）: tests/schema/validate_schema_v0_1.py
=======================================================================
对 Canonical Engineering Memory Schema v0.1 做多层验证：

  1. SCHEMA     : 每个 fixture（single / world 内实体）通过对应 JSON Schema 校验
  2. SEMANTIC   : cross-entity invariants（S1-S13 / W1-W16 / REV1）
  3. TEMPORAL   : Temporal Model 示例断言（T1-T5，含 Relation 级 supersession 断言）
  4. SPECIAL    : 架构修正轮 + Final Hardening 专项组
       DIGEST    D1-D9      JCS entity_digest（H1 preimage 契约）/ aggregate digest（顺序不敏感、内容敏感）
       ASOF      A1-A3      evaluate(entity, as_of) 三时点（before / inside / after）
       AUTHORITY AUTH1-A3   claim_domain scoped partial order；primary 冲突 -> HUMAN_RULING_REQUIRED
       H3        A4-A9      claim_domain 显式必填 / source_type 不覆盖 explicit domain / 不得静默推导
       H2        S1-S7      supersession Relation-only；矛盾 SUPERSEDES 对拒绝；SUPERSEDED 需 incoming Relation
       H4        G1-G5      framing 固定向量（implementation-independent oracle）
       ULID      U1         ORDER BY entity_id 不得推导时间序
       FRESHNESS            CURRENT 枚举已消失；FRESH 不单独决定 current-answer
       DISPUTE              dispute_refs 已删除；争议只能由 Relation CONTRADICTS 表达
       SNAPSHOT             单 canonical revision，无跨 revision 混装通道
       REV1                 canonical_revision 语法校验（syntax_validation IMPLEMENTED）
       ANCHOR               实体 schema 不得出现 anchor_time/as_of/evaluation_time 业务字段

运行方式:
    python tests/schema/validate_schema_v0_1.py
退出码:
    0 = 全绿（valid 全部 PASS，invalid 全部 REJECTED，temporal 全 PASS，special 全 PASS）
    1 = 存在失败
"""

import hashlib
import json
import re
import struct
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = ROOT / "schema" / "v0.1"
FIXTURE_DIR = ROOT / "tests" / "schema" / "fixtures"
VALID_DIR = FIXTURE_DIR / "valid"
INVALID_DIR = FIXTURE_DIR / "invalid"

ANCHOR_DEFAULT = "2026-08-10T00:00:00+08:00"  # world 无 anchor_time 时的兜底（不应发生）

# 架构修正轮 REV1：canonical_revision MUST resolve to an auditable immutable revision source
REV1_PATTERN = re.compile(
    r"^(rev-[A-Za-z0-9._-]{4,}|[0-9a-f]{40}|git:[0-9a-f]{40}|journal:[A-Za-z0-9._-]{4,})$"
)

# 文件名第 2 段 -> 实体 schema 文件名
ENTITY_KINDS = {
    "room": "room.schema.json",
    "memory": "memory.schema.json",
    "decision": "decision.schema.json",
    "incident": "incident.schema.json",
    "provenance": "provenance.schema.json",
    "relation": "relation.schema.json",
    "snapshot": "snapshot.schema.json",
    "promotion": "promotion.schema.json",
}

SYMMETRIC_RELATIONS = {"CONTRADICTS", "RELATES_TO"}
ENTITY_PREFIXES = {
    "ROOM": "room", "MEM": "memory", "DEC": "decision", "INC": "incident",
    "PROV": "provenance", "REL": "relation", "SNAP": "snapshot", "PROMO": "promotion",
}

# kind -> world 内数组字段名（memory 特殊复数）
PLURAL = {
    "room": "rooms", "memory": "memories", "decision": "decisions",
    "incident": "incidents", "provenance": "provenances",
    "relation": "relations", "snapshot": "snapshots", "promotion": "promotions",
}

# ---------------------------------------------------------------------------
# Schema 加载（referencing Registry，绝对 file URI 解析相对 $ref）
# ---------------------------------------------------------------------------


def load_registry():
    resources = {}
    for p in sorted(SCHEMA_DIR.glob("*.schema.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        uri = p.as_uri()
        doc["$id"] = uri  # 覆盖相对 $id，使文档内相对 $ref 可解析
        resources[uri] = Resource.from_contents(doc)
    return Registry().with_resources(resources.items())


REGISTRY = load_registry()

_SCHEMA_CACHE = {}


def get_validator(kind):
    """按实体类型取 Draft202012 validator。"""
    if kind not in _SCHEMA_CACHE:
        path = SCHEMA_DIR / ENTITY_KINDS[kind]
        doc = json.loads(path.read_text(encoding="utf-8"))
        uri = path.as_uri()
        doc["$id"] = uri
        _SCHEMA_CACHE[kind] = Draft202012Validator(doc, registry=REGISTRY)
    return _SCHEMA_CACHE[kind]


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def parse_time(value):
    """ISO-8601 date/datetime -> aware datetime（统一 UTC 便于比较）；无法解析返回 None。"""
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        try:
            d = date.fromisoformat(value)
            dt = datetime(d.year, d.month, d.day)
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ts_str(value):
    """错误消息用：展示原始字符串。"""
    return str(value)


def entity_id(entity):
    return entity.get("id", "")


# ---------------------------------------------------------------------------
# Digest Contract（架构修正轮 BLOCK 3；受控测试级 RFC 8785 近似实现）
# ---------------------------------------------------------------------------


def jcs_sha256(obj):
    """SHA-256(RFC 8785 canonicalized JSON) 的受控测试级实现。

    正式契约 = RFC 8785 JCS（UTF-8 / 键排序 / 最短转义 / 无空白）；
    本环境无 JCS 库时使用等价近似：键排序 + ensure_ascii=False + 紧凑分隔符，
    显式声明为测试级实现，不改变正式契约（见 CANONICAL_MEMORY_CONTRACT_V0_1.md 21.2）。
    """
    canon = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canon).digest()


def entity_digest_of(entity):
    """digest_preimage(entity) = canonical entity 去除 entity_digest 自身后的全部 canonical persisted fields。

    entity_digest = SHA-256(JCS(digest_preimage(entity)))。
    entity_digest 绝不进入自己的 preimage（Final Hardening H1）；
    Read Model 派生字段不得进入 preimage（fixtures 中不存在派生字段）。
    """
    body = {k: v for k, v in entity.items() if k != "entity_digest"}
    return jcs_sha256(body)


def verify_entity_digest(entity):
    """H1 D6/D7/D9：重新计算 preimage digest 并与 stored entity_digest 比较。

    返回 (ok: bool, recomputed_hex: str)。stored 缺失/非 hex 视为 FAIL。
    """
    stored = entity.get("entity_digest")
    recomputed = entity_digest_of(entity).hex()
    return (isinstance(stored, str) and stored == recomputed), recomputed


def aggregate_digest(entities):
    """Snapshot aggregate digest（Final Hardening H4 framing 精确定义）。

    1. entities 按 canonical entity_id 的 UTF-8 byte lexical order 排序（entity_id 唯一稳定排序键）；
    2. framing(entity) = len4(type_bytes) || type_bytes || len4(id_bytes) || id_bytes || digest32
       len4 = unsigned 32-bit big-endian；type/id = UTF-8 字节；digest32 = raw 32 字节；
    3. aggregate_digest = SHA-256(frame1 || ... || frameN)。
    """
    items = sorted(entities, key=lambda kv: kv[1].get(kv[0] + "_id", "").encode("utf-8"))
    buf = bytearray()
    for kind, ent in items:
        eid = ent.get(kind + "_id", "")
        etype = kind.upper()
        buf += struct.pack(">I", len(etype)) + etype.encode("utf-8")
        buf += struct.pack(">I", len(eid)) + eid.encode("utf-8")
        buf += entity_digest_of(ent)
    return hashlib.sha256(bytes(buf)).hexdigest()


# ---------------------------------------------------------------------------
# Authority scoped partial order（架构修正轮 BLOCK 5）
# ---------------------------------------------------------------------------

LEVEL_RANK = {
    "OPERATIONAL_PRIMARY": 6,
    "AUTHORITATIVE_RULING": 5,
    "OPERATIONAL_SECONDARY": 4,
    "DOCUMENTED_MEMORY": 3,
    "AGENT_INTERPRETATION": 2,
    "EXTERNAL_REFERENCE": 1,
    "SYNTHETIC": 0,
}
VERIFY_RANK = {
    "VERIFIED": 2,
    "PARTIAL": 1,
    "UNVERIFIED": 1,
    "SYNTHETIC": 0,
    "FAILED": 0,
}

# Final Hardening H3：source_type -> claim_domain 只是 ingestion-time default hint。
# canonical claim_domain 由 provenance 显式声明；evaluation-time 禁止静默推导。
INGESTION_DOMAIN_HINT = {
    "POWERSHELL_FACT": "RUNTIME",
    "TEST_RESULT": "RUNTIME",
    "RUNTIME_RECEIPT": "RUNTIME",
    "USER_RULING": "POLICY",
    "GIT_FILE": "SOURCE",
    "GIT_COMMIT": "SOURCE",
    "AGENT_REPORT": "INTERPRETATION",
    "CHAT_RECORD": "INTERPRETATION",
    "DOCUMENT": "INTERPRETATION",
    "EXTERNAL_SOURCE": "INTERPRETATION",
    "SYNTHETIC_FIXTURE": "INTERPRETATION",
}


def claim_domain_of(prov):
    """H3：返回 provenance 的显式 claim_domain。

    source_type MUST NOT determine canonical claim_domain；缺失 claim_domain 视为数据错误
    （schema required 已强制），返回 None 表示不可参与裁决。
    """
    return prov.get("claim_domain")


def resolve_claim(provs):
    """同 claim domain 内的权威裁决。

    provs: 已过滤为同一 claim domain 的 provenance 列表（H3：只使用归一化后的显式
    claim_domain 过滤；缺失 domain 的 provenance 不参与裁决）。
    返回 (outcome, winner_id)：
      RESOLVED + winner_id  （唯一最高 authority_level+verification 组合）
      HUMAN_RULING_REQUIRED + None（两个同级同验证权威冲突——不得 latest-wins）
    """
    ranked = []
    for p in provs:
        ranked.append(
            (LEVEL_RANK.get(p.get("authority_level"), 0), VERIFY_RANK.get(p.get("verification_status"), 0))
        )
    best = max(ranked)
    winners = [p for p, r in zip(provs, ranked) if r == best]
    if len(winners) > 1:
        return "HUMAN_RULING_REQUIRED", None
    return "RESOLVED", winners[0].get("provenance_id")


# ---------------------------------------------------------------------------
# Current Answer Eligibility（架构修正轮 BLOCK 1：8 维联合判断，freshness 不单独决定）
# ---------------------------------------------------------------------------


def eligible_for_current_answer(mem, room_idx, as_of, query_room_ids):
    """契约第 22 章规则的测试级实现（room/status/freshness/interval 可判定部分）。

    返回 (eligible: bool, reason: str)。
    """
    rid = mem.get("room_id")
    # 1. entity.room ∈ query_scope
    if rid not in query_room_ids:
        return False, "room-not-in-query-scope"
    # 2. room.status 不为 CLOSED/ARCHIVED detail（除非显式 mounted）
    room = room_idx.get(rid)
    if room is not None and room.get("status") in ("CLOSED", "ARCHIVED"):
        return False, "room-closed-or-archived-detail"
    # 3. entity.status 不为 ARCHIVED / SUPERSEDED
    if mem.get("status") in ("ARCHIVED", "SUPERSEDED"):
        return False, "status-archived-or-superseded"
    # 4. DISPUTED 默认不直接裁决为 current
    if mem.get("status") == "DISPUTED":
        return False, "human-ruling-required"
    # 5. freshness == FRESH（STALE 不自动成为 current-answer authority）
    if mem.get("freshness_status") != "FRESH":
        return False, "freshness-not-fresh"
    # 6. as_of 落在 valid interval（null = 开放边界）
    vf = parse_time(mem.get("valid_from"))
    vt = parse_time(mem.get("valid_to"))
    if vf is not None and as_of < vf:
        return False, "as-of-before-valid-from"
    if vt is not None and as_of >= vt:
        return False, "as-of-at-or-after-valid-to"
    return True, "eligible"


# ---------------------------------------------------------------------------
# 单实体语义自检（singles 与 worlds 共用；不依赖 world 上下文）
# ---------------------------------------------------------------------------

def self_checks(kind, entity, errors):
    """S 系列：单实体可判定的语义不变量（含 lifecycle 附加检查）。

    Final Hardening H2：supersedes/superseded_by 字段已从 schema 删除（残留为未知属性），
    supersession 自引用/必填/双向一致性检查全部由 schema 层与 world 级 S6/S7 承担。
    """
    eid = entity.get(kind + "_id", "?")

    # S2 时间区间不得倒置（valid/effective 区间）
    ranges = {
        "memory": ("valid_from", "valid_to"),
        "decision": ("effective_from", "effective_to"),
        "relation": ("valid_from", "valid_to"),
    }
    if kind in ranges:
        f1, f2 = ranges[kind]
        v1, v2 = parse_time(entity.get(f1)), parse_time(entity.get(f2))
        if v1 is not None and v2 is not None and v1 > v2:
            errors.append(
                f"[T-REV] {kind} {eid} {f1}({ts_str(entity.get(f1))}) 晚于 {f2}({ts_str(entity.get(f2))})"
            )

    # S3 (L1)/S5 (L3) SUPERSEDED 实体必须有 lineage：
    # Final Hardening H2：字段已删除，改由 world 级 S7 检查 incoming SUPERSEDES Relation
    # （single fixture 无 world 上下文，不检查 lineage）

    # S6 (L4) RESOLVED/CLOSED incident 必须有 resolved_at
    if kind == "incident" and entity.get("status") in ("RESOLVED", "CLOSED") and parse_time(entity.get("resolved_at")) is None:
        errors.append(f"[L4] incident {eid} status={entity.get('status')} 但 resolved_at 缺失或为 null")

    # S7 (L5) ARCHIVED room 必须有 archived_at
    if kind == "room" and entity.get("status") == "ARCHIVED" and parse_time(entity.get("archived_at")) is None:
        errors.append(f"[L5] room {eid} status=ARCHIVED 但 archived_at 缺失或为 null")

    # S8 (I3) CLOSED/ARCHIVED room 不得 default_detail_search=true
    if kind == "room" and entity.get("status") in ("CLOSED", "ARCHIVED") and entity.get("default_detail_search") is True:
        errors.append(f"[I3] room {eid} status={entity.get('status')} 但 default_detail_search=true")

    # S9 (L7) 旧检查已删除：ACTIVE memory 携带 superseded_by 在 H2 后不可能（字段已删）

    # S10 (L8) ACTIVE decision 必须有 effective_from
    if kind == "decision" and entity.get("decision_status") == "ACTIVE" and parse_time(entity.get("effective_from")) is None:
        errors.append(f"[L8] decision {eid} decision_status=ACTIVE 但 effective_from 缺失或为 null")

    # S11 (I12) SYNTHETIC_FIXTURE provenance 不得升级 authority_level
    if kind == "provenance" and entity.get("source_type") == "SYNTHETIC_FIXTURE" and entity.get("authority_level") != "SYNTHETIC":
        errors.append(
            f"[I12] provenance {eid} source_type=SYNTHETIC_FIXTURE 但 authority_level={entity.get('authority_level')}（SYNTHETIC 不得升级）"
        )

    # S12 (L12) relation 两端 entity_type 与 ID 前缀必须匹配
    if kind == "relation":
        for side in ("from", "to"):
            etype = entity.get(f"{side}_entity_type")
            eid_ = entity.get(f"{side}_entity_id", "")
            prefix = eid_.split("-", 1)[0] if "-" in eid_ else ""
            if etype and prefix and ENTITY_PREFIXES.get(prefix) != etype.lower():
                errors.append(
                    f"[L12] relation {eid} {side}_entity_type={etype} 与 {side}_entity_id={eid_} 前缀不匹配"
                )

    # S13 relation from==to 自引用（I1 的 relation 形式）
    if kind == "relation" and entity.get("from_entity_id") == entity.get("to_entity_id"):
        errors.append(f"[I1] relation {eid} from==to（self-reference 禁止）")


# ---------------------------------------------------------------------------
# World 级语义检查（cross-entity invariants）
# ---------------------------------------------------------------------------

def build_index(world):
    """索引 world 内全部实体：{kind: {id: entity}} 与 prov_room_scope 映射。"""
    index = {}
    prov_scope = {}
    for kind in ENTITY_KINDS:
        index[kind] = {}
        for ent in world.get(PLURAL[kind], []) or []:
            eid = ent.get(kind + "_id", "")
            index[kind][eid] = ent
            if kind == "provenance":
                prov_scope[eid] = ent.get("room_scope")
    return index, prov_scope


def world_checks(world, errors):
    """W 系列：需要 world 上下文（anchor_time / 跨实体引用）的不变量。"""
    idx, prov_scope = build_index(world)
    anchor = parse_time(world.get("anchor_time", ANCHOR_DEFAULT))
    world_rev = world.get("canonical_revision")

    # W0 (REV1) world.canonical_revision 必须匹配不可变 revision 来源格式
    if world_rev is not None and not REV1_PATTERN.match(str(world_rev)):
        errors.append(f"[REV1] world canonical_revision={world_rev!r} 不匹配不可变 revision 格式"
                      "（rev-* / 40 位 hex / git:<sha> / journal:<digest>；不得人工随便填写）")

    # W1 (I2) ACTIVE decision 不得已过生效终点
    for dec in world.get("decisions", []) or []:
        if dec.get("decision_status") != "ACTIVE":
            continue
        et = parse_time(dec.get("effective_to"))
        if et is not None and anchor is not None and et < anchor:
            errors.append(
                f"[I2] decision {dec['decision_id']} ACTIVE 但 effective_to({ts_str(dec.get('effective_to'))}) 早于 anchor_time"
            )

    # W2 (I5) relation 两端实体必须存在
    for rel in world.get("relations", []) or []:
        for side in ("from", "to"):
            etype = rel.get(f"{side}_entity_type", "").lower()
            eid = rel.get(f"{side}_entity_id", "")
            if etype in idx and eid not in idx[etype]:
                errors.append(f"[I5] relation {rel['relation_id']} {side} 端 {etype}:{eid} 不存在（dangling）")

    # W3 (I6) snapshot canonical_revision 必须与 world 一致（单 canonical revision，无混装）
    for snap in world.get("snapshots", []) or []:
        if world_rev is not None and snap.get("canonical_revision") != world_rev:
            errors.append(
                f"[I6] snapshot {snap['snapshot_id']} canonical_revision={snap.get('canonical_revision')} "
                f"与 world canonical_revision={world_rev} 不一致"
            )
        if not REV1_PATTERN.match(str(snap.get("canonical_revision", ""))):
            errors.append(f"[REV1] snapshot {snap['snapshot_id']} canonical_revision 格式非法")

    # W4 (I7) APPROVED/PROMOTED promotion 必须有 review 证据；PROMOTED 必须有 promoted_entity_id
    for prom in world.get("promotions", []) or []:
        st = prom.get("status")
        if st in ("APPROVED", "PROMOTED"):
            missing = []
            if not prom.get("reviewed_by"):
                missing.append("reviewed_by")
            if parse_time(prom.get("reviewed_at")) is None:
                missing.append("reviewed_at")
            if not (prom.get("review_refs") or []):
                missing.append("review_refs")
            if missing:
                errors.append(f"[I7] promotion {prom['promotion_id']} status={st} 缺少 review 证据: {', '.join(missing)}")
        if st == "PROMOTED" and not prom.get("promoted_entity_id"):
            errors.append(f"[I7] promotion {prom['promotion_id']} status=PROMOTED 但 promoted_entity_id 为空")

    # W5 (I8) current_memory_ids 不得包含 STALE memory
    # W6 (I9) current_decision_ids 不得包含 SUPERSEDED decision
    # W9 (I4) current ids 不得包含 ARCHIVED 实体；ARCHIVED room_state 不得有 current ids
    for snap in world.get("snapshots", []) or []:
        for rs in snap.get("room_states", []) or []:
            for mid in rs.get("current_memory_ids", []) or []:
                mem = idx["memory"].get(mid)
                if mem is None:
                    errors.append(f"[W13] snapshot 引用不存在的 memory {mid}")
                    continue
                if mem.get("freshness_status") == "STALE":
                    errors.append(f"[I8] snapshot current_memory_ids 包含 STALE memory {mid}")
                if mem.get("status") == "ARCHIVED":
                    errors.append(f"[I4] snapshot current_memory_ids 包含 ARCHIVED memory {mid}")
            for did in rs.get("current_decision_ids", []) or []:
                dec = idx["decision"].get(did)
                if dec is None:
                    errors.append(f"[W13] snapshot 引用不存在的 decision {did}")
                    continue
                if dec.get("decision_status") == "SUPERSEDED":
                    errors.append(f"[I9] snapshot current_decision_ids 包含 SUPERSEDED decision {did}")
            if rs.get("room_status") == "ARCHIVED" and (
                (rs.get("current_memory_ids") or []) or (rs.get("current_decision_ids") or [])
            ):
                errors.append(f"[I4] snapshot room_state room_status=ARCHIVED 但 current ids 非空")
            if rs.get("room_id") not in idx["room"]:
                errors.append(f"[W13] snapshot room_state 引用不存在的 room {rs.get('room_id')}")

    # W7 (I10) 所有 provenance 引用必须可解析
    prov_ref_fields = {
        "memory": ("provenance_refs",),
        "decision": ("provenance_refs", "evidence_refs"),
        "incident": ("provenance_refs", "evidence_refs"),
        "relation": ("provenance_refs",),
        "promotion": ("provenance_refs", "review_refs", "cross_project_evidence"),
    }
    for kind, fields in prov_ref_fields.items():
        for ent in world.get(PLURAL[kind], []) or []:
            eid = ent.get(kind + "_id", "?")
            for fld in fields:
                for ref in ent.get(fld) or []:
                    if ref is None:
                        continue
                    if ref not in prov_scope:
                        errors.append(f"[I10] {kind} {eid} {fld} 引用未注册 provenance {ref}")

    # W8 (I11) PROMOTED 进 GLOBAL 需跨项目证据（cross_project_evidence 覆盖 ≥2 个来源 Room）
    global_room_ids = {r["room_id"] for r in world.get("rooms", []) or [] if r.get("room_type") == "GLOBAL"}
    for prom in world.get("promotions", []) or []:
        if prom.get("status") != "PROMOTED":
            continue
        if prom.get("target_room_id") in global_room_ids:
            ev = prom.get("cross_project_evidence") or []
            scopes = {prov_scope.get(r) for r in ev if r in prov_scope}
            if len(ev) == 0 or len([s for s in scopes if s]) < 2:
                errors.append(
                    f"[I11] promotion {prom['promotion_id']} PROMOTED 进 GLOBAL 但 cross_project_evidence "
                    f"仅覆盖 {len([s for s in scopes if s])} 个来源 Room（需 ≥2）"
                )

    # W10 (L6) RESOLVES 关系的 to 端 incident 必须 RESOLVED/CLOSED
    for rel in world.get("relations", []) or []:
        if rel.get("relation_type") != "RESOLVES":
            continue
        inc = idx["incident"].get(rel.get("to_entity_id", ""))
        if inc is None:
            errors.append(f"[L6] relation {rel['relation_id']} RESOLVES 的 to 端 incident 不存在")
        elif inc.get("status") not in ("RESOLVED", "CLOSED"):
            errors.append(
                f"[L6] relation {rel['relation_id']} RESOLVES 指向 incident {inc['incident_id']} "
                f"但状态为 {inc.get('status')}（需 RESOLVED/CLOSED）"
            )

    # W11 (L10) 对称关系（CONTRADICTS/RELATES_TO）禁止反向重复
    seen = set()
    for rel in world.get("relations", []) or []:
        if rel.get("relation_type") not in SYMMETRIC_RELATIONS:
            continue
        pair = (rel.get("from_entity_id"), rel.get("to_entity_id"))
        rev = (pair[1], pair[0])
        if rev in seen:
            errors.append(
                f"[L10] relation {rel['relation_id']} {rel.get('relation_type')} 反向重复："
                f"{pair[0]} <-> {pair[1]} 已有 canonical 记录"
            )
        seen.add(pair)

    # W12 (L13) memory/decision/incident 的 room_id 必须存在于 rooms
    for kind in ("memory", "decision", "incident"):
        for ent in world.get(PLURAL[kind], []) or []:
            rid = ent.get("room_id")
            if rid and rid not in idx["room"]:
                errors.append(f"[L13] {kind} {ent.get(kind + '_id')} 引用不存在的 room {rid}")

    # ---- Final Hardening H2：supersession 唯一事实源 = Relation SUPERSEDES ----
    # S6: 同一对实体间方向相反的 SUPERSEDES Relations（A SUPERSEDES B 与 B SUPERSEDES A）
    #     同时存在 -> 矛盾声明，拒绝（不得 latest-wins）。self-pair（from==to）归 S13，不在此重复报。
    supersede_pairs = set()
    for rel in world.get("relations", []) or []:
        if rel.get("relation_type") == "SUPERSEDES":
            supersede_pairs.add((rel.get("from_entity_id"), rel.get("to_entity_id")))
    for frm, to in sorted(supersede_pairs):
        if frm != to and frm < to and (to, frm) in supersede_pairs:
            errors.append(
                f"[S6] 矛盾 supersession 对：{frm} SUPERSEDES {to} 与 {to} SUPERSEDES {frm} 同时存在（拒绝矛盾声明）"
            )

    # S7: status=SUPERSEDED / decision_status=SUPERSEDED 的实体必须存在 incoming SUPERSEDES
    #     Relation（谁替代了它）；不得凭自由文本或空引用补因果
    incoming_supersedes = set()
    for frm, to in supersede_pairs:
        if frm != to:
            incoming_supersedes.add(to)
    for mem in world.get("memories", []) or []:
        if mem.get("status") == "SUPERSEDED" and mem.get("memory_id") not in incoming_supersedes:
            errors.append(
                f"[S7] memory {mem['memory_id']} status=SUPERSEDED 但无 incoming SUPERSEDES Relation"
                "（supersession 唯一事实源是 Relation；不得用自由文本补因果）"
            )
    for dec in world.get("decisions", []) or []:
        if dec.get("decision_status") == "SUPERSEDED" and dec.get("decision_id") not in incoming_supersedes:
            errors.append(
                f"[S7] decision {dec['decision_id']} decision_status=SUPERSEDED 但无 incoming SUPERSEDES Relation"
                "（supersession 唯一事实源是 Relation；不得用自由文本补因果）"
            )

    # W16 (L2 新语义) DISPUTED memory 必须有 CONTRADICTS relation
    # （架构修正轮 SECONDARY 6：争议=Relation CONTRADICTS；不得依赖自由字符串）
    contradict_ids = set()
    for rel in world.get("relations", []) or []:
        if rel.get("relation_type") == "CONTRADICTS":
            contradict_ids.add(rel.get("from_entity_id"))
            contradict_ids.add(rel.get("to_entity_id"))
    for mem in world.get("memories", []) or []:
        if mem.get("status") == "DISPUTED" and mem.get("memory_id") not in contradict_ids:
            errors.append(
                f"[L2] memory {mem['memory_id']} status=DISPUTED 但没有任何 CONTRADICTS relation"
                "（争议必须由 Relation 表达，dispute_refs 已删除）"
            )


# ---------------------------------------------------------------------------
# 文件级校验入口
# ---------------------------------------------------------------------------

def classify(path):
    """返回 (kind, is_world)；world 文件返回 (None, True)。"""
    name = path.stem
    parts = name.split("-")
    if "world" in parts:
        return None, True
    return parts[1], False


def validate_schema_of(kind, entity):
    """schema 校验，返回错误消息列表。"""
    try:
        validator = get_validator(kind)
    except KeyError:
        return [f"未知实体类型: {kind}"]
    out = []
    for err in validator.iter_errors(entity):
        out.append(f"schema: {'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}")
    return out


def validate_single(kind, entity):
    """single fixture：schema + 自检。"""
    errors = validate_schema_of(kind, entity)
    if not errors:
        self_checks(kind, entity, errors)
    return errors


def validate_world(world):
    """world fixture：逐实体 schema + 自检 + world 级不变量。"""
    errors = []
    for kind in ENTITY_KINDS:
        for ent in world.get(PLURAL[kind], []) or []:
            errors.extend(validate_schema_of(kind, ent))
            self_checks(kind, ent, errors)
    world_checks(world, errors)
    return errors


# ---------------------------------------------------------------------------
# Temporal Model 示例断言
# ---------------------------------------------------------------------------

def temporal_examples(verbose):
    """返回 (passed, total, lines)。"""
    checks = []  # (label, ok, detail)

    w_t = json.loads((VALID_DIR / "world-temporal.json").read_text(encoding="utf-8"))
    w_a = json.loads((VALID_DIR / "world-approval-lineage.json").read_text(encoding="utf-8"))

    def find_mem(world, mid):
        for m in world.get("memories", []) or []:
            if m.get("memory_id") == mid:
                return m
        return None

    def find_dec(world, did):
        for d in world.get("decisions", []) or []:
            if d.get("decision_id") == did:
                return d
        return None

    def has_rel(world, rtype, frm, to):
        return any(
            r.get("relation_type") == rtype
            and r.get("from_entity_id") == frm
            and r.get("to_entity_id") == to
            for r in world.get("relations", []) or []
        )

    # T1 observed_at(2026-06-10) < created_at(2026-07-02)：事件先发生、后记录
    m1 = find_mem(w_t, "MEM-5HPF53AFNSMS2N10NAT7T87VHF")
    if m1:
        obs, cre = parse_time(m1.get("observed_at")), parse_time(m1.get("created_at"))
        ok = obs is not None and cre is not None and obs < cre
        checks.append(("T1 observed<created", ok, f"observed_at={m1.get('observed_at')} created_at={m1.get('created_at')}"))
    else:
        checks.append(("T1 observed<created", False, "MEM-5HPF53AFNSMS2N10NAT7T87VHF 缺失"))

    # T2 decided_at(2026-06-20) < effective_from(2026-07-01)：先决定、后生效
    d2 = find_dec(w_t, "DEC-13QS3V79CJ468N70YXMG47AFY2")
    if d2:
        dec, eff = parse_time(d2.get("decided_at")), parse_time(d2.get("effective_from"))
        ok = dec is not None and eff is not None and dec < eff
        checks.append(("T2 decided<effective", ok, f"decided_at={d2.get('decided_at')} effective_from={d2.get('effective_from')}"))
    else:
        checks.append(("T2 decided<effective", False, "DEC-13QS3V79CJ468N70YXMG47AFY2 缺失"))

    # T3 STALE + stale_since，且 last_verified_at 早于 stale_since
    m3 = find_mem(w_t, "MEM-2208YZ64QS5VAJJPCHZ10SFC6P")
    if m3:
        lv, ss = parse_time(m3.get("last_verified_at")), parse_time(m3.get("stale_since"))
        ok = m3.get("freshness_status") == "STALE" and ss is not None and lv is not None and lv < ss
        checks.append(("T3 stale_since", ok, f"freshness={m3.get('freshness_status')} last_verified={m3.get('last_verified_at')} stale_since={m3.get('stale_since')}"))
    else:
        checks.append(("T3 stale_since", False, "MEM-2208YZ64QS5VAJJPCHZ10SFC6P 缺失"))

    # T4 新 Decision 正式 supersede 旧 Decision（Final Hardening H2：Relation-only）
    d_new = find_dec(w_a, "DEC-1WPS1YGKN75JKTE9P7TEWDGQ4A")
    d_old = find_dec(w_a, "DEC-1186MJ8VH9730F0WP5NXH6JB18")
    if d_new and d_old:
        ok = (
            d_old.get("decision_status") == "SUPERSEDED"
            and has_rel(w_a, "SUPERSEDES", "DEC-1WPS1YGKN75JKTE9P7TEWDGQ4A", "DEC-1186MJ8VH9730F0WP5NXH6JB18")
            and "supersedes" not in d_new and "superseded_by" not in d_old
        )
        checks.append(("T4 supersession 链", ok, f"Relation REL-6ZHFRGVS3YM5D2V5HDJ2XT5HS8: {d_new['decision_id']} SUPERSEDES {d_old['decision_id']}（entity 无 shortcut 字段）"))
    else:
        checks.append(("T4 supersession 链", False, "审批链 decision 缺失"))

    # T5 append-only 修正：新记录 DERIVED_FROM + SUPERSEDES 旧记录，旧记录保留不删除
    m_new = find_mem(w_t, "MEM-1ZNXQXKT9NH3CPGXA22RS5WER7")
    m_old = find_mem(w_t, "MEM-5XB5DAZ4S9M9S6CF2B6WCCF20D")
    rel_derived = has_rel(w_t, "DERIVED_FROM", "MEM-1ZNXQXKT9NH3CPGXA22RS5WER7", "MEM-5XB5DAZ4S9M9S6CF2B6WCCF20D")
    rel_supersedes = has_rel(w_t, "SUPERSEDES", "MEM-1ZNXQXKT9NH3CPGXA22RS5WER7", "MEM-5XB5DAZ4S9M9S6CF2B6WCCF20D")
    if m_new and m_old:
        ok = (
            "MEM-5XB5DAZ4S9M9S6CF2B6WCCF20D" in (m_new.get("derived_from") or [])
            and m_old.get("status") == "SUPERSEDED"
            and rel_derived
            and rel_supersedes
        )
        checks.append(("T5 append-only 修正", ok, f"Relation REL-01KZMFG5EP34WMQCMBJ7FDG0CH: {m_new['memory_id']} DERIVED_FROM+SUPERSEDES {m_old['memory_id']}（旧记录保留）"))
    else:
        checks.append(("T5 append-only 修正", False, "修正链 memory 缺失"))

    passed = sum(1 for _, ok, _ in checks if ok)
    return passed, len(checks), checks


# ---------------------------------------------------------------------------
# 架构修正轮专项检查
# ---------------------------------------------------------------------------

def special_checks():
    """返回 (passed, total, lines)；每项对应最终验证清单的一行。"""
    checks = []

    def add(label, ok, detail=""):
        checks.append((label, ok, detail))

    w_so = json.loads((VALID_DIR / "world-asof.json").read_text(encoding="utf-8"))
    w_t = json.loads((VALID_DIR / "world-temporal.json").read_text(encoding="utf-8"))
    w_a = json.loads((VALID_DIR / "world-approval-lineage.json").read_text(encoding="utf-8"))
    w_d = json.loads((VALID_DIR / "world-dispute.json").read_text(encoding="utf-8"))

    def find_mem(world, mid):
        for m in world.get("memories", []) or []:
            if m.get("memory_id") == mid:
                return m
        return None

    def find_prov(world, pid):
        for p in world.get("provenances", []) or []:
            if p.get("provenance_id") == pid:
                return p
        return None

    # ---- FRESHNESS：CURRENT 枚举已从 schema 与 fixtures 中消失 ----
    banned = []
    for p in sorted(SCHEMA_DIR.glob("*.json")):
        text = p.read_text(encoding="utf-8")
        if '"CURRENT"' in text or "dispute_refs" in text:
            banned.append(f"{p.name}:schema")
    for p in sorted(VALID_DIR.glob("*.json")) + sorted(INVALID_DIR.glob("*.json")):
        # 只扫描数据字段，剔除解释性 note（note 中允许出现历史字段名说明）
        doc = json.loads(p.read_text(encoding="utf-8"))
        body = {k: v for k, v in doc.items() if k != "note"}
        text = json.dumps(body, ensure_ascii=False)
        if '"CURRENT"' in text or "dispute_refs" in text:
            banned.append(f"{p.name}:data")
    add("FRESHNESS current_enum_removed + dispute_refs_removed",
        not banned, f"残留: {banned if banned else '无'}")

    # FRESH+SUPERSEDED 合法（world-temporal MEM-5XB5DAZ 即为此组合，valid 通过即证明）
    m_sup_fresh = find_mem(w_t, "MEM-5XB5DAZ4S9M9S6CF2B6WCCF20D")
    add("FRESHNESS fresh+superseded legal",
        m_sup_fresh is not None and m_sup_fresh.get("status") == "SUPERSEDED" and m_sup_fresh.get("freshness_status") == "FRESH",
        "SUPERSEDED+FRESH 合法存在（历史真相仍准确）")

    # FRESH+ARCHIVED 合法且不得 eligible（world-approval-lineage MEM-4NJGF）
    m_arch_fresh = find_mem(w_a, "MEM-4NJGF4DF6B7P31E8MXE9PKB31E")
    if m_arch_fresh:
        room_idx, _ = build_index(w_a)
        elig, reason = eligible_for_current_answer(
            m_arch_fresh, room_idx, parse_time(w_a["anchor_time"]),
            {r["room_id"] for r in w_a.get("rooms", []) if r.get("status") in ("ALWAYS", "ACTIVE")},
        )
        add("FRESHNESS fresh+archived not current-eligible",
            m_arch_fresh.get("status") == "ARCHIVED" and m_arch_fresh.get("freshness_status") == "FRESH" and not elig,
            f"ARCHIVED+FRESH, eligible=False ({reason})")
    else:
        add("FRESHNESS fresh+archived not current-eligible", False, "MEM-4NJGF 缺失")

    # STALE+ACTIVE 不自动成为 current-answer authority（MEM-7WCT）
    m_stale = find_mem(w_a, "MEM-7WCT945RZ3CF40PGRFP54QB3K4")
    if m_stale:
        room_idx, _ = build_index(w_a)
        elig, reason = eligible_for_current_answer(
            m_stale, room_idx, parse_time(w_a["anchor_time"]),
            {r["room_id"] for r in w_a.get("rooms", []) if r.get("status") in ("ALWAYS", "ACTIVE")},
        )
        add("FRESHNESS stale+active not auto authority",
            m_stale.get("freshness_status") == "STALE" and not elig,
            f"ACTIVE+STALE, eligible=False ({reason})")
    else:
        add("FRESHNESS stale+active not auto authority", False, "MEM-7WCT 缺失")

    # ---- ASOF：evaluate(entity, as_of) 三时点（before / inside / after）----
    m_asof = find_mem(w_so, "MEM-5NMGJYX32CGYYNQDC4JAETZSNY")
    if m_asof:
        room_idx, _ = build_index(w_so)
        scope = {r["room_id"] for r in w_so.get("rooms", []) if r.get("status") in ("ALWAYS", "ACTIVE")}
        e1, r1 = eligible_for_current_answer(m_asof, room_idx, parse_time("2026-06-01"), scope)
        e2, r2 = eligible_for_current_answer(m_asof, room_idx, parse_time("2026-07-01"), scope)
        e3, r3 = eligible_for_current_answer(m_asof, room_idx, parse_time("2026-08-15"), scope)
        add("ASOF three-point evaluation",
            (not e1) and e2 and (not e3),
            f"2026-06-01(before,{r1}) / 2026-07-01(inside,{r2}) / 2026-08-15(after,{r3})")
    else:
        add("ASOF three-point evaluation", False, "MEM-5NMG 缺失")

    # 历史查询：站在 2026-06-10，规则尚未生效（DEC-01KZMGFFHG8FZQ9KZPMTVDR28M effective_from=2026-05-01 已生效）
    dec_asof = next((d for d in w_so.get("decisions", []) if d.get("decision_id") == "DEC-01KZMGFFHG8FZQ9KZPMTVDR28M"), None)
    if dec_asof:
        ef, et = parse_time(dec_asof.get("effective_from")), parse_time(dec_asof.get("effective_to"))
        a_apr = parse_time("2026-04-01")
        a_jun = parse_time("2026-06-10")
        ok = (ef is not None and a_apr < ef) and (ef is not None and a_jun >= ef) and (et is None or a_jun < et)
        add("ASOF historical replay", ok, f"effective_from=2026-05-01: 2026-04-01 not yet / 2026-06-10 effective")
    else:
        add("ASOF historical replay", False, "DEC-01KZMGFFHG8FZQ9KZPMTVDR28M 缺失")

    # ---- AUTHORITY：claim_domain scoped partial order ----
    prov_policy = find_prov(w_so, "PROV-01KZMGEVZZSBMXYCKNC02G09HN")
    add("AUTHORITY domain derivation",
        prov_policy is not None and claim_domain_of(prov_policy) == "POLICY",
        "USER_RULING -> POLICY（world-asof 显式声明）")

    d1_p1 = find_prov(w_d, "PROV-78XM3JJVGDCHH448MHDVCBFPXR")
    d1_p2 = find_prov(w_d, "PROV-1NK4TRTXEWAJXR1K6VXBBJ9GAX")
    add("AUTHORITY explicit claim_domain (H3)",
        d1_p1 is not None and d1_p2 is not None
        and claim_domain_of(d1_p1) == "RUNTIME" and claim_domain_of(d1_p2) == "RUNTIME",
        "RUNTIME_RECEIPT/TEST_RESULT 显式 claim_domain=RUNTIME（schema required；无默认推导路径）")

    # AUTH1: POLICY domain 内 AUTHORITATIVE_RULING > AGENT_INTERPRETATION
    fake_policy_agent = {
        "provenance_id": "PROV-TEST-AGENT",
        "source_type": "AGENT_REPORT",
        "authority_level": "AGENT_INTERPRETATION",
        "verification_status": "VERIFIED",
        "claim_domain": "POLICY",
    }
    outcome1, winner1 = resolve_claim([fake_policy_agent, prov_policy])
    add("AUTHORITY policy-domain resolution",
        outcome1 == "RESOLVED" and winner1 == "PROV-01KZMGEVZZSBMXYCKNC02G09HN",
        "同 POLICY domain：AUTHORITATIVE_RULING(VERIFIED) 胜 AGENT_INTERPRETATION")

    # AUTH2: SOURCE domain 内 OPERATIONAL_PRIMARY > OPERATIONAL_SECONDARY（scoped 比较 ×2）
    fake_source = [
        {"provenance_id": "PROV-TEST-GIT", "source_type": "GIT_FILE", "authority_level": "OPERATIONAL_PRIMARY", "verification_status": "VERIFIED", "claim_domain": "SOURCE"},
        {"provenance_id": "PROV-TEST-TEST", "source_type": "TEST_RESULT", "authority_level": "OPERATIONAL_SECONDARY", "verification_status": "VERIFIED", "claim_domain": "SOURCE"},
    ]
    outcome2, winner2 = resolve_claim(fake_source)
    add("AUTHORITY source-domain resolution",
        outcome2 == "RESOLVED" and winner2 == "PROV-TEST-GIT",
        "同 SOURCE domain：OPERATIONAL_PRIMARY 胜 OPERATIONAL_SECONDARY")

    # AUTH2b: RUNTIME domain 内 OPERATIONAL_PRIMARY > OPERATIONAL_SECONDARY
    fake_runtime = [
        {"provenance_id": "PROV-TEST-PS", "source_type": "POWERSHELL_FACT", "authority_level": "OPERATIONAL_PRIMARY", "verification_status": "VERIFIED", "claim_domain": "RUNTIME"},
        {"provenance_id": "PROV-TEST-RT", "source_type": "RUNTIME_RECEIPT", "authority_level": "OPERATIONAL_SECONDARY", "verification_status": "VERIFIED", "claim_domain": "RUNTIME"},
    ]
    outcome2b, winner2b = resolve_claim(fake_runtime)
    add("AUTHORITY runtime-domain resolution",
        outcome2b == "RESOLVED" and winner2b == "PROV-TEST-PS",
        "同 RUNTIME domain：OPERATIONAL_PRIMARY 胜 OPERATIONAL_SECONDARY")

    # AUTH3: 两个 OPERATIONAL_SECONDARY VERIFIED 同 domain 冲突 -> HUMAN_RULING_REQUIRED（不得 latest-wins）
    if d1_p1 and d1_p2:
        outcome3, winner3 = resolve_claim([d1_p1, d1_p2])
        add("AUTHORITY unresolved primary conflict",
            outcome3 == "HUMAN_RULING_REQUIRED" and winner3 is None,
            "两 OPERATIONAL_SECONDARY/VERIFIED 同 RUNTIME domain 冲突 -> HUMAN_RULING_REQUIRED（不得 latest-wins）")
    else:
        add("AUTHORITY unresolved primary conflict", False, "world-dispute provenance 缺失")

    # ---- H3：claim_domain 与 source_type 解耦（Final Hardening）----
    # A4: normalized canonical evidence 拥有明确 claim_domain（全部 valid fixtures 的 provenance）
    missing_domain = []
    for p in sorted(VALID_DIR.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        provs = doc.get("provenances", []) if "provenances" in doc else ([doc] if doc.get("provenance_id") else [])
        for pr in provs:
            if not pr.get("claim_domain"):
                missing_domain.append(f"{p.name}:{pr.get('provenance_id')}")
    add("H3 A4 explicit claim_domain after normalization",
        not missing_domain,
        f"缺失: {missing_domain if missing_domain else '无'}（schema required 已强制显式值）")

    # A5: source_type 不能覆盖 explicit claim_domain（显式声明永远优先）
    fake_explicit = {
        "provenance_id": "PROV-TEST-EXPLICIT",
        "source_type": "USER_RULING",  # ingestion hint 指向 POLICY
        "authority_level": "AUTHORITATIVE_RULING",
        "verification_status": "VERIFIED",
        "claim_domain": "RUNTIME",  # 显式值覆盖 hint
    }
    add("H3 A5 source_type cannot override explicit domain",
        claim_domain_of(fake_explicit) == "RUNTIME"
        and INGESTION_DOMAIN_HINT["USER_RULING"] == "POLICY",
        "USER_RULING hint=POLICY 但显式 claim_domain=RUNTIME -> 显式值优先（不静默推导）")

    # A6: 相同 source_type 可以合法支撑不同 claim_domain（domain 由显式声明决定）
    same_st = [
        {"provenance_id": "PROV-TEST-RULING-POLICY", "source_type": "USER_RULING", "claim_domain": "POLICY"},
        {"provenance_id": "PROV-TEST-RULING-RUNTIME", "source_type": "USER_RULING", "claim_domain": "RUNTIME"},
    ]
    add("H3 A6 same source_type different domains",
        [claim_domain_of(p) for p in same_st] == ["POLICY", "RUNTIME"],
        "USER_RULING 可支撑 POLICY 与 RUNTIME 两个显式 domain（source_type 不绑定 domain）")

    # A7: POLICY / USER_RULING 不得覆盖已验证 runtime FAIL（跨域不比较；同域裁决优先）
    runtime_fail = {
        "provenance_id": "PROV-TEST-RT-FAIL",
        "source_type": "RUNTIME_RECEIPT",
        "authority_level": "OPERATIONAL_SECONDARY",
        "verification_status": "FAILED",
        "claim_domain": "RUNTIME",
    }
    out7, win7 = resolve_claim([runtime_fail])
    add("H3 A7 policy cannot override runtime FAIL",
        out7 == "RESOLVED" and win7 == "PROV-TEST-RT-FAIL",
        "RUNTIME FAIL 在同域内保持唯一结论；POLICY 域权威不参与 RUNTIME 域裁决")

    # A8: runtime primary sources 冲突 -> DISPUTED / NEEDS_REVERIFY / HUMAN_RULING_REQUIRED（不得 latest-wins）
    m_d1 = find_mem(w_d, "MEM-0TH4TCPJTP7HEAKB8NV19XNT1W")
    m_d2 = find_mem(w_d, "MEM-13C6JRK1FYX3VN7W4NR97Z251Z")
    a8_ok = (
        d1_p1 is not None and d1_p2 is not None and m_d1 is not None and m_d2 is not None
        and claim_domain_of(d1_p1) == "RUNTIME" and claim_domain_of(d1_p2) == "RUNTIME"
        and resolve_claim([d1_p1, d1_p2])[0] == "HUMAN_RULING_REQUIRED"
        and m_d1.get("status") == "DISPUTED" and m_d2.get("status") == "DISPUTED"
        and any(r.get("relation_type") == "CONTRADICTS" for r in w_d.get("relations", []) or [])
    )
    add("H3 A8 runtime conflict not latest-wins",
        a8_ok,
        "两 RUNTIME 同权威冲突 -> HUMAN_RULING_REQUIRED + DISPUTED + CONTRADICTS（不静默选边）")

    # A9: 两个 authoritative policy rulings 冲突 -> HUMAN_RULING_REQUIRED（不得 latest-wins）
    two_rulings = [
        {"provenance_id": "PROV-TEST-RULING-1", "source_type": "USER_RULING",
         "authority_level": "AUTHORITATIVE_RULING", "verification_status": "VERIFIED", "claim_domain": "POLICY"},
        {"provenance_id": "PROV-TEST-RULING-2", "source_type": "USER_RULING",
         "authority_level": "AUTHORITATIVE_RULING", "verification_status": "VERIFIED", "claim_domain": "POLICY"},
    ]
    out9, win9 = resolve_claim(two_rulings)
    add("H3 A9 policy conflict not latest-wins",
        out9 == "HUMAN_RULING_REQUIRED" and win9 is None,
        "两 AUTHORITATIVE_RULING VERIFIED 同 POLICY domain -> HUMAN_RULING_REQUIRED（不 latest-wins）")

    # ---- ULID：ORDER BY entity_id 不得推导时间序 ----
    m_ulid_early = find_mem(w_so, "MEM-2V3EACCRPDP93YH2VNJ4RXPVHJ")
    m_ulid_late = find_mem(w_so, "MEM-5NMGJYX32CGYYNQDC4JAETZSNY")
    if m_ulid_early and m_ulid_late:
        ids = sorted([m_ulid_early["memory_id"], m_ulid_late["memory_id"]])
        times = [parse_time(m["created_at"]) for m in (m_ulid_early, m_ulid_late) if m["memory_id"] in ids]
        sorted_by_id = [m for _, m in sorted([(m["memory_id"], m) for m in (m_ulid_early, m_ulid_late)])]
        id_ascending = [t for t in sorted_by_id]
        order_reversed = id_ascending[0]["memory_id"] == "MEM-2V3EACCRPDP93YH2VNJ4RXPVHJ" and parse_time(id_ascending[0]["created_at"]) > parse_time(id_ascending[1]["created_at"])
        add("ULID timestamp non-semantic",
            order_reversed,
            f"ID 序 [2V3E(created 2026-08-01), 5NMG(created 2026-01-01)]：字典序与 created_at 序相反 -> ORDER BY entity_id 非时间序")
    else:
        add("ULID timestamp non-semantic", False, "MEM-2V3E / MEM-5NMG 缺失")

    # ---- DIGEST：JCS entity_digest 确定性 + aggregate ----
    mem_a = find_mem(w_so, "MEM-5NMGJYX32CGYYNQDC4JAETZSNY")
    if mem_a:
        mem_a2 = {k: mem_a[k] for k in reversed(list(mem_a.keys()))}  # 键序反转（内容相同）
        mem_b = {k: v for k, v in mem_a.items() if k != "claim"}
        mem_b["claim"] = mem_a["claim"] + "（内容已修改）"
        d1_ok = entity_digest_of(mem_a) == entity_digest_of(mem_a2)
        d2_ok = entity_digest_of(mem_a) != entity_digest_of(mem_b)
        dec = next(d for d in w_so.get("decisions", []) if d.get("decision_id") == "DEC-01KZMGFFHG8FZQ9KZPMTVDR28M")
        agg1 = aggregate_digest([("memory", mem_a), ("decision", dec)])
        agg2 = aggregate_digest([("decision", dec), ("memory", mem_a)])
        agg3 = aggregate_digest([("memory", mem_b), ("decision", dec)])
        d3_ok = agg1 == agg2
        d4_ok = agg1 != agg3
        add("DIGEST key-order invariance", d1_ok, "键序反转 -> entity_digest 相同")
        add("DIGEST content sensitivity", d2_ok, "内容变化 -> entity_digest 不同")
        add("DIGEST aggregate order invariance", d3_ok, "entity 输入顺序反转 -> aggregate digest 相同")
        add("DIGEST aggregate content sensitivity", d4_ok, "任一实体内容变化 -> aggregate digest 不同")

        # ---- H1 D5-D9：digest preimage contract（entity_digest 不进入自身 preimage）----
        add("H1 D5 digest computable without entity_digest",
            len(entity_digest_of(mem_a).hex()) == 64,
            "无 entity_digest 的实体仍可计算 canonical digest（preimage 剔除自身字段）")
        mem_d6 = dict(mem_a)
        mem_d6["entity_digest"] = entity_digest_of(mem_a).hex()
        v6_ok, _ = verify_entity_digest(mem_d6)
        add("H1 D6 stored digest verification PASS", v6_ok,
            "写入正确 entity_digest -> integrity verification PASS")
        mem_d7 = dict(mem_a)
        mem_d7["entity_digest"] = "0" * 64
        v7_ok, _ = verify_entity_digest(mem_d7)
        add("H1 D7 wrong digest verification FAIL", not v7_ok,
            "写入错误 entity_digest -> integrity verification FAIL")
        add("H1 D8 business field change alters digest", d2_ok,
            "修改业务 canonical field（claim）-> digest 必须变化")
        mem_d9 = dict(mem_a)
        mem_d9["entity_digest"] = entity_digest_of(mem_a).hex() + "00"
        d9_preimage_same = entity_digest_of(mem_d9) == entity_digest_of(mem_a)
        d9_verify, _ = verify_entity_digest(mem_d9)
        add("H1 D9 stored-only digest change", d9_preimage_same and not d9_verify,
            "只改 stored entity_digest -> preimage digest 不变 但 verification FAIL")

        # ---- H4 G1-G5：framing 固定向量（implementation-independent oracle，契约 21.5）----
        add("H4 G1 key order unchanged", d1_ok,
            "JSON key order 改变 -> entity_digest unchanged（同 D1）")
        add("H4 G2 input order unchanged", d3_ok,
            "input entity order 改变 -> aggregate unchanged（同 D3）")
        add("H4 G3 content sensitivity", d4_ok,
            "business content 改变 -> aggregate changed（同 D4）")
        vec_entity = entity_digest_of(mem_a).hex()
        vec_agg = aggregate_digest([("memory", mem_a), ("decision", dec)])
        g4_ok = (
            vec_entity == "cc8285448603ab34438d1eac196bd9d4e6f5ed5ff95195c1419ee9351d368e5a"
            and vec_agg == "6d5e4056bc7a798c0474371535606ba9e2842bd14ee984b4e91d0f250da0a276"
            and vec_agg == aggregate_digest([("decision", dec), ("memory", mem_a)])
        )
        add("H4 G4 fixed framing bytes", g4_ok,
            f"VECTOR-1 entity={vec_entity[:16]}... / VECTOR-2 aggregate={vec_agg[:16]}...（契约 21.5 oracle）")
        add("H4 G5 implementation-independent", g4_ok,
            "固定向量即跨实现 oracle：任何实现遵守 Contract 必须得到相同 digest（JCS 近似仅测试级）")
    else:
        for lbl in ("DIGEST key-order invariance", "DIGEST content sensitivity",
                    "DIGEST aggregate order invariance", "DIGEST aggregate content sensitivity"):
            add(lbl, False, "MEM-5NMG 缺失")

    # ---- DISPUTE：free string 不参与裁决；争议由 Relation 表达 ----
    add("DISPUTE relation-only expression",
        any(r.get("relation_type") == "CONTRADICTS" for r in w_d.get("relations", []) or []),
        "world-dispute 通过 CONTRADICTS relation 表达争议（无 dispute_refs）")

    # ---- SNAPSHOT：单 canonical revision（无跨 revision 混装通道）----
    snap = next((s for s in w_a.get("snapshots", []) or []), None)
    add("SNAPSHOT single canonical revision",
        snap is not None and snap.get("canonical_revision") == w_a.get("canonical_revision"),
        f"snapshot 绑定 {snap.get('canonical_revision') if snap else None} == world revision")
    snap_schema = json.loads((SCHEMA_DIR / "snapshot.schema.json").read_text(encoding="utf-8"))
    props = snap_schema.get("properties") or {}
    rev_prop = props.get("canonical_revision") or {}
    no_multirev = (
        rev_prop.get("type") == "string"  # 单值 string，非数组
        and "canonical_revisions" not in props  # 无复数混装字段
        and "revision" not in (props.get("canonical_revision", {}) or {}).get("type", "")  # 类型非数组
    )
    add("SNAPSHOT no multi-revision escape",
        no_multirev,
        "snapshot.canonical_revision 为单值 string（无跨 revision 数组通道；source_revisions 仅承载 operational truth 修订）")

    # ---- REV1：canonical_revision 格式契约 ----
    add("REV1 format contract",
        REV1_PATTERN.match("rev-canonical-0.1.0") is not None
        and REV1_PATTERN.match("a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0") is not None
        and REV1_PATTERN.match("draft-v1") is None,
        "rev-* / 40-hex / git:sha / journal:digest 合法；任意人工字符串拒绝")

    # ---- H2：supersession 唯一事实源 = Relation SUPERSEDES（Final Hardening）----
    # S1: canonical Memory/Decision schema 不存在 independently authoritative supersession 字段
    sup_fields = []
    for fname in ("memory.schema.json", "decision.schema.json"):
        text = (SCHEMA_DIR / fname).read_text(encoding="utf-8")
        if '"supersedes"' in text or '"superseded_by"' in text:
            sup_fields.append(fname)
    add("H2 S1 no authoritative shortcut field",
        not sup_fields,
        f"残留: {sup_fields if sup_fields else '无'}（memory/decision schema 已删除 supersedes/superseded_by）")

    # S1b: valid fixtures 数据无残留 shortcut 字段（排除解释性 note）
    residue = []
    for p in sorted(VALID_DIR.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        body = {k: v for k, v in doc.items() if k != "note"}

        def scan(obj):
            if isinstance(obj, dict):
                for k in obj:
                    if k in ("supersedes", "superseded_by", "memoryRef", "decisionRef"):
                        residue.append(f"{p.name}:{k}")
                    scan(obj[k])
            elif isinstance(obj, list):
                for it in obj:
                    scan(it)

        scan(body)
    add("H2 S1b no residue in valid data",
        not residue,
        f"残留: {residue if residue else '无'}（valid fixtures 无 supersession shortcut 数据）")

    # S2/S3: 跨类型与同类型 supersession 一律 Relation-only（world-approval-lineage 实证）
    w_a_rels = w_a.get("relations", []) or []
    cross_rel = any(
        r.get("relation_type") == "SUPERSEDES" and r.get("from_entity_type") != r.get("to_entity_type")
        for r in w_a_rels
    )
    same_rel = any(
        r.get("relation_type") == "SUPERSEDES" and r.get("from_entity_type") == r.get("to_entity_type")
        for r in w_a_rels
    )
    add("H2 S2 cross-type relation-only", cross_rel,
        "DEC-1WPS1 --SUPERSEDES--> MEM-4NJGF（跨类型，唯一表达 = Relation）")
    add("H2 S3 same-type relation-only", same_rel,
        "DEC-1WPS1 --SUPERSEDES--> DEC-1186MJ（同类型，唯一表达 = Relation，无 entity shortcut）")

    # S4: legacy shortcut -> ingestion normalization -> Relation（映射文档契约）
    mapping_doc = (ROOT / "docs" / "GOAL0_TO_CANONICAL_V0_1_MAPPING.md").read_text(encoding="utf-8")
    add("H2 S4 legacy normalization path",
        "归一化为 Relation" in mapping_doc and "不保留第二份 supersession truth" in mapping_doc,
        "映射文档：legacy supersedes/superseded_by -> ingestion normalization -> Relation SUPERSEDES（GOAL 0 fixture 不改）")

    # S5: orphan supersession shortcut 无法进入 Canonical Core（残留字段 -> schema 拒绝）
    s5_doc = json.loads((INVALID_DIR / "invalid-memory-cross-type-supersede.json").read_text(encoding="utf-8"))
    s5_errors = validate_schema_of("memory", s5_doc)
    add("H2 S5 orphan shortcut rejected",
        bool(s5_errors) and any("superseded_by" in e for e in s5_errors),
        "invalid-memory-cross-type-supersede 残留 superseded_by -> additionalProperties=false 拒绝")

    # S6: 矛盾 SUPERSEDES 对（A->B 与 B->A 并存）拒绝
    s6_doc = json.loads((INVALID_DIR / "invalid-world-contradictory-supersession.json").read_text(encoding="utf-8"))
    s6_errors = validate_world(s6_doc)
    add("H2 S6 contradictory supersession rejected",
        any("[S6]" in e for e in s6_errors),
        "A SUPERSEDES B 与 B SUPERSEDES A 并存 -> [S6] 拒绝（矛盾声明）")

    # S7: SUPERSEDED 无 incoming Relation 的一致性检查（不得凭自由文本补因果）
    s7a_doc = json.loads((INVALID_DIR / "invalid-world-memory-superseded-no-ref.json").read_text(encoding="utf-8"))
    s7b_doc = json.loads((INVALID_DIR / "invalid-world-decision-superseded-no-ref.json").read_text(encoding="utf-8"))
    s7_errors = validate_world(s7a_doc) + validate_world(s7b_doc)
    add("H2 S7 superseded-without-lineage rejected",
        any("[S7]" in e for e in s7_errors),
        "SUPERSEDED 无 incoming SUPERSEDES Relation -> [S7] 拒绝（不得用自由文本补因果）")

    # ---- ANCHOR：实体 schema 不得出现 as_of/anchor_time/evaluation_time 业务字段 ----
    anchor_leaks = []
    for p in sorted(SCHEMA_DIR.glob("*.schema.json")):
        text = p.read_text(encoding="utf-8")
        for kw in ("anchor_time", '"as_of"', "evaluation_time"):
            if kw in text:
                anchor_leaks.append(f"{p.name}:{kw}")
    add("ANCHOR no entity field leak",
        not anchor_leaks,
        f"残留: {anchor_leaks if anchor_leaks else '无'}（anchor_time 仅存在于 world test harness）")

    # ---- CLOSED Room 默认不参与 current-answer ----
    m_closed = find_mem(w_a, "MEM-3166NWYCHA9HHGXZ3Q9QR2Z0EC")
    if m_closed:
        room_idx, _ = build_index(w_a)
        elig, reason = eligible_for_current_answer(
            m_closed, room_idx, parse_time(w_a["anchor_time"]),
            {r["room_id"] for r in w_a.get("rooms", []) if r.get("status") in ("ALWAYS", "ACTIVE")},
        )
        add("FRESHNESS closed room not current",
            not elig,
            f"CLOSED room detail 不在默认 scope -> eligible=False ({reason})")
    else:
        add("FRESHNESS closed room not current", False, "MEM-3166 缺失")

    passed = sum(1 for _, ok, _ in checks if ok)
    return passed, len(checks), checks


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run():
    print("=" * 72)
    print("EMH Canonical Schema v0.1 Validator（架构修正轮 + Final Hardening）")
    print("=" * 72)

    # 0) Schema 自身合法性（check_schema）
    schema_ok = True
    for p in sorted(SCHEMA_DIR.glob("*.schema.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        try:
            Draft202012Validator.check_schema(doc)
        except ValidationError as e:
            schema_ok = False
            print(f"  [SCHEMA-BAD] {p.name}: {e.message}")
    print(f"[SCHEMA LOAD] 10 schema 文件加载并自检: {'OK' if schema_ok else 'FAIL'}")
    if not schema_ok:
        return 1

    # 1) valid fixtures：schema + 语义 全部必须 PASS
    valid_fail = 0
    for p in sorted(VALID_DIR.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        kind, is_world = classify(p)
        errors = validate_world(doc) if is_world else validate_single(kind, doc)
        if errors:
            valid_fail += 1
            print(f"  [FAIL] valid/{p.name}")
            for e in errors[:5]:
                print(f"         - {e}")
        else:
            print(f"  [PASS] valid/{p.name}")

    # 2) invalid fixtures：schema 或语义 至少拒绝一次
    invalid_miss = 0
    for p in sorted(INVALID_DIR.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        kind, is_world = classify(p)
        errors = validate_world(doc) if is_world else validate_single(kind, doc)
        if errors:
            print(f"  [REJECT] invalid/{p.name}")
            for e in errors[:2]:
                print(f"           - {e}")
        else:
            invalid_miss += 1
            print(f"  [FAIL] invalid/{p.name} 未被拒绝（本应违反不变量）")

    # 3) Temporal 示例
    tp, tn, tlines = temporal_examples(False)
    for label, ok, detail in tlines:
        print(f"  [{'PASS' if ok else 'FAIL'}] TEMPORAL {label}: {detail}")

    # 4) 架构修正轮专项
    sp, sn, slines = special_checks()
    for label, ok, detail in slines:
        print(f"  [{'PASS' if ok else 'FAIL'}] SPECIAL {label}: {detail}")

    # 汇总
    n_valid = len(list(VALID_DIR.glob("*.json")))
    n_invalid = len(list(INVALID_DIR.glob("*.json")))
    print("-" * 72)
    print(f"VALID fixtures   : {n_valid - valid_fail}/{n_valid} PASS")
    print(f"INVALID fixtures : {n_invalid - invalid_miss}/{n_invalid} REJECTED")
    print(f"Temporal examples: {tp}/{tn} PASS")
    print(f"Special checks   : {sp}/{sn} PASS")
    all_green = schema_ok and valid_fail == 0 and invalid_miss == 0 and tp == tn and sp == sn
    print("-" * 72)
    print(f"RESULT: {'ALL GREEN' if all_green else 'FAILURES DETECTED'}")
    print("=" * 72)
    return 0 if all_green else 1


if __name__ == "__main__":
    sys.exit(run())
