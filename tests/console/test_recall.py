"""Recall / Context Pack 测试（任务卡 R1-R10）。

fixture 世界（project:sandbox-alpha）：
- MEM-A --SUPERSEDES--> MEM-B（MEM-B STALE，MEM-A SUPERSEDED）
- MEM-C / MEM-G（ACTIVE/FRESH；当前候选）
- MEM-X / MEM-Y（CONTRADICTS 争议对，均 ACTIVE）
- DEC-A --SUPERSEDES--> DEC-B（DEC-A SUPERSEDED）
- INC-RES（RESOLVED incident）
- MEM-CL（CLOSED sandbox-beta room 内）
- MEM-SECRET（secret pattern -> BLOCK）、MEM-CONF（CONFIDENTIAL）
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.contracts import CONTEXT_PACK_CONTRACT_VERSION  # noqa: E402
from console_runtime.projects import ProjectResolutionError  # noqa: E402
from console_runtime.recall import RecallError  # noqa: E402

from conftest import journal_snapshot  # noqa: E402

pytestmark = pytest.mark.usefixtures("world", "recall_engine")

QUERY = "sandbox alpha 当前上下文"


def _ids(items):
    return {str(i.get("entity_id") or i.get("memory_id") or i.get("decision_id"))
            for i in items}


# ---------------------------------------------------------------------------
# R1 project mapping
# ---------------------------------------------------------------------------
def test_R1_explicit_project_id(recall_engine, world):
    pack = recall_engine.recall({"query": QUERY, "project_id": "project:sandbox-alpha"})
    assert pack["project"]["project_id"] == "project:sandbox-alpha"
    assert pack["project"]["method"] == "explicit_project_id"


def test_R1_query_detection(recall_engine):
    pack = recall_engine.recall({"query": "sandbox alpha 的决策"})
    assert pack["project"]["project_id"] == "project:sandbox-alpha"
    assert pack["project"]["method"] == "query_alias"


def test_R1_ambiguous_query_rejected(recall_engine, monkeypatch):
    # sandbox-beta 不在产品机械别名白名单；monkeypatch 补入后
    # “sandbox 项目”同时命中 sandbox-alpha 与 sandbox-beta -> 禁止猜测
    import console_runtime.projects as proj_mod
    aliases = dict(proj_mod.PROJECT_QUERY_ALIASES)
    aliases["project:sandbox-beta"] = ("sandbox", "beta")
    monkeypatch.setattr(proj_mod, "PROJECT_QUERY_ALIASES", aliases)
    with pytest.raises(ProjectResolutionError):
        recall_engine.recall({"query": "sandbox 项目"})
    with pytest.raises((RecallError, ProjectResolutionError)):
        recall_engine.recall({"query": "sandbox 项目", "project_id": "project:unknown"})


def test_R1_unknown_project_rejected(recall_engine):
    with pytest.raises((RecallError, ProjectResolutionError)):
        recall_engine.recall({"query": QUERY, "project_id": "project:ghost"})


# ---------------------------------------------------------------------------
# R2 / R5 / R6 / R7：scoped current recall + 默认排除
# ---------------------------------------------------------------------------
def test_R2_scoped_current_recall(recall_engine, world):
    # 查询词命中当前候选（MEM-C/MEM-G/dec_b 均含 “canonical” 子串；
    # FTS AND 语义：查询必须是被命中 claim 的精确子串）
    pack = recall_engine.recall({
        "query": "canonical",
        "project_id": "project:sandbox-alpha"})
    included = (pack["included"]["memories"] + pack["included"]["decisions"]
                + pack["included"]["incidents"])
    incl_ids = _ids(included)
    room_ids = {r["room_id"] for r in pack["scope"]["rooms"]}
    # scope = GLOBAL + sandbox-alpha ACTIVE
    assert world["ids"]["global_room"] in room_ids
    assert world["ids"]["active_room"] in room_ids
    assert world["ids"]["closed_room"] not in room_ids
    # 每个 included 实体都属于 scope rooms
    for it in included:
        assert it["room_id"] in room_ids, "included 实体不得越出 scope rooms"
    # 当前候选（MEM-C / MEM-G）应 included
    assert world["ids"]["mem_c"] in incl_ids, "ACTIVE room FRESH memory 应 included"
    assert world["ids"]["mem_g"] in incl_ids, "GLOBAL FRESH memory 应 included"


def test_R5_closed_detail_excluded(recall_engine, world):
    pack = recall_engine.recall({"query": QUERY, "project_id": "project:sandbox-alpha"})
    all_incl = _ids(pack["included"]["memories"] + pack["included"]["decisions"]
                    + pack["included"]["incidents"] + pack["included"]["constraints"])
    assert world["ids"]["mem_cl"] not in all_incl, "CLOSED Room Detail 不得默认 included"
    # Closed != Invisible：closed room summary 必须可发现
    discoverable = {r["room_id"] for r in pack["scope"]["discoverable_closed_rooms"]}
    assert world["ids"]["closed_room"] in discoverable, \
        "CLOSED Room summary 必须可发现（Closed != Invisible）"
    assert not pack["excluded"]["closed_room"], \
        "scope 外 room detail 不应进入 FTS 候选（直接不可见）"


def test_R6_stale_default_excluded(recall_engine, world):
    # 查询词为 mem_b claim 的精确子串（FTS AND 语义）
    pack = recall_engine.recall({
        "query": "SQLite projection replaces raw JSONL replay",
        "project_id": "project:sandbox-alpha"})
    incl_ids = _ids(pack["included"]["memories"])
    assert world["ids"]["mem_b"] not in incl_ids, "STALE memory 默认不得 included"
    stale = _ids(pack["excluded"]["stale"])
    assert world["ids"]["mem_b"] in stale, "STALE 命中实体必须显式进入 excluded.stale"


def test_R7_superseded_default_excluded(recall_engine, world):
    # 查询词为 dec_a title 的精确子串（FTS AND 语义）
    pack = recall_engine.recall({
        "query": "adopt JSONL journal",
        "project_id": "project:sandbox-alpha"})
    incl_decisions = _ids(pack["included"]["decisions"])
    assert world["ids"]["dec_a"] not in incl_decisions, \
        "SUPERSEDED decision 默认不得 included"
    superseded = _ids(pack["excluded"]["superseded"])
    assert world["ids"]["dec_a"] in superseded
    # mem_a（SUPERSEDED，未命中本查询）至少不得泄漏进 included
    assert world["ids"]["mem_a"] not in _ids(pack["included"]["memories"])


# ---------------------------------------------------------------------------
# R3 / R4：history / why drilldown
# ---------------------------------------------------------------------------
def test_R3_history_recall_loads_deep(recall_engine, world):
    pack = recall_engine.recall({
        "query": QUERY, "project_id": "project:sandbox-alpha", "intent": "HISTORY"})
    hist_blocks = pack.get("historical") or {}
    hist = _ids((hist_blocks.get("stale") or []) + (hist_blocks.get("superseded") or []))
    # deep history 应包含 STALE/SUPERSEDED 链成员
    assert world["ids"]["mem_b"] in hist or world["ids"]["mem_a"] in hist \
        or world["ids"]["dec_a"] in hist, "HISTORY 应加载 stale/superseded 链"
    assert hist_blocks.get("relations"), "HISTORY 应带回链上 Relations"
    assert hist_blocks.get("provenance"), "HISTORY 应带回链上 Provenance"


def test_R4_why_drilldown_includes_provenance(recall_engine):
    pack = recall_engine.recall({
        "query": QUERY, "project_id": "project:sandbox-alpha", "intent": "WHY",
        "include_provenance": True})
    assert pack["intent"] == "WHY"
    assert len(pack["included"]["memories"]) + len(pack["included"]["decisions"]) > 0
    prov = pack.get("provenance") or []
    assert prov, "WHY drilldown 必须带回 provenance 摘要"
    for p in prov:
        assert "provenance_id" in p and "authority_level" in p
        assert "source_type" in p


# ---------------------------------------------------------------------------
# R8：DISPUTED 无自动 winner
# ---------------------------------------------------------------------------
def test_R8_disputed_no_auto_winner(recall_engine, world):
    # 查询词同时命中 MEM-X 与 MEM-Y（retry budget 争议对）
    pack = recall_engine.recall({
        "query": "retry budget",
        "project_id": "project:sandbox-alpha"})
    incl_ids = _ids(pack["included"]["memories"])
    x, y = world["ids"]["mem_x"], world["ids"]["mem_y"]
    assert x in incl_ids and y in incl_ids, \
        "争议对双方必须同时 included（不得由 recall 挑选 winner）"
    assert (x in incl_ids) == (y in incl_ids)
    assert "winner" not in pack, "Context Pack 不得包含自动 winner 判定"


# ---------------------------------------------------------------------------
# R9：recall 零 canonical 副作用
# ---------------------------------------------------------------------------
def test_R9_recall_no_canonical_write(recall_engine, world):
    before = journal_snapshot(world["data_dir"])
    for intent in ("CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION", "INCIDENT", "EVIDENCE"):
        recall_engine.recall({"query": QUERY, "project_id": "project:sandbox-alpha",
                              "intent": intent})
    after = journal_snapshot(world["data_dir"])
    assert before == after, "recall 全 intent 不得产生任何 canonical 写入"


# ---------------------------------------------------------------------------
# R10：deterministic Context Pack
# ---------------------------------------------------------------------------
def test_R10_deterministic_context_pack(recall_engine):
    def pack_once():
        p = recall_engine.recall({
            "query": QUERY, "project_id": "project:sandbox-alpha",
            "intent": "CURRENT_CONTEXT", "budget": 4000})
        # generated_at 是唯一时间戳字段（deterministic 验证排除）
        p.pop("generated_at", None)
        return p
    import json
    from runtime.jcs import canonical_json
    a, b = pack_once(), pack_once()
    assert canonical_json(a) == canonical_json(b), "相同输入必须产生相同 Context Pack"
    assert json.loads(canonical_json(a))["context_pack_contract_version"] \
        == CONTEXT_PACK_CONTRACT_VERSION


def test_contract_budget_bound(recall_engine):
    with pytest.raises(RecallError):
        recall_engine.recall({"query": QUERY, "project_id": "project:sandbox-alpha",
                              "budget": -1})
    with pytest.raises(RecallError):
        recall_engine.recall({"query": QUERY, "project_id": "project:sandbox-alpha",
                              "intent": "FREE_TEXT"})


def _fts_match(entity, bucket, rank):
    entity_id = (entity.get("memory_id") or entity.get("incident_id")
                 or entity.get("decision_id"))
    return {
        "candidate": {
            "entity_id": entity_id,
            "entity_type": (
                "MEMORY" if "memory_id" in entity else
                "INCIDENT" if "incident_id" in entity else "DECISION"),
            "score": float(rank),
            "rank": rank,
            "excerpt": entity.get("claim") or entity.get("title") or "",
            "query_source": "user_query",
        },
        "entity": entity,
        "bucket": bucket,
    }


def test_incident_intent_bridges_native_event_and_legacy_stage1(
        recall_engine, world, monkeypatch):
    room_id = world["ids"]["active_room"]
    native = {
        "incident_id": "INC-NATIVE-COMPAT",
        "room_id": room_id,
        "status": "RESOLVED",
        "title": "legacy canonical incident",
        "description": "native INCIDENT remains recallable",
        "severity": "MEDIUM",
        "provenance_refs": [],
    }
    event = {
        "memory_id": "MEM-RECEIPT-EVENT",
        "room_id": room_id,
        "status": "ACTIVE",
        "memory_type": "EVENT",
        "claim": "Receipt Pipeline MEMORY EVENT connector incident",
        "freshness_status": "FRESH",
        "provenance_refs": [],
    }
    legacy = {
        "memory_id": "MEM-3Q9ENDCTCSMXPEYCS3PM1XEZMS",
        "room_id": room_id,
        "status": "ACTIVE",
        "memory_type": "SUMMARY",
        "claim": (
            "ENGINEERING_FACT_RECEIPT_V1\n"
            "receipt_type=INCIDENT_HISTORY\n"
            "A fresh chat exposed only 7 tools of 11."),
        "freshness_status": "UNKNOWN",
        "provenance_refs": [],
    }
    matches = {
        entity_id: _fts_match(entity, bucket, rank)
        for rank, (entity_id, entity, bucket) in enumerate((
            (native["incident_id"], native, "incidents"),
            (event["memory_id"], event, "memories"),
            (legacy["memory_id"], legacy, "memories"),
        ), 1)
    }
    monkeypatch.setattr(
        recall_engine, "_l2_relevant",
        lambda _canon, _req, _rooms: {
            "candidates": matches, "index_state": "CURRENT"})

    pack = recall_engine.recall({
        "query": "connector incident",
        "project_id": "project:sandbox-alpha",
        "intent": "INCIDENT",
        "budget": 16000,
    })

    assert _ids(pack["included"]["incidents"]) == {native["incident_id"]}
    memories = {item["entity_id"]: item
                for item in pack["included"]["memories"]}
    assert set(memories) == {event["memory_id"], legacy["memory_id"]}
    assert memories[event["memory_id"]]["recall_semantic"] == "INCIDENT"
    assert memories[legacy["memory_id"]]["compatibility_reinterpretation"] == {
        "receipt_type": "INCIDENT_HISTORY",
        "canonical_mutation": "NONE",
    }


def test_only_policy_domain_memory_is_an_active_constraint(recall_engine):
    class FakeCanonical:
        def __init__(self, claim_domain):
            self.claim_domain = claim_domain

        def get_entity(self, entity_id):
            assert entity_id == "PROV-CONSTRAINT"
            return {"provenance_id": entity_id,
                    "claim_domain": self.claim_domain}

    entity = {
        "memory_id": "MEM-CONSTRAINT",
        "memory_type": "POLICY",
        "provenance_refs": ["PROV-CONSTRAINT"],
    }
    assert recall_engine._policy_domain_constraint(
        FakeCanonical("POLICY"), entity) is True
    assert recall_engine._policy_domain_constraint(
        FakeCanonical("INTERPRETATION"), entity) is False


def test_exact_query_survives_l1_policy_pressure_and_overflow_is_reported(
        recall_engine, world, monkeypatch):
    room_id = world["ids"]["active_room"]
    constraints = [{
        "memory_id": "MEM-POLICY-%02d" % index,
        "room_id": room_id,
        "status": "ACTIVE",
        "memory_type": "POLICY",
        "claim": "GLOBAL POLICY pressure %02d %s" % (index, "x" * 100),
        "freshness_status": "FRESH",
        "provenance_refs": [],
    } for index in range(20)]
    exact = {
        "memory_id": "MEM-EXACT-QUERY",
        "room_id": room_id,
        "status": "ACTIVE",
        "memory_type": "FACT",
        "claim": "exact connector recovery answer survives policy pressure",
        "freshness_status": "FRESH",
        "provenance_refs": [],
    }
    monkeypatch.setattr(
        recall_engine, "_l1_bootstrap",
        lambda _canon, _project, _rooms, _superseded: {
            "decisions": [], "constraints": constraints,
            "hard_invariants": [constraints[0]]})
    monkeypatch.setattr(
        recall_engine, "_l2_relevant",
        lambda _canon, _req, _rooms: {
            "candidates": {exact["memory_id"]: _fts_match(
                exact, "memories", 1)},
            "index_state": "CURRENT",
        })

    pack = recall_engine.recall({
        "query": "exact connector recovery answer",
        "project_id": "project:sandbox-alpha",
        "budget": 900,
    })

    assert exact["memory_id"] in _ids(pack["included"]["memories"])
    assert constraints[0]["memory_id"] in _ids(
        pack["included"]["constraints"])
    assert pack["budget_report"]["compartments"] == [
        "HARD_INVARIANTS", "ACTIVE_CONSTRAINTS",
        "QUERY_RELEVANT_EVIDENCE", "BACKGROUND_CONTEXT",
    ]
    assert pack["budget_report"]["overflow"] is True
    assert pack["budget_report"]["overflow_count"] > 0
    assert pack["excluded"]["budget"]
    assert pack["context_chars"] <= 900

    why = recall_engine.recall({
        "query": "exact connector recovery answer",
        "project_id": "project:sandbox-alpha",
        "intent": "WHY",
        "budget": 2000,
    })
    assert why["budget_report"]["why_reserved_chars"] > 0
    assert why["explanation"]
    assert why["context_chars"] <= 2000
