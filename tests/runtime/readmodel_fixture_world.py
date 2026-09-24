"""GOAL-EMH-2 Read Model Builder 共享 fixture 世界（§20-§23 测试世界 + §28 E2E）。

构造一个完整 canonical 世界（Journal + Checkpoint + bound SQLite Projection）：

- GLOBAL Room（GLOBAL/ALWAYS, default_detail_search=true）
- ACTIVE project Room（project:sandbox-alpha, default_detail_search=true）
- CLOSED project Room（project:sandbox-beta, default_detail_search=false,
  catalog_discoverable=true, summary_readable=true）

实体内容（README 约定，测试通过 world["ids"] 引用）：
- 历史链：MEM-A --SUPERSEDES(REL)--> MEM-B，MEM-B 后 STALE（§21）
- 决策链：DEC-A --SUPERSEDES(REL)--> DEC-B（§21）
- 争议对：MEM-X CONTRADICTS MEM-Y，不同 Provenance（§22）
- 敏感变体：MEM-SECRET（命中高风险 secret pattern -> BLOCK）、
  MEM-CONF（CONFIDENTIAL -> REDACT）、MEM-KW（仅关键词 -> flagged, EMITTED）
- 当前候选：MEM-C（ACTIVE room）、MEM-G（GLOBAL room）
- CLOSED Room 内：MEM-CL（catalog/summary 可发现，Detail 排除默认 scope）
- 其他：INCIDENT（RESOLVED）、PROMOTION（CANDIDATE）、RELATION（DERIVED_FROM）、
  7 个 Provenance（不同 source_type / authority_level / room_scope）

API：
- build_world(root) -> World dict（Journal + 事件 + Checkpoint + bound Projection）
- projection_state(proj) / journal_hashes(root) / tree_hashes(path)：不变性比较快照
"""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.sqlite_projection import SQLiteProjection

T0 = "2026-01-01T00:00:00+08:00"  # 固定 created_at（世界时间轴）

WORKSPACE = Path(__file__).resolve().parents[2]
GITHUB_READMODEL_DIR = WORKSPACE / "github-readmodel"
PROJECTION_DB_PREFIX = "canonical_projection.sqlite3"


# ---------------------------------------------------------------------------
# 实体构造（字段与冻结 schema/v0.1/*.schema.json 逐一对齐）
# ---------------------------------------------------------------------------

def make_room(room_id, room_type, title, status, *, project_id=None, closed_at=None,
              default_detail_search, catalog_discoverable=True, summary_readable=True,
              sensitivity="PUBLIC", authority_scope="ROOM", description="test room"):
    return {
        "room_id": room_id,
        "room_type": room_type,
        "title": title,
        "status": status,
        "project_id": project_id,
        "parent_room_id": None,
        "description": description,
        "created_at": T0,
        "closed_at": closed_at,
        "archived_at": None,
        "default_detail_search": default_detail_search,
        "catalog_discoverable": catalog_discoverable,
        "summary_readable": summary_readable,
        "sensitivity_class": sensitivity,
        "authority_scope": authority_scope,
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_provenance(provenance_id, source_type, source_ref, *, authority_level,
                    claim_domain, verification_status, room_scope,
                    source_revision=None, source_timestamp=None, captured_at=T0):
    return {
        "provenance_id": provenance_id,
        "source_type": source_type,
        "source_ref": source_ref,
        "source_locator": None,
        "source_revision": source_revision,
        "source_timestamp": source_timestamp,
        "captured_at": captured_at,
        "authority_level": authority_level,
        "claim_domain": claim_domain,
        "verification_status": verification_status,
        "content_hash": None,
        "room_scope": room_scope,
        "notes": None,
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_memory(memory_id, room_id, claim, *, status="ACTIVE", freshness="FRESH",
                provenance_refs, topics=("test",), confidence="HIGH",
                authority_scope="ROOM", sensitivity="PUBLIC", memory_type="FACT",
                valid_from="2026-01-01", valid_to=None, observed_at="2026-01-01",
                summary=None, stale_since=None, promotion_state="LOCAL",
                created_at=T0, last_verified_at=None):
    return {
        "memory_id": memory_id,
        "room_id": room_id,
        "memory_type": memory_type,
        "claim": claim,
        "summary": summary,
        "topics": list(topics),
        "status": status,
        "freshness_status": freshness,
        "confidence": confidence,
        "authority_scope": authority_scope,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "observed_at": observed_at,
        "created_at": created_at,
        "last_verified_at": last_verified_at,
        "stale_since": stale_since,
        "derived_from": [],
        "related_entities": [],
        "provenance_refs": list(provenance_refs),
        "promotion_state": promotion_state,
        "sensitivity_class": sensitivity,
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_decision(decision_id, room_id, title, decision, *, decision_status,
                  evidence_refs, provenance_refs, effective_from, effective_to=None,
                  decided_at=T0, authority="USER:test", rationale="fixture rationale"):
    return {
        "decision_id": decision_id,
        "room_id": room_id,
        "title": title,
        "decision": decision,
        "decision_status": decision_status,
        "rationale": rationale,
        "alternatives_considered": [],
        "trigger_refs": [],
        "evidence_refs": list(evidence_refs),
        "effective_from": effective_from,
        "effective_to": effective_to,
        "decided_at": decided_at,
        "reviewed_at": None,
        "authority": authority,
        "provenance_refs": list(provenance_refs),
        "related_memories": [],
        "related_incidents": [],
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_incident(incident_id, room_id, title, description, *, severity, status,
                  started_at, detected_at, evidence_refs, provenance_refs,
                  resolved_at=None, root_cause=None):
    return {
        "incident_id": incident_id,
        "room_id": room_id,
        "title": title,
        "description": description,
        "severity": severity,
        "started_at": started_at,
        "detected_at": detected_at,
        "resolved_at": resolved_at,
        "status": status,
        "symptoms": ["fixture symptom"],
        "impact": None,
        "root_cause": root_cause,
        "evidence_refs": list(evidence_refs),
        "triggered_decisions": [],
        "related_memories": [],
        "provenance_refs": list(provenance_refs),
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_relation(relation_id, from_entity_type, from_entity_id, relation_type,
                  to_entity_type, to_entity_id, provenance_refs, *,
                  status="ACTIVE", valid_from=None, valid_to=None, created_at=T0):
    return {
        "relation_id": relation_id,
        "from_entity_type": from_entity_type,
        "from_entity_id": from_entity_id,
        "relation_type": relation_type,
        "to_entity_type": to_entity_type,
        "to_entity_id": to_entity_id,
        "status": status,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "provenance_refs": list(provenance_refs),
        "created_at": created_at,
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


def make_promotion(promotion_id, source_room_id, source_entity_refs, candidate_claim,
                   reason, target_room_id, provenance_refs, *, status="CANDIDATE"):
    return {
        "promotion_id": promotion_id,
        "source_room_id": source_room_id,
        "source_entity_refs": list(source_entity_refs),
        "candidate_claim": candidate_claim,
        "reason": reason,
        "cross_project_evidence": None,
        "status": status,
        "reviewed_by": None,
        "reviewed_at": None,
        "review_refs": [],
        "target_room_id": target_room_id,
        "promoted_entity_id": None,
        "provenance_refs": list(provenance_refs),
        "schema_version": "0.1",
        "extensions": {"fixture_note": "deterministic fixture extension slot"},
    }


ENTITY_ID_FIELD = {
    "ROOM": "room_id", "MEMORY": "memory_id", "DECISION": "decision_id",
    "INCIDENT": "incident_id", "RELATION": "relation_id",
    "PROVENANCE": "provenance_id", "PROMOTION": "promotion_id",
}


# ---------------------------------------------------------------------------
# 世界构建
# ---------------------------------------------------------------------------

def build_world(root, *, active_project_id="project:sandbox-alpha"):
    """构造完整世界：Journal 事件序列 -> Checkpoint -> bound SQLite Projection。

    返回 World dict：{root, data_dir, eng, events, checkpoint, proj, ids}。
    调用方负责 close eng / proj（测试 tearDown）。
    """
    root = Path(root)
    eng = JournalEngine(str(root))
    eng.open()
    events = []

    def append(event_type, entity_type, entity):
        ev = eng.append_event(
            event_id=new_event_id(), event_type=event_type, producer="INGESTOR",
            payload={"entity_type": entity_type,
                     "entity_id": entity[ENTITY_ID_FIELD[entity_type]],
                     "entity": entity})
        events.append(ev)
        return ev

    # ---- Rooms ------------------------------------------------------------
    room_global = make_room("ROOM-" + ulid(), "GLOBAL", "Global Memory Hub", "ALWAYS",
                            default_detail_search=True, authority_scope="GLOBAL",
                            description="EMH v0.1 global cross-project facts")
    room_active = make_room("ROOM-" + ulid(), "PROJECT", "Sandbox Alpha", "ACTIVE",
                            project_id=active_project_id,
                            default_detail_search=True,
                            description="sandbox-alpha 当前工作空间")
    room_closed = make_room("ROOM-" + ulid(), "PROJECT", "Sandbox Beta", "CLOSED",
                            project_id="project:sandbox-beta",
                            closed_at="2026-06-30T00:00:00+08:00",
                            default_detail_search=False, catalog_discoverable=True,
                            summary_readable=True,
                            description="sandbox-beta 已关闭冻结")

    # ---- Provenance ---------------------------------------------------------
    prov_gen = make_provenance("PROV-" + ulid(), "GIT_COMMIT",
                               "git:global-commit-abc123", authority_level="OPERATIONAL_PRIMARY",
                               claim_domain="RUNTIME", verification_status="VERIFIED",
                               room_scope="GLOBAL", source_revision="abc123")
    prov_a = make_provenance("PROV-" + ulid(), "GIT_FILE",
                             "git:file://docs/sandbox-alpha.md",
                             authority_level="OPERATIONAL_PRIMARY", claim_domain="SOURCE",
                             verification_status="VERIFIED", room_scope=room_active["room_id"])
    prov_b = make_provenance("PROV-" + ulid(), "AGENT_REPORT",
                             "agent://2026-02-01/sandbox-alpha-report",
                             authority_level="OPERATIONAL_SECONDARY",
                             claim_domain="INTERPRETATION", verification_status="VERIFIED",
                             room_scope=room_active["room_id"])
    prov_x = make_provenance("PROV-" + ulid(), "TEST_RESULT",
                             "test://run/2026-03-01/conflict-x",
                             authority_level="OPERATIONAL_PRIMARY", claim_domain="RUNTIME",
                             verification_status="VERIFIED", room_scope=room_active["room_id"])
    prov_y = make_provenance("PROV-" + ulid(), "USER_RULING",
                             "user-ruling://2026-03-15/conflict-y",
                             authority_level="AUTHORITATIVE_RULING", claim_domain="POLICY",
                             verification_status="VERIFIED", room_scope=room_active["room_id"])
    prov_cl = make_provenance("PROV-" + ulid(), "DOCUMENT",
                              "doc://sandbox-beta/close-log",
                              authority_level="DOCUMENTED_MEMORY", claim_domain="SOURCE",
                              verification_status="VERIFIED",
                              room_scope=room_closed["room_id"])
    prov_kw = make_provenance("PROV-" + ulid(), "POWERSHELL_FACT",
                              "ps://2026-01-15/token-rotation",
                              authority_level="OPERATIONAL_PRIMARY", claim_domain="RUNTIME",
                              verification_status="VERIFIED",
                              room_scope=room_active["room_id"])

    # ---- Memories（ACTIVE room：历史链 + 当前候选 + 争议对 + 敏感变体）---------
    mem_a = make_memory("MEM-" + ulid(), room_active["room_id"],
                        "Memory A: JSONL journal chosen initially for EMH v0.1",
                        status="SUPERSEDED", freshness="FRESH", provenance_refs=[prov_a["provenance_id"]],
                        valid_from="2026-01-01", valid_to="2026-02-15",
                        memory_type="FACT")
    mem_b = make_memory("MEM-" + ulid(), room_active["room_id"],
                        "Memory B: SQLite projection replaces raw JSONL replay",
                        status="ACTIVE", freshness="STALE", provenance_refs=[prov_b["provenance_id"]],
                        valid_from="2026-02-15", valid_to=None, stale_since="2026-04-01")
    mem_c = make_memory("MEM-" + ulid(), room_active["room_id"],
                        "Memory C: canonical state is the SQLite projection",
                        status="ACTIVE", freshness="FRESH", provenance_refs=[prov_a["provenance_id"]],
                        valid_from="2026-03-01", valid_to=None)
    mem_x = make_memory("MEM-" + ulid(), room_active["room_id"],
                        "Memory X: retry budget is 3",
                        status="ACTIVE", freshness="FRESH", provenance_refs=[prov_x["provenance_id"]],
                        valid_from="2026-03-01", valid_to=None)
    mem_y = make_memory("MEM-" + ulid(), room_active["room_id"],
                        "Memory Y: retry budget is 5",
                        status="ACTIVE", freshness="FRESH", provenance_refs=[prov_y["provenance_id"]],
                        valid_from="2026-03-10", valid_to=None)
    mem_secret = make_memory(
        "MEM-" + ulid(), room_active["room_id"],
        "credential material: api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5",
        status="ACTIVE", freshness="FRESH", provenance_refs=[prov_a["provenance_id"]])
    mem_conf = make_memory("MEM-" + ulid(), room_active["room_id"],
                           "internal pipeline details must stay private",
                           status="ACTIVE", freshness="FRESH",
                           provenance_refs=[prov_a["provenance_id"]],
                           sensitivity="CONFIDENTIAL")
    mem_kw = make_memory("MEM-" + ulid(), room_active["room_id"],
                         "token rotation policy applies quarterly per ops runbook",
                         status="ACTIVE", freshness="FRESH",
                         provenance_refs=[prov_kw["provenance_id"]])

    # ---- Memories（GLOBAL room / CLOSED room）-------------------------------
    mem_g = make_memory("MEM-" + ulid(), room_global["room_id"],
                        "Memory G: EMH v0.1 canonical schema is frozen",
                        status="ACTIVE", freshness="FRESH",
                        provenance_refs=[prov_gen["provenance_id"]],
                        authority_scope="GLOBAL", topics=["schema", "frozen"])
    mem_cl = make_memory("MEM-" + ulid(), room_closed["room_id"],
                         "Memory CL: sandbox-beta closed and frozen at 2026-06-30",
                         status="ACTIVE", freshness="FRESH",
                         provenance_refs=[prov_cl["provenance_id"]],
                         summary="Sandbox Beta closed; three-level approval frozen",
                         topics=["sandbox-beta", "closure"])

    # ---- Decisions -----------------------------------------------------------
    dec_a = make_decision("DEC-" + ulid(), room_active["room_id"],
                          "Decision A: adopt JSONL journal",
                          "Use append-only JSONL as canonical event store",
                          decision_status="SUPERSEDED", evidence_refs=[prov_a["provenance_id"]],
                          provenance_refs=[prov_a["provenance_id"]],
                          effective_from="2026-01-10", effective_to="2026-02-15")
    dec_b = make_decision("DEC-" + ulid(), room_active["room_id"],
                          "Decision B: adopt SQLite projection",
                          "Canonical state is deterministic SQLite projection of journal",
                          decision_status="ACTIVE",
                          evidence_refs=[prov_a["provenance_id"], prov_b["provenance_id"]],
                          provenance_refs=[prov_b["provenance_id"]],
                          effective_from="2026-02-15", effective_to=None)

    # ---- Incident / Promotion / Relations ------------------------------------
    inc_1 = make_incident("INC-" + ulid(), room_active["room_id"],
                          "Incident 1: WAL lock contention",
                          "single-writer lock held too long during heavy replay",
                          severity="MAJOR", status="RESOLVED",
                          started_at="2026-05-19T00:00:00+08:00",
                          detected_at="2026-05-19T01:00:00+08:00",
                          resolved_at="2026-05-20T00:00:00+08:00",
                          evidence_refs=[prov_b["provenance_id"]],
                          provenance_refs=[prov_b["provenance_id"]],
                          root_cause="writer lock contention on shared data dir")
    promo_1 = make_promotion("PROMO-" + ulid(), room_active["room_id"],
                             [mem_c["memory_id"]],
                             "SQLite projection pattern is reusable",
                             "observed and validated in sandbox-alpha",
                             room_global["room_id"], [prov_a["provenance_id"]])
    rel_sup_mem = make_relation("REL-" + ulid(), "MEMORY", mem_b["memory_id"], "SUPERSEDES",
                                "MEMORY", mem_a["memory_id"], [prov_b["provenance_id"]])
    rel_sup_dec = make_relation("REL-" + ulid(), "DECISION", dec_b["decision_id"], "SUPERSEDES",
                                "DECISION", dec_a["decision_id"], [prov_b["provenance_id"]])
    rel_con = make_relation("REL-" + ulid(), "MEMORY", mem_x["memory_id"], "CONTRADICTS",
                            "MEMORY", mem_y["memory_id"], [prov_x["provenance_id"]])
    rel_derived = make_relation("REL-" + ulid(), "MEMORY", mem_c["memory_id"], "DERIVED_FROM",
                                "MEMORY", mem_b["memory_id"], [prov_a["provenance_id"]])

    # ---- 写入 Journal（顺序固定：rooms -> provenance -> memories -> decisions
    #      -> incident -> promotion -> relations；builder 输出不依赖事件顺序）---
    for entity in (room_global, room_active, room_closed,
                   prov_gen, prov_a, prov_b, prov_x, prov_y, prov_cl, prov_kw,
                   mem_a, mem_b, mem_c, mem_x, mem_y, mem_secret, mem_conf, mem_kw,
                   mem_g, mem_cl, dec_a, dec_b, inc_1, promo_1,
                   rel_sup_mem, rel_sup_dec, rel_con, rel_derived):
        append("ENTITY_CREATED", type_name(entity), entity)

    checkpoint = eng.create_checkpoint()

    proj = SQLiteProjection(str(root))
    proj.create()
    for ev in events:
        proj.apply_event(ev)
    proj.bind_checkpoint(checkpoint)

    ids = {
        "global_room": room_global["room_id"],
        "active_room": room_active["room_id"],
        "closed_room": room_closed["room_id"],
        "mem_a": mem_a["memory_id"], "mem_b": mem_b["memory_id"],
        "mem_c": mem_c["memory_id"], "mem_x": mem_x["memory_id"],
        "mem_y": mem_y["memory_id"], "mem_secret": mem_secret["memory_id"],
        "mem_conf": mem_conf["memory_id"], "mem_kw": mem_kw["memory_id"],
        "mem_g": mem_g["memory_id"], "mem_cl": mem_cl["memory_id"],
        "dec_a": dec_a["decision_id"], "dec_b": dec_b["decision_id"],
        "inc_1": inc_1["incident_id"], "promo_1": promo_1["promotion_id"],
        "rel_sup_mem": rel_sup_mem["relation_id"],
        "rel_sup_dec": rel_sup_dec["relation_id"],
        "rel_con": rel_con["relation_id"], "rel_derived": rel_derived["relation_id"],
        "prov_gen": prov_gen["provenance_id"], "prov_a": prov_a["provenance_id"],
        "prov_b": prov_b["provenance_id"], "prov_x": prov_x["provenance_id"],
        "prov_y": prov_y["provenance_id"], "prov_cl": prov_cl["provenance_id"],
        "prov_kw": prov_kw["provenance_id"],
    }
    return {"root": root, "data_dir": root, "eng": eng, "events": events,
            "checkpoint": checkpoint, "proj": proj, "ids": ids}


def type_name(entity):
    """根据 ID 字段判断 entity_type（room_id 是 MEMORY/DECISION/INCIDENT 的
    共享字段，必须先匹配各类型专属 ID 字段，最后才是 ROOM）。"""
    for etype in ("MEMORY", "DECISION", "INCIDENT", "RELATION",
                  "PROVENANCE", "PROMOTION"):
        if ENTITY_ID_FIELD[etype] in entity:
            return etype
    if "room_id" in entity:
        return "ROOM"
    raise KeyError("无法识别实体类型: %r" % (entity.keys(),))


def projection_state(proj):
    """Projection 逻辑状态快照（build 前后比较；不比较 SQLite 二进制文件，
    WAL/SHM 辅助文件在只读访问下也可能出现，逻辑状态才是契约对象）。"""
    meta = proj.metadata()
    return {
        "entities": [(r["entity_id"], r["entity_type"], r["entity_digest"],
                      r["canonical_json"]) for r in proj.entities()],
        "state_digest": proj.state_digest(),
        "metadata": {k: meta[k] for k in ("last_applied_sequence", "last_event_digest",
                                          "source_canonical_revision",
                                          "source_checkpoint_digest")},
    }


def journal_hashes(root):
    """Journal 内容文件 sha256（events.jsonl / head / checkpoints/ 目录递归）。

    跳过 projection SQLite 文件与 writer.lock（Windows msvcrt.locking 锁定区域
    禁止其他句柄读取）。"""
    root = Path(root)
    hashes = {}
    for name in sorted(p.name for p in root.iterdir()):
        path = root / name
        if name.startswith(PROJECTION_DB_PREFIX) or name == "writer.lock":
            continue
        if path.is_file():
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif path.is_dir() and name == "checkpoints":
            for cp_name in sorted(p.name for p in path.iterdir() if p.is_file()):
                hashes["checkpoints/" + cp_name] = hashlib.sha256(
                    (path / cp_name).read_bytes()).hexdigest()
    return hashes


def tree_hashes(path):
    """目录树全量文件 sha256（递归、按相对路径排序）。"""
    path = Path(path)
    hashes = {}
    for p in sorted(path.rglob("*")):
        if p.is_file():
            hashes[str(p.relative_to(path)).replace("\\", "/")] = (
                hashlib.sha256(p.read_bytes()).hexdigest())
    return hashes
