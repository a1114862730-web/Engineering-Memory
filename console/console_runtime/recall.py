"""Read Loop：Recall / Context Pack（GOAL-EMH-9 §16-21）。

Read 原则：
- 读取尽量无感：全部 read-only（CanonicalSession read_only + FTS search），
  journal bytes / canonical revision / sequence / state digest 前后不变（§21）；
- 被动召回，主动深挖：默认 CURRENT_CONTEXT 只载入 L1 + L2；WHY/HISTORY/
  EVIDENCE（或 include_history=True）才加载 L3 Deep History；
- 默认 scope = GLOBAL/ALWAYS + 当前项目 ACTIVE Room（§18）；禁止默认加入
  其他项目 / sandbox detail / CLOSED Room detail；
- Closed != Invisible：CLOSED/ARCHIVED Room 只允许发现 room summary
  （room_id/title/status），不得默认消费其 detail；
- Context Pack 必须 deterministic（§20）：相同 canonical_revision + query +
  scope + budget -> 相同结果（全排序 + 固定渲染；generated_at 为唯一时间戳）；
- FTS relevance 只是 discovery signal（§35）：资格判定必须读取 canonical
  entity 后独立裁决（lifecycle / room / authority / temporal / relation）；
- 禁止 vector DB / embedding；禁止自动 current-truth 推断（DISPUTED 无自动
  winner；SUPERSEDED 以 canonical Relation SUPERSEDES 与实体 status 为准）。
"""
import json

from .contracts import (
    CONTEXT_PACK_CONTRACT_VERSION,
    DEEP_HISTORY_INTENTS,
    DEFAULT_RECALL_BUDGET,
    MAX_RECALL_BUDGET,
    MAX_RECALL_CLOSED_ROOMS,
    MAX_RECALL_QUERY_CHARS,
    RECALL_CONTRACT_VERSION,
    RECALL_INTENTS,
    LEGACY_RECEIPT_SEMANTIC_OVERRIDES,
    receipt_semantic_profile,
    receipt_type_from_claim,
)
from .candidate_store import now_iso
from .canonical import CanonicalSession
from .projects import ProjectResolutionError, detect_project_from_query

# MEMORY 生命周期位（default 排除）
_MEMORY_SUPERSEDED_STATUSES = ("SUPERSEDED", "ARCHIVED")
_DECISION_NON_CURRENT_STATUSES = ("SUPERSEDED", "DEPRECATED", "REJECTED", "REVOKED")
_DECISION_CURRENT_STATUSES = ("ACCEPTED", "ACTIVE")

# FTS 命中类型 -> included 桶
_BUCKET_BY_TYPE = {
    "MEMORY": "memories",
    "DECISION": "decisions",
    "INCIDENT": "incidents",
}

# entity 的 relation 字段（why_recalled 的 relation 信号）
_RELATION_FIELDS_BY_TYPE = {
    "MEMORY": ("related_entities",),
    "DECISION": ("related_memories", "related_incidents", "trigger_refs"),
    "INCIDENT": ("triggered_decisions", "related_memories"),
}

_WHY_CAUSAL_RELATION_TYPES = frozenset({
    "TRIGGERED_BY", "MOTIVATED_BY", "RESOLVES",
})

_WHY_MIN_RESERVED_CHARS = 512
_WHY_MAX_RESERVED_CHARS = 2048

GENERAL_RECALL_MAX_SERIALIZED_CHARS = 65536
DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS = 32768
_EXCLUDED_REFERENCE_LIMIT = 32
_PRIMARY_LOCATOR_LIMIT = 128


class RecallError(ValueError):
    """recall 请求非法（intent 未知 / budget 非法 / project 无法解析）。"""


def validate_recall_request(request):
    """EMH_RECALL_REQUEST_V1 最小校验（返回规范化请求 dict）。"""
    if not isinstance(request, dict):
        raise RecallError("recall request 必须为 dict")
    query = request.get("query")
    if not (isinstance(query, str) and query.strip()):
        raise RecallError("query 必须为非空字符串")
    if len(query.strip()) > MAX_RECALL_QUERY_CHARS:
        raise RecallError("query 超过 %d 字符上限" % MAX_RECALL_QUERY_CHARS)
    intent = request.get("intent") or "CURRENT_CONTEXT"
    if intent not in RECALL_INTENTS:
        raise RecallError("未知 intent: %r（枚举: %s）" % (intent, ", ".join(RECALL_INTENTS)))
    budget = request.get("budget") if request.get("budget") is not None \
        else DEFAULT_RECALL_BUDGET
    if not (isinstance(budget, int) and not isinstance(budget, bool)
            and 0 < budget <= MAX_RECALL_BUDGET):
        raise RecallError("budget 必须为 1..%d 的整数" % MAX_RECALL_BUDGET)
    include_history = bool(request.get("include_history"))
    include_provenance = bool(request.get("include_provenance"))
    closed_room_ids = request.get("closed_room_ids") or []
    if not isinstance(closed_room_ids, list) or any(
            not isinstance(room_id, str) for room_id in closed_room_ids):
        raise RecallError("closed_room_ids 必须为字符串数组")
    closed_room_ids = sorted(set(closed_room_ids))
    if len(closed_room_ids) > MAX_RECALL_CLOSED_ROOMS:
        raise RecallError("closed_room_ids 超过 %d 项上限" % MAX_RECALL_CLOSED_ROOMS)
    if closed_room_ids and not (
            include_history or intent in DEEP_HISTORY_INTENTS):
        raise RecallError("CLOSED Room detail 仅允许显式历史深挖 intent")
    return {
        "query": query.strip(),
        "project_id": request.get("project_id"),
        "intent": intent,
        "budget": budget,
        "include_history": include_history,
        "include_provenance": include_provenance,
        "closed_room_ids": closed_room_ids,
    }


class RecallEngine:
    """Recall / Context Pack 组装（read-only；无 canonical 副作用）。"""

    def __init__(self, data_dir, tokenizer="trigram"):
        self.data_dir = data_dir
        self._tokenizer = tokenizer

    # ======================================================================
    # 公开入口
    # ======================================================================
    def recall(self, request):
        """执行 recall -> EMH_CONTEXT_PACK_V1（deterministic）。"""
        req = validate_recall_request(request)
        if req["intent"] in ("WHY", "EVIDENCE", "PROVENANCE"):
            req["include_provenance"] = True
        deep = (req["intent"] in DEEP_HISTORY_INTENTS) or req["include_history"]
        with CanonicalSession(self.data_dir, tokenizer=self._tokenizer) as canon:
            # 共用读门（RC-13）：投影与 journal 不同代时 fail-closed，绝不返回
            # 贴了最新 revision / state_digest 的旧投影实体。
            canon.require_current_projection()
            project = self._resolve_project(canon, req)
            req["project_id"] = project["project_id"]  # 解析结果回写（后续层复用）
            scope_rooms = self._scope_rooms(canon, project, req)
            pack = {
                "context_pack_contract_version": CONTEXT_PACK_CONTRACT_VERSION,
                "canonical_revision": canon.canonical_revision(),
                "state_digest": canon.state_digest(),
                "project": {
                    "project_id": project["project_id"],
                    "method": project["method"],
                    "title": self._project_title(canon, project["project_id"]),
                },
                "query": req["query"],
                "intent": req["intent"],
                "scope": self._scope_block(canon, scope_rooms, req,
                                          project["project_id"]),
            }
            superseded_ids = self._superseded_ids(canon)
            l1 = self._l1_bootstrap(
                canon, project["project_id"], scope_rooms, superseded_ids)
            l2 = self._l2_relevant(canon, req, scope_rooms)
            l3 = self._l3_history(
                canon, scope_rooms, l1, l2, superseded_ids) if deep else None
            why_reserved = self._why_reserved_chars(req)
            content_budget = req["budget"] - why_reserved
            pack.update(self._assemble(
                canon, req, project, scope_rooms, l1, l2, l3,
                superseded_ids, content_budget=content_budget,
                why_reserved=why_reserved))
            if req["intent"] == "CURRENT_CONTEXT" and not deep:
                self._compact_current_context_pack(pack)
            if req["intent"] == "PROVENANCE":
                pack["provenance"] = self._provenance_search(
                    canon, req, scope_rooms, pack)
            if req["intent"] == "TIMELINE":
                pack["timeline"] = self._timeline(canon, scope_rooms, req["budget"])
            if req["intent"] == "WHY":
                explanation_budget = max(
                    why_reserved, req["budget"] - self._context_chars(pack))
                pack["explanation"] = self._why_evidence_chain(
                    canon, scope_rooms, pack, budget=explanation_budget)
            pack["context_chars"] = self._context_chars(pack)
            pack["budget_report"]["context_chars"] = pack["context_chars"]
            pack["budget_report"]["overflow"] = bool(
                pack["budget_report"]["overflow_count"])
            pack["generated_at"] = now_iso()  # 唯一时间戳字段（deterministic 验证排除）
            return self._bound_context_pack(pack, req)

    @staticmethod
    def _bounded_text(value, limit=512):
        if not isinstance(value, str):
            return value
        return value if len(value) <= limit else value[:limit] + "..."

    @staticmethod
    def _receipt_identity_from_claim(claim):
        if not isinstance(claim, str):
            return {}
        identity = {}
        for line in claim.splitlines()[:8]:
            key, separator, value = line.partition("=")
            if separator and key in (
                    "goal_id", "task_id", "receipt_type", "outcome"):
                identity[key] = value or None
        return identity

    def _compact_current_context_item(self, item):
        compact = {
            key: item.get(key) for key in (
                "entity_id", "entity_type", "status", "room_id",
                "memory_type", "freshness_status", "authority_scope",
                "recall_semantic", "temporal",
            ) if key in item
        }
        if item.get("entity_type") == "MEMORY":
            compact["receipt_identity"] = self._receipt_identity_from_claim(
                item.get("claim"))
        elif item.get("entity_type") == "DECISION":
            compact["title"] = self._bounded_text(item.get("title"), 160)
            compact["decision"] = self._bounded_text(item.get("decision"), 512)
        elif item.get("entity_type") == "INCIDENT":
            compact["title"] = self._bounded_text(item.get("title"), 160)
            compact["severity"] = item.get("severity")
        return compact

    def _compact_current_context_pack(self, pack):
        """Keep default startup navigation bounded as Canonical grows."""
        included = pack.get("included") or {}
        retained_ids = set()
        omitted = {}
        for bucket in ("memories", "decisions", "incidents", "constraints"):
            items = list(included.get(bucket) or [])
            retained = items[:8]
            included[bucket] = [
                self._compact_current_context_item(item) for item in retained]
            retained_ids.update(
                item.get("entity_id") for item in retained
                if item.get("entity_id"))
            omitted[bucket] = max(0, len(items) - len(retained))

        excluded = pack.get("excluded") or {}
        excluded_by_reason = {}
        excluded_total = 0
        for reason, bucket in sorted(excluded.items()):
            count = bucket.get("total_count", 0) if isinstance(bucket, dict) \
                else len(bucket)
            excluded_by_reason[reason] = count
            excluded_total += count
            excluded[reason] = {
                "items": [],
                "total_count": count,
                "returned_ref_count": 0,
                "omitted_count": count,
            }

        pack["why_recalled"] = {
            entity_id: reason
            for entity_id, reason in sorted(
                (pack.get("why_recalled") or {}).items())
            if entity_id in retained_ids
        }
        pack["why_excluded"] = {
            "summary": "Default CURRENT_CONTEXT omits per-entity exclusions.",
            "excluded_by_reason": excluded_by_reason,
        }
        pack["provenance"] = list(pack.get("provenance") or [])[:8]
        scope = pack.get("scope") or {}
        closed = list(scope.get("discoverable_closed_rooms") or [])
        scope["discoverable_closed_rooms"] = closed[:8]
        scope["omitted_discoverable_closed_room_count"] = max(
            0, len(closed) - 8)
        pack["budget_summary"] = {
            "excluded_total": excluded_total,
            "excluded_by_reason": excluded_by_reason,
            "working_set_omitted_by_bucket": omitted,
            "deep_history_available": True,
            "retrieval_tools": ["emh_recall", "emh_explain"],
        }

    # ======================================================================
    # Project / Scope
    # ======================================================================
    def _resolve_project(self, canon, req):
        project_id = req["project_id"]
        method = "explicit_project_id"
        if project_id is None:
            project_id = detect_project_from_query(req["query"])
            method = "query_alias"
        if project_id is None:
            raise RecallError(
                "PROJECT_CONTEXT_REQUIRED: 无法从 query 机械解析项目，请显式 "
                "提供 project_id")
        room = canon.active_project_room(project_id)
        if room is None:
            raise RecallError("PROJECT_CONTEXT_REQUIRED: canonical 中无 ACTIVE "
                              "PROJECT Room（%s）" % project_id)
        return {"project_id": project_id, "method": method,
                "room_id": room["room_id"]}

    def _scope_rooms(self, canon, project, req):
        """默认 GLOBAL/ALWAYS + ACTIVE；历史深挖可显式加入同项目 CLOSED。"""
        rooms = []
        global_room = canon.global_room()
        if global_room is not None:
            rooms.append(global_room["room_id"])
        rooms.append(project["room_id"])
        requested_closed = set(req.get("closed_room_ids") or [])
        if requested_closed:
            eligible = {
                room["room_id"] for room in canon.rooms()
                if room.get("project_id") == project["project_id"]
                and room.get("room_type") == "PROJECT"
                and room.get("status") in ("CLOSED", "ARCHIVED")
            }
            unknown = requested_closed - eligible
            if unknown:
                raise RecallError(
                    "CLOSED Room 不存在、非本项目或非 CLOSED/ARCHIVED: %s"
                    % ", ".join(sorted(unknown)))
            rooms.extend(sorted(requested_closed))
        return sorted(set(rooms))

    @staticmethod
    def _project_title(canon, project_id):
        room = canon.active_project_room(project_id)
        return room.get("title") if room else project_id

    def _scope_block(self, canon, scope_rooms, req, scope_project_id=None):
        """scope 块（RC-34）。

        修复要点：CLOSED/ARCHIVED 的可见性**不能只由 status 决定**。
        `catalog_discoverable` / `summary_readable` 是显式的发布意图，必须被尊重：

          * 未在 scope 内且 `catalog_discoverable` 为假 -> **完全不出现**，
            连 room_id 都不返回（不出现在 rooms / discoverable 两处）。
          * 未在 scope 内且可发现但 `summary_readable` 为假 -> **只给可发现性本身**，
            不回传 title（身份元数据）。
          * 已在 scope 内（调用方已获授权）-> 保留完整标识；但若该 room 显式声明
            `summary_readable` 为假，则标记 `summary_available: false` 而不是静默
            照旧返回标题。

        注意：这不改变"公开且可发现的 CLOSED room 仍可被发现"的既有语义，
        也不把所有跨项目 CLOSED room 一律删掉——只让显式隐藏意图生效。

        IR-C1-F05（Correction #2）：`hidden_room_count` 过去遍历**全体** Room，
        因此另一个项目新增一个不可发现的 CLOSED Room 就会让本项目的响应计数从
        0 变成 1。原始声明"`canon.rooms()` 是本项目 Room 集合、计数不跨项目"与
        源码事实不符（`CanonicalSession.rooms()` 返回全部 ROOM 实体，没有项目
        过滤）。这里先纠正事实：计数只在**调用方本项目**（含 GLOBAL）范围内成立。

        作用域外的不可发现 Room **不**计入该计数，也不回传身份；"过滤后不可见"
        不是故障，不披露自己无权看到的东西才是正确行为。是否应允许任何调用方看到
        跨项目聚合，现有合同不足以裁决，按任务卡登记为待裁决，不在此处擅自放宽。
        """
        def _discoverable(room):
            return room.get("catalog_discoverable") is not False

        def _summary_readable(room):
            return room.get("summary_readable") is not False

        def _in_caller_scope(room, project_id):
            # 调用方本项目的 Room 与 GLOBAL Room 属于其授权范围；其余不算。
            return (room.get("project_id") == project_id
                    or room.get("room_type") == "GLOBAL")

        caller_project_id = scope_project_id
        rooms = []
        discoverable = []
        hidden = []
        for room in canon.rooms():
            rid = room["room_id"]
            base = {"room_id": rid, "status": room.get("status"),
                    "room_type": room.get("room_type"),
                    "project_id": room.get("project_id")}
            if rid in scope_rooms:
                if _summary_readable(room):
                    summary = dict(base, title=room.get("title"),
                                   summary_available=True)
                else:
                    summary = dict(base, summary_available=False,
                                   summary_withheld=True)
                rooms.append(summary)
                continue
            if room.get("status") not in ("CLOSED", "ARCHIVED"):
                continue
            if not _discoverable(room):
                # 显式不可发现：连存在性都不暴露。只有调用方本项目范围内的
                # 隐藏 Room 才计入聚合——跨项目聚合不受现有合同支持。
                if _in_caller_scope(room, caller_project_id):
                    hidden.append(rid)
                continue
            if _summary_readable(room):
                discoverable.append(dict(base, title=room.get("title"),
                                         summary_available=True))
            else:
                discoverable.append(dict(base, summary_available=False,
                                         summary_withheld=True))
        rooms.sort(key=lambda r: r["room_id"])
        discoverable.sort(key=lambda r: r["room_id"])
        return {
            "room_ids": sorted(scope_rooms),
            "rooms": rooms,
            "discoverable_closed_rooms": discoverable,
            # 只报"本项目范围内有多少个被显式隐藏"，不回传其身份——隐藏本身也不
            # 泄漏 room_id，且不受其他项目 Room 数量影响。
            "hidden_room_count": len(hidden),
            "budget": req["budget"],
            "include_history": req["include_history"],
            "include_provenance": req["include_provenance"],
        }

    # ======================================================================
    # L1 Bootstrap（恒含；不依赖 FTS）
    # ======================================================================
    def _l1_bootstrap(self, canon, project_id, scope_rooms, superseded_ids):
        """Project identity + Current decisions + Critical constraints。"""
        decisions = []
        constraints = []
        hard_invariants = []
        for entity_type in ("DECISION", "MEMORY"):
            for entity in canon.entities_by_type(entity_type):
                if entity.get("room_id") not in scope_rooms:
                    continue
                if self._entity_id_of(entity) in superseded_ids:
                    continue
                if entity_type == "DECISION":
                    if entity.get("decision_status") in _DECISION_CURRENT_STATUSES:
                        decisions.append(entity)
                else:
                    if (entity.get("memory_type") == "POLICY"
                            and self._policy_domain_constraint(canon, entity)
                            and entity.get("status") not in _MEMORY_SUPERSEDED_STATUSES
                            and entity.get("freshness_status") != "STALE"):
                        constraints.append(entity)
                        if self._hard_invariant(canon, entity):
                            hard_invariants.append(entity)
        decisions.sort(key=lambda e: e["decision_id"])
        constraints.sort(key=lambda e: e["memory_id"])
        hard_invariants.sort(key=lambda e: e["memory_id"])
        return {"decisions": decisions, "constraints": constraints,
                "hard_invariants": hard_invariants}

    # ======================================================================
    # L2 Relevant（FTS discovery -> 独立资格裁决）
    # ======================================================================
    def _l2_relevant(self, canon, req, scope_rooms):
        """FTS discovery -> canonical 实体资格裁决（lifecycle/room 过滤 + 排序）。

        项目别名二次发现（机械、deterministic）：user query 命中后，再以
        project 别名（PROJECT_QUERY_ALIASES）补查一次——trigram tokenizer
        对短中文查询（<3 字符）无法命中，别名查询保证项目上下文可发现；
        why_recalled 的 query_source 区分 user_query / project_alias。
        """
        entity_types = self._l2_entity_types(req["intent"])
        queries = [req["query"]]
        for alias in self._project_alias_queries(req["project_id"]):
            if alias.lower() in req["query"].strip().lower():
                continue  # user query 已含该别名，无需补查
            queries.append(alias)
        results = self._fts_searches(canon, queries, scope_rooms, entity_types)
        result, alias_results = results[0], results[1:]
        matches = {}
        for source, result_obj in (("user_query", result),):
            if result_obj is None:
                continue
            for cand in result_obj.get("candidates") or []:
                if cand["entity_id"] in matches:
                    continue
                entity = canon.get_entity(cand["entity_id"])
                if entity is None:
                    continue
                cand = dict(cand)
                cand["query_source"] = source
                matches[cand["entity_id"]] = {
                    "candidate": cand, "entity": entity,
                    "bucket": _BUCKET_BY_TYPE.get(cand["entity_type"], "memories"),
                }
        for result_obj in alias_results:
            for cand in result_obj.get("candidates") or []:
                if cand["entity_id"] in matches:
                    continue  # user_query 优先，alias 不覆盖
                entity = canon.get_entity(cand["entity_id"])
                if entity is None:
                    continue
                cand = dict(cand)
                cand["query_source"] = "project_alias"
                matches[cand["entity_id"]] = {
                    "candidate": cand, "entity": entity,
                    "bucket": _BUCKET_BY_TYPE.get(cand["entity_type"], "memories"),
                }
        return {"candidates": matches, "index_state": result.get("index_state")}

    @staticmethod
    def _project_alias_queries(project_id):
        from .projects import PROJECT_QUERY_ALIASES
        return list(PROJECT_QUERY_ALIASES.get(project_id) or ())

    def _fts_searches(self, canon, queries, scope_rooms, entity_types):
        try:
            return canon.fts.search_many(
                queries, allowed_room_scope=scope_rooms,
                entity_types=entity_types, limit=200)
        except Exception as exc:
            return [{"candidates": [], "index_state": None,
                     "error": "fts 不可用: %r" % (exc,)} for _query in queries]

    @staticmethod
    def _l2_entity_types(intent):
        if intent == "DECISION":
            # Receipt Pipeline decisions are Canonical MEMORY/POLICY records;
            # native DECISION entities remain supported alongside them.
            return ("DECISION", "MEMORY")
        if intent == "INCIDENT":
            # Receipt Pipeline incidents are Canonical MEMORY/EVENT records;
            # the native INCIDENT entity remains supported in the same query.
            return ("INCIDENT", "MEMORY")
        return ("MEMORY", "DECISION", "INCIDENT")

    # ======================================================================
    # L3 Deep History（仅 deep intent / include_history）
    # ======================================================================
    def _l3_history(self, canon, scope_rooms, l1, l2, superseded_ids):
        """STALE/SUPERSEDED 实体 + Relations + Incident chain + Provenance。"""
        related_ids = set()
        for bucket in (l1["decisions"], l1["constraints"]):
            for entity in bucket:
                related_ids.add(self._entity_id_of(entity))
        for match in (l2.get("candidates") or {}).values():
            related_ids.add(self._entity_id_of(match["entity"]))
        superseded = []
        stale = []
        for entity_type in ("MEMORY", "DECISION", "INCIDENT"):
            for entity in canon.entities_by_type(entity_type):
                if entity.get("room_id") not in scope_rooms:
                    continue
                eid = self._entity_id_of(entity)
                if eid in related_ids:
                    continue
                if eid in superseded_ids:
                    superseded.append(entity)
                    continue
                if entity_type == "MEMORY":
                    if entity.get("status") in _MEMORY_SUPERSEDED_STATUSES:
                        superseded.append(entity)
                    elif entity.get("freshness_status") == "STALE":
                        stale.append(entity)
                elif entity_type == "DECISION":
                    if entity.get("decision_status") in _DECISION_NON_CURRENT_STATUSES:
                        superseded.append(entity)
        relations = []
        relation_ids = set()
        for rel in canon.entities_by_type("RELATION"):
            if rel.get("status") != "ACTIVE":
                continue
            endpoints = {rel.get("from_entity_id"), rel.get("to_entity_id")}
            endpoint_rooms = set()
            endpoint_missing = False
            for endpoint in endpoints:
                entity = canon.get_entity(endpoint)
                if entity is None:
                    endpoint_missing = True
                    break
                rooms = self._entity_room_ids(canon, entity, set())
                if not rooms:
                    endpoint_missing = True
                    break
                endpoint_rooms.update(rooms)
            if endpoint_missing or not endpoint_rooms.issubset(set(scope_rooms)):
                continue
            if endpoints & related_ids or any(
                    self._entity_id_of(e) in endpoints for e in superseded + stale):
                relations.append(rel)
                relation_ids.add(rel["relation_id"])
        incidents = []
        incident_ids = set()
        relation_endpoints = {
            endpoint for rel in relations
            for endpoint in (rel.get("from_entity_id"), rel.get("to_entity_id"))
        }
        for incident in canon.entities_by_type("INCIDENT"):
            if incident.get("room_id") not in scope_rooms:
                continue
            iid = incident.get("incident_id")
            if iid in related_ids or iid in relation_endpoints:
                incidents.append(incident)
                incident_ids.add(iid)
        provenance_ids = []
        for entity in superseded + stale + incidents:
            for ref in (entity.get("provenance_refs") or []) \
                    + (entity.get("evidence_refs") or []):
                if ref not in provenance_ids:
                    provenance_ids.append(ref)
        for rel in relations:
            for ref in rel.get("provenance_refs") or []:
                if ref not in provenance_ids:
                    provenance_ids.append(ref)
        return {
            "stale": sorted(stale, key=self._entity_id_of),
            "superseded": sorted(superseded, key=self._entity_id_of),
            "relations": sorted(relations, key=lambda r: r["relation_id"]),
            "incidents": sorted(incidents, key=self._entity_id_of),
            "provenance_ids": sorted(provenance_ids),
        }

    @staticmethod
    def _superseded_ids(canon):
        """Explicit SUPERSEDES Relation is the only supersession authority."""
        return {
            rel.get("to_entity_id")
            for rel in canon.entities_by_type("RELATION")
            if rel.get("status") == "ACTIVE"
            and rel.get("relation_type") == "SUPERSEDES"
            and rel.get("to_entity_id")
        }

    @staticmethod
    def _entity_id_of(entity):
        for key in ("memory_id", "decision_id", "incident_id", "provenance_id",
                    "relation_id", "room_id"):
            if key in entity:
                return entity[key]
        return entity.get("entity_id")

    # ======================================================================
    # 组装 Context Pack（included / excluded / historical / why_*）
    # ======================================================================
    def _assemble(self, canon, req, project, scope_rooms, l1, l2, l3,
                  superseded_ids, *, content_budget=None, why_reserved=0):
        budget = req["budget"] if content_budget is None else content_budget
        included = {"memories": [], "decisions": [], "incidents": [],
                    "constraints": []}
        excluded = {"stale": [], "superseded": [], "closed_room": [],
                    "wrong_project": [], "budget": []}
        why_recalled = {}
        why_excluded = {}
        chars = 0

        hard_entities = list(l1.get("hard_invariants") or [])
        hard_ids = {self._entity_id_of(entity) for entity in hard_entities}
        hard_sizes = [self._item_chars(
            self._render_included(canon, entity, None))
            for entity in hard_entities]
        active_constraints = [
            entity for entity in l1["constraints"]
            if self._entity_id_of(entity) not in hard_ids]
        active_sizes = [self._item_chars(
            self._render_included(canon, entity, None))
            for entity in active_constraints]
        # Preserve every hard invariant fitting the existing hard lane, in
        # its existing order.  Query pressure may consume unused lane space,
        # but must not shrink that selected set to one minimum-size invariant.
        hard_lane_limit = (min(budget, max(budget // 3, min(hard_sizes)))
                           if hard_sizes else 0)
        constraint_floor = 0
        for size in hard_sizes:
            if constraint_floor + size <= hard_lane_limit:
                constraint_floor += size
        protected_hard_chars = constraint_floor
        if active_sizes:
            constraint_floor += min(active_sizes)
        query_capacity = max(0, budget - constraint_floor)

        # Reserve a deterministic lane for query-relevant L2.  L1 remains
        # important, but is no longer allowed to bypass the total budget or
        # starve an exact query match.
        matches = sorted(
            (l2.get("candidates") or {}).values(),
            key=lambda m: (
                m["candidate"].get("query_source") != "user_query",
                m["candidate"]["score"], m["candidate"]["entity_id"]))
        user_query_sizes = []
        alias_sizes = []
        for match in matches:
            entity = match["entity"]
            eid = self._entity_id_of(entity)
            if (entity.get("room_id") not in scope_rooms
                    or eid in superseded_ids
                    or entity.get("freshness_status") == "STALE"
                    or (match["bucket"] == "decisions" and entity.get(
                        "decision_status") in _DECISION_NON_CURRENT_STATUSES)
                    or (match["bucket"] == "memories" and entity.get(
                        "status") in _MEMORY_SUPERSEDED_STATUSES)):
                continue
            if (req["intent"] == "INCIDENT"
                    and self._entity_type_of(entity) == "MEMORY"
                    and not self._incident_memory(entity)):
                continue
            if (req["intent"] == "DECISION"
                    and self._entity_type_of(entity) == "MEMORY"
                    and not self._decision_memory(entity)):
                continue
            size = self._item_chars(
                self._render_included(canon, entity, match["candidate"]))
            if size > query_capacity:
                continue
            sizes = (user_query_sizes if match["candidate"].get(
                "query_source") == "user_query" else alias_sizes)
            sizes.append(size)
        l2_reserve = 0
        if (user_query_sizes or alias_sizes) and query_capacity > 0:
            # Reserve fitting user evidence as one lane.  Tiny aliases or
            # lower-ranked small hits cannot shrink the user-query demand.
            reserve_size = (sum(user_query_sizes) if user_query_sizes
                            else min(alias_sizes))
            l2_reserve = min(
                query_capacity, max(budget // 3, reserve_size))
        l1_budget = max(0, budget - l2_reserve)

        hard_reserve = 0
        if hard_sizes and l1_budget > 0:
            hard_capacity = l1_budget
            if (active_sizes and l1_budget >=
                    protected_hard_chars + min(active_sizes)):
                hard_capacity -= min(active_sizes)
            hard_reserve = min(
                hard_capacity,
                hard_lane_limit)

        # Four logical compartments remain locally controlled by Recall:
        # hard invariants, active constraints, query evidence and background
        # decisions.  The central receipt profile supplies identity/eligibility
        # only; it does not choose these lane sizes or ranking rules.
        for entity in hard_entities:
            item = self._render_included(canon, entity, None)
            if not self._within_budget(chars, item, hard_reserve):
                self._exclude(
                    excluded, "budget", entity, why_excluded,
                    "hard invariant lane full; total budget=%d"
                    % req["budget"])
                continue
            included["constraints"].append(item)
            eid = self._entity_id_of(entity)
            why_recalled[eid] = self._why_recalled(entity, None)
            chars += self._item_chars(item)

        l1_items = ([('constraints', entity) for entity in active_constraints]
                    + [('decisions', entity) for entity in l1["decisions"]])
        for bucket, entity in l1_items:
            item = self._render_included(canon, entity, None)
            if not self._within_budget(chars, item, l1_budget):
                self._exclude(
                    excluded, "budget", entity, why_excluded,
                    "%s lane full; total budget=%d, query reserve=%d"
                    % ("active constraint" if bucket == "constraints"
                       else "background", req["budget"], l2_reserve))
                continue
            included[bucket].append(item)
            eid = self._entity_id_of(entity)
            why_recalled[eid] = self._why_recalled(entity, None)
            chars += self._item_chars(item)

        # L2 按 FTS (score, entity_id) 排序 -> 资格裁决
        for match in matches:
            entity = match["entity"]
            eid = self._entity_id_of(entity)
            bucket = match["bucket"]
            if any(eid == item["entity_id"]
                   for items in included.values() for item in items):
                continue
            if entity.get("room_id") not in scope_rooms:
                self._exclude(excluded, "wrong_project", entity, why_excluded,
                              "post-FTS canonical Room is outside requested scope")
                continue
            if eid in superseded_ids:
                self._exclude(excluded, "superseded", entity, why_excluded,
                              "active SUPERSEDES Relation 指向该实体")
                continue
            if bucket == "decisions" and entity.get(
                    "decision_status") in _DECISION_NON_CURRENT_STATUSES:
                self._exclude(excluded, "superseded", entity, why_excluded,
                              "decision_status=%s（非当前决策，默认不消费）"
                              % entity.get("decision_status"))
                continue
            if bucket == "memories" and entity.get(
                    "status") in _MEMORY_SUPERSEDED_STATUSES:
                self._exclude(excluded, "superseded", entity, why_excluded,
                              "status=%s" % entity.get("status"))
                continue
            if entity.get("freshness_status") == "STALE":
                self._exclude(excluded, "stale", entity, why_excluded,
                              "freshness_status=STALE（默认不消费历史事实）")
                continue
            if (req["intent"] == "INCIDENT"
                    and self._entity_type_of(entity) == "MEMORY"
                    and not self._incident_memory(entity)):
                continue
            if (req["intent"] == "DECISION"
                    and self._entity_type_of(entity) == "MEMORY"
                    and not self._decision_memory(entity)):
                continue
            item = self._render_included(canon, entity, match["candidate"])
            if not self._within_budget(chars, item, budget):
                self._exclude(excluded, "budget", entity, why_excluded,
                              "context budget=%d 已满" % budget)
                continue
            included[bucket].append(item)
            why_recalled[eid] = self._why_recalled(entity, match["candidate"])
            chars += self._item_chars(item)

        historical = None
        if l3 is not None:
            rendered_history = self._render_historical(canon, l3)
            historical = {key: [] for key in rendered_history}
            for key in ("stale", "superseded", "relations", "incidents",
                        "provenance"):
                for item in rendered_history[key]:
                    size = len(str(item))
                    if chars + size > budget:
                        self._exclude(
                            excluded, "budget", item, why_excluded,
                            "historical context lane full; total budget=%d"
                            % req["budget"])
                        continue
                    historical[key].append(item)
                    chars += size
            for entity in l3["stale"]:
                self._exclude(excluded, "stale", entity, why_excluded,
                              "historical (deep intent)")
            for entity in l3["superseded"]:
                self._exclude(excluded, "superseded", entity, why_excluded,
                              "historical (deep intent)")

        provenance = []
        if req["include_provenance"]:
            available = self._render_provenance(canon, included, historical)
            remaining = max(0, budget - chars)
            for item in available:
                trial = provenance + [item]
                if len(str(trial)) > remaining:
                    self._exclude(
                        excluded, "budget", item, why_excluded,
                        "provenance context lane full; total budget=%d"
                        % req["budget"])
                    continue
                provenance = trial
            chars += len(str(provenance)) if provenance else 0

        compact_excluded = self._compact_excluded(excluded)
        compact_why_excluded = self._compact_why_excluded(why_excluded)
        return {
            "included": included,
            "historical": historical,
            "excluded": compact_excluded,
            "provenance": provenance,
            "why_recalled": why_recalled,
            "why_excluded": compact_why_excluded,
            "budget_report": {
                "limit": req["budget"],
                "content_limit": budget,
                "l2_reserved_chars": l2_reserve,
                "hard_invariant_reserved_chars": hard_reserve,
                "compartments": [
                    "HARD_INVARIANTS", "ACTIVE_CONSTRAINTS",
                    "QUERY_RELEVANT_EVIDENCE", "BACKGROUND_CONTEXT",
                ],
                "why_reserved_chars": why_reserved,
                "overflow_count": len(excluded["budget"]),
            },
        }

    def _apply_included(self, canon, items, included, why_recalled,
                        chars, budget, required=False):
        used = 0
        for bucket, entity in items:
            item = self._render_included(canon, entity, None)
            if not required and not self._within_budget(chars + used, item, budget):
                break
            included[bucket].append(item)
            eid = self._entity_id_of(entity)
            why_recalled[eid] = self._why_recalled(entity, None)
            used += self._item_chars(item)
        return used

    def _exclude(self, excluded, key, entity, why_excluded, reason):
        eid = self._entity_id_of(entity)
        etype = self._entity_type_of(entity)
        excluded[key].append({
            "entity_id": eid,
            "entity_type": etype,
            "exclusion_reason": key.upper(),
            "locator": self._entity_locator(etype, eid),
        })
        bucket = why_excluded.setdefault(
            key, {"total_count": 0, "reasons": {}})
        bucket["total_count"] += 1
        bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1

    @staticmethod
    def _entity_locator(entity_type, entity_id):
        namespace = {
            "MEMORY": "memory", "DECISION": "decision",
            "INCIDENT": "incident", "PROVENANCE": "provenance",
            "RELATION": "relation", "ROOM": "room",
        }.get(entity_type, "entity")
        return "%s:%s" % (namespace, entity_id)

    def _compact_excluded(self, excluded):
        compact = {}
        for key in sorted(excluded):
            items = sorted(
                excluded[key],
                key=lambda item: (
                    item.get("entity_id") or "", item.get("locator") or ""))
            returned = items[:_EXCLUDED_REFERENCE_LIMIT]
            compact[key] = {
                "items": returned,
                "total_count": len(items),
                "returned_ref_count": len(returned),
                "omitted_count": len(items) - len(returned),
            }
        return compact

    @staticmethod
    def _compact_why_excluded(why_excluded):
        compact = {}
        for key in sorted(why_excluded):
            source = why_excluded[key]
            compact[key] = {
                "total_count": source["total_count"],
                "reasons": [
                    {"reason": reason, "count": count}
                    for reason, count in sorted(source["reasons"].items())
                ],
            }
        return compact

    @staticmethod
    def _serialized_chars(value):
        return len(json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")))

    def _bound_context_pack(self, pack, req):
        hard_limit = (DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS
                      if req["budget"] == DEFAULT_RECALL_BUDGET
                      else GENERAL_RECALL_MAX_SERIALIZED_CHARS)
        pack["response_bound"] = {
            "hard_limit": hard_limit,
            "serialized_chars": 0,
            "structured_response_complete": True,
        }
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        if serialized <= hard_limit:
            return pack

        # Secondary locator catalogs are bounded before any primary included
        # entity is removed.  The normal path already compacted excluded and
        # diagnostics, so this is the third deterministic compaction stage.
        closed = (pack.get("scope") or {}).get("discoverable_closed_rooms") or []
        if len(closed) > _EXCLUDED_REFERENCE_LIMIT:
            pack["scope"]["discoverable_closed_rooms"] = \
                closed[:_EXCLUDED_REFERENCE_LIMIT]
            pack["scope"]["omitted_discoverable_closed_room_count"] = \
                len(closed) - _EXCLUDED_REFERENCE_LIMIT
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        if serialized <= hard_limit:
            return pack
        return self._response_bound_gap(pack, hard_limit)

    def _response_bound_gap(self, pack, hard_limit):
        primary = []
        counts = {}
        for bucket, items in (pack.get("included") or {}).items():
            counts[bucket] = len(items)
            for item in items:
                primary.append({
                    "entity_id": item.get("entity_id"),
                    "entity_type": item.get("entity_type"),
                    "locator": self._entity_locator(
                        item.get("entity_type"), item.get("entity_id")),
                    "bucket": bucket,
                })
        returned = primary[:_PRIMARY_LOCATOR_LIMIT]
        excluded_counts = {
            key: {
                "total_count": value.get("total_count", 0),
                "returned_ref_count": 0,
                "omitted_count": value.get("total_count", 0),
                "items": [],
            }
            for key, value in sorted((pack.get("excluded") or {}).items())
        }
        gap = {
            "context_pack_contract_version": pack.get(
                "context_pack_contract_version"),
            "canonical_revision": pack.get("canonical_revision"),
            "state_digest": pack.get("state_digest"),
            "project": pack.get("project"),
            "query": pack.get("query"),
            "intent": pack.get("intent"),
            "scope": {
                "room_ids": list((pack.get("scope") or {}).get("room_ids") or []),
                "budget": (pack.get("scope") or {}).get("budget"),
                "include_history": (pack.get("scope") or {}).get(
                    "include_history"),
                "include_provenance": (pack.get("scope") or {}).get(
                    "include_provenance"),
            },
            "status": "EVIDENCE_GAP",
            "reason_code": "RECALL_RESPONSE_BOUND_EXCEEDED",
            "primary_entity_locators": returned,
            "primary_entity_counts": counts,
            "omitted_primary_locator_count": len(primary) - len(returned),
            "excluded": excluded_counts,
            "why_excluded": {
                "summary": "Secondary diagnostics omitted to preserve hard bound.",
            },
            "budget_report": pack.get("budget_report"),
            "context_chars": pack.get("context_chars"),
            "generated_at": pack.get("generated_at"),
            "response_bound": {
                "hard_limit": hard_limit,
                "serialized_chars": 0,
                "structured_response_complete": True,
            },
        }
        serialized = self._serialized_chars(gap)
        gap["response_bound"]["serialized_chars"] = serialized
        serialized = self._serialized_chars(gap)
        gap["response_bound"]["serialized_chars"] = serialized
        return gap

    @staticmethod
    def _entity_type_of(entity):
        if entity.get("entity_type"):
            return entity["entity_type"]
        if "memory_id" in entity:
            return "MEMORY"
        if "decision_id" in entity:
            return "DECISION"
        if "incident_id" in entity:
            return "INCIDENT"
        if "provenance_id" in entity:
            return "PROVENANCE"
        if "relation_id" in entity:
            return "RELATION"
        if "room_id" in entity and "room_type" in entity:
            return "ROOM"
        return "UNKNOWN"

    # ---- 渲染（deterministic：固定字段集 + 全排序） ----
    def _render_included(self, canon, entity, candidate):
        etype = self._entity_type_of(entity)
        item = {"entity_id": self._entity_id_of(entity), "entity_type": etype,
                "status": entity.get("status") or entity.get("decision_status"),
                "room_id": entity.get("room_id"),
                "sensitivity_class": entity.get("sensitivity_class")}
        if etype == "MEMORY":
            item.update({
                "claim": entity.get("claim"), "memory_type": entity.get("memory_type"),
                "freshness_status": entity.get("freshness_status"),
                "confidence": entity.get("confidence"),
                "authority_scope": entity.get("authority_scope"),
                "temporal": {"observed_at": entity.get("observed_at"),
                             "valid_from": entity.get("valid_from"),
                             "valid_to": entity.get("valid_to"),
                             "stale_since": entity.get("stale_since")},
                "topics": sorted(entity.get("topics") or []),
            })
            receipt_type = self._memory_receipt_type(entity)
            profile, known = receipt_semantic_profile(receipt_type)
            if entity.get("memory_type") == "EVENT" \
                    or "INCIDENT" in profile.recall_intents:
                item["recall_semantic"] = "INCIDENT"
            elif "DECISION" in profile.recall_intents:
                item["recall_semantic"] = "DECISION"
            if self._entity_id_of(entity) in LEGACY_RECEIPT_SEMANTIC_OVERRIDES:
                item["compatibility_reinterpretation"] = {
                    "receipt_type": receipt_type,
                    "canonical_mutation": "NONE",
                }
            elif receipt_type is not None:
                item["receipt_semantic_known"] = known
        elif etype == "DECISION":
            item.update({
                "title": entity.get("title"), "decision": entity.get("decision"),
                "authority": entity.get("authority"),
                "temporal": {"decided_at": entity.get("decided_at"),
                             "effective_from": entity.get("effective_from"),
                             "effective_to": entity.get("effective_to")},
            })
        elif etype == "INCIDENT":
            item.update({
                "title": entity.get("title"),
                "description": entity.get("description"),
                "severity": entity.get("severity"),
                "temporal": {"started_at": entity.get("started_at"),
                             "detected_at": entity.get("detected_at"),
                             "resolved_at": entity.get("resolved_at")},
            })
            item["recall_semantic"] = "INCIDENT"
        if candidate is not None:
            item["fts"] = {"score": candidate["score"], "rank": candidate["rank"],
                           "excerpt": candidate["excerpt"],
                           "query_source": candidate.get("query_source", "user_query")}
        return item

    def _render_historical(self, canon, l3):
        blocks = {"stale": [], "superseded": [], "relations": [],
                  "incidents": [], "provenance": []}
        for entity in l3["stale"]:
            blocks["stale"].append(self._render_included(canon, entity, None))
        for entity in l3["superseded"]:
            blocks["superseded"].append(self._render_included(canon, entity, None))
        for rel in l3["relations"]:
            blocks["relations"].append({
                "relation_id": rel["relation_id"], "relation_type": rel.get("relation_type"),
                "from_entity_id": rel.get("from_entity_id"),
                "to_entity_id": rel.get("to_entity_id"),
                "status": rel.get("status"),
            })
        for incident in l3.get("incidents") or []:
            blocks["incidents"].append(
                self._render_included(canon, incident, None))
        for pid in l3["provenance_ids"]:
            prov = canon.get_entity(pid)
            if prov is not None:
                blocks["provenance"].append(self._render_provenance_item(prov))
        return blocks

    def _render_provenance(self, canon, included, historical):
        ids = []
        if historical:
            for item in historical.get("provenance") or []:
                ids.append(item["provenance_id"])
        seen, out = set(), []
        for entity in self._collect_entities(canon, included):
            for ref in (entity.get("provenance_refs") or []) \
                    + (entity.get("evidence_refs") or []):
                if ref not in seen:
                    seen.add(ref)
                    prov = canon.get_entity(ref)
                    if prov is not None:
                        out.append(self._render_provenance_item(prov))
        out.sort(key=lambda p: p["provenance_id"])
        return out
    @staticmethod
    def _render_provenance_item(prov):
        submitter = None
        source_ref = prov.get("source_ref")
        prefix = "agent-report://"
        if (prov.get("source_type") == "AGENT_REPORT"
                and isinstance(source_ref, str)
                and source_ref.startswith(prefix)):
            identity, separator, report_id = source_ref[len(prefix):].partition("/")
            if identity and separator and report_id:
                submitter = identity
        return {
            "provenance_id": prov["provenance_id"],
            "source_type": prov.get("source_type"),
            "source_ref": source_ref,
            "submitter": submitter,
            "source_revision": prov.get("source_revision"),
            "authority_level": prov.get("authority_level"),
            "claim_domain": prov.get("claim_domain"),
            "verification_status": prov.get("verification_status"),
            "room_scope": prov.get("room_scope"),
            "captured_at": prov.get("captured_at"),
            "content_hash": prov.get("content_hash"),
        }

    def _collect_entities(self, canon, included):
        out = []
        for bucket in included.values():
            for item in bucket:
                entity = canon.get_entity(item["entity_id"])
                if entity is not None:
                    out.append(entity)
        return out

    def _why_recalled(self, entity, candidate):
        eid = self._entity_id_of(entity)
        etype = self._entity_type_of(entity)
        why = {
            "entity_id": eid, "entity_type": etype,
            "query_match": candidate is not None,
            "room": {"room_id": entity.get("room_id")},
            "project": {"project_id": entity.get("project_id")},
            "lifecycle": {"status": entity.get("status")
                          or entity.get("decision_status"),
                          "freshness": entity.get("freshness_status")},
            "authority": {"authority_scope": entity.get("authority_scope"),
                          "authority": entity.get("authority"),
                          "confidence": entity.get("confidence")},
            "temporal": {"observed_at": entity.get("observed_at"),
                         "decided_at": entity.get("decided_at"),
                         "started_at": entity.get("started_at"),
                         "created_at": entity.get("created_at")},
            "relation": {"related_entities": entity.get("related_entities") or [],
                         "relation_refs": self._relation_refs(entity)},
            "provenance_available": bool((entity.get("provenance_refs") or [])
                                         or (entity.get("evidence_refs") or [])),
        }
        if candidate is not None:
            why["fts"] = {"score": candidate["score"], "rank": candidate["rank"],
                          "query_source": candidate.get("query_source", "user_query")}
        return why

    @staticmethod
    def _relation_refs(entity):
        refs = []
        for field in _RELATION_FIELDS_BY_TYPE.get(
                "MEMORY" if "memory_id" in entity else
                ("DECISION" if "decision_id" in entity else "INCIDENT"), ()):
            refs.extend(entity.get(field) or [])
        return sorted(set(refs))

    # ---- PROVENANCE / TIMELINE / WHY machine evidence --------------------
    def _provenance_search(self, canon, req, scope_rooms, pack):
        referenced = set()
        for entity in self._collect_entities(canon, pack.get("included") or {}):
            referenced.update(entity.get("provenance_refs") or [])
            referenced.update(entity.get("evidence_refs") or [])
        query = req["query"].casefold()
        candidates = []
        for prov in canon.entities_by_type("PROVENANCE"):
            if prov.get("room_scope") not in scope_rooms:
                continue
            haystack = " ".join(str(prov.get(key) or "") for key in (
                "provenance_id", "source_type", "source_ref", "source_revision",
                "authority_level", "claim_domain", "verification_status",
                "content_hash", "notes")).casefold()
            item = self._render_provenance_item(prov)
            item["why_recalled"] = (
                "referenced_by_result" if prov["provenance_id"] in referenced
                else ("query_match" if query in haystack else "scope_catalog"))
            candidates.append(item)
        candidates.sort(key=lambda item: (
            0 if item["why_recalled"] == "referenced_by_result" else
            (1 if item["why_recalled"] == "query_match" else 2),
            item["provenance_id"]))
        out, used = [], 0
        for item in candidates:
            size = len(str(item))
            if used + size > req["budget"]:
                break
            out.append(item)
            used += size
        return out

    def _timeline(self, canon, scope_rooms, budget):
        """Return canonical events whose entity scope is fully inside allowed rooms."""
        from runtime.journal import JournalStore
        events, _head, _stats = JournalStore(canon.data_dir).load(read_only=True)
        scoped = []
        for event in events:
            payload = event.get("payload") or {}
            room_ids = self._event_room_ids(canon, payload)
            if not room_ids or not room_ids.issubset(set(scope_rooms)):
                continue  # unresolved or cross-scope events fail closed
            scoped.append({
                "sequence_number": event.get("sequence_number"),
                "event_id": event.get("event_id"),
                "event_type": event.get("event_type"),
                "recorded_at": event.get("recorded_at"),
                "occurred_at": event.get("occurred_at"),
                "producer": event.get("producer"),
                "actor": event.get("actor"),
                "entity_type": payload.get("entity_type"),
                "entity_id": payload.get("entity_id"),
                "room_scope": sorted(room_ids),
                "changes": sorted((payload.get("changes") or {}).keys()),
            })
        out, used = [], 0
        for item in reversed(scoped):
            size = len(str(item))
            if used + size > budget:
                break
            out.append(item)
            used += size
        out.reverse()
        return out

    def _event_room_ids(self, canon, payload):
        entity = payload.get("entity")
        if not isinstance(entity, dict):
            entity = canon.get_entity(payload.get("entity_id"))
        return self._entity_room_ids(canon, entity, set())

    def _entity_room_ids(self, canon, entity, seen):
        if not isinstance(entity, dict):
            return set()
        entity_id = self._entity_id_of(entity)
        if entity_id in seen:
            return set()
        seen = set(seen)
        if entity_id:
            seen.add(entity_id)
        etype = self._entity_type_of(entity)
        if etype == "ROOM":
            return {entity.get("room_id")} if entity.get("room_id") else set()
        if etype in ("MEMORY", "DECISION", "INCIDENT"):
            return {entity.get("room_id")} if entity.get("room_id") else set()
        if etype == "PROVENANCE":
            return {entity.get("room_scope")} if entity.get("room_scope") else set()
        if etype == "RELATION":
            left = canon.get_entity(entity.get("from_entity_id"))
            right = canon.get_entity(entity.get("to_entity_id"))
            left_rooms = self._entity_room_ids(canon, left, seen)
            right_rooms = self._entity_room_ids(canon, right, seen)
            return left_rooms | right_rooms if left_rooms and right_rooms else set()
        if "source_room_id" in entity and "target_room_id" in entity:
            rooms = {entity.get("source_room_id"), entity.get("target_room_id")}
            return {room_id for room_id in rooms if room_id}
        room_states = entity.get("room_states")
        if isinstance(room_states, list):
            return {state.get("room_id") for state in room_states
                    if isinstance(state, dict) and state.get("room_id")}
        return set()

    def _why_evidence_chain(self, canon, scope_rooms, pack, budget=None):
        """Evaluate query-connected causal components and bound their output.

        Completeness requires a direct, allowed causal Relation between a
        Decision and an Incident.  Evidence must be attached to that Relation
        itself as scoped VERIFIED Provenance.  A component containing unrelated
        relations or entity-level provenance is never sufficient.
        """
        allowed = set(scope_rooms)
        included_entities = {
            self._entity_id_of(entity): entity
            for entity in self._collect_entities(canon, pack.get("included") or {})
        }
        why_recalled = pack.get("why_recalled") or {}
        roots = sorted(
            entity_id for entity_id, reason in why_recalled.items()
            if reason.get("query_match") is True
            and (reason.get("fts") or {}).get("query_source") == "user_query"
            and entity_id in included_entities)
        all_relations = []
        for relation in canon.entities_by_type("RELATION"):
            if relation.get("status") != "ACTIVE":
                continue
            rooms = self._entity_room_ids(canon, relation, set())
            if rooms and rooms.issubset(allowed):
                all_relations.append(relation)
        all_relations.sort(key=lambda item: item["relation_id"])

        components = []
        component_keys = set()
        for root_id in roots:
            entities = {root_id: included_entities[root_id]}
            relations = {}
            frontier = {root_id}
            for _depth in range(4):
                next_frontier = set()
                for relation in all_relations:
                    endpoints = {
                        relation.get("from_entity_id"),
                        relation.get("to_entity_id"),
                    }
                    if not (endpoints & frontier):
                        continue
                    relations[relation["relation_id"]] = relation
                    for endpoint in sorted(item for item in endpoints if item):
                        if endpoint not in entities:
                            target = canon.get_entity(endpoint)
                            if target is not None:
                                entities[endpoint] = target
                                next_frontier.add(endpoint)
                frontier = next_frontier
                if not frontier:
                    break

            causal_candidates = []
            causal_links = []
            chain_provenance = {}
            for relation_id, relation in sorted(relations.items()):
                left = entities.get(relation.get("from_entity_id")) \
                    or canon.get_entity(relation.get("from_entity_id"))
                right = entities.get(relation.get("to_entity_id")) \
                    or canon.get_entity(relation.get("to_entity_id"))
                endpoint_types = {
                    self._entity_type_of(left or {}),
                    self._entity_type_of(right or {}),
                }
                if (endpoint_types != {"DECISION", "INCIDENT"}
                        or relation.get("relation_type")
                        not in _WHY_CAUSAL_RELATION_TYPES):
                    continue
                causal_candidates.append(relation_id)
                verified = {}
                for provenance_id in sorted(
                        set(relation.get("provenance_refs") or [])):
                    item = canon.get_entity(provenance_id)
                    if (item is not None
                            and item.get("room_scope") in allowed
                            and item.get("verification_status") == "VERIFIED"):
                        verified[provenance_id] = item
                if verified:
                    chain_provenance.update(verified)
                    causal_links.append({
                        "relation_id": relation_id,
                        "provenance_ids": sorted(verified),
                    })

            types = {self._entity_type_of(entity) for entity in entities.values()}
            missing = [required for required, present in (
                ("DECISION", "DECISION" in types),
                ("INCIDENT", "INCIDENT" in types),
                ("CAUSAL_RELATION", bool(causal_candidates)),
                ("CHAIN_PROVENANCE", bool(causal_links)),
            ) if not present]
            key = (tuple(sorted(entities)), tuple(sorted(relations)))
            if key in component_keys:
                continue
            component_keys.add(key)
            components.append({
                "root_ids": [root_id],
                "entities": entities,
                "relations": relations,
                "causal_links": causal_links,
                "provenance": chain_provenance,
                "missing": missing,
            })

        for root_id in roots:
            for component in components:
                if root_id in component["entities"] \
                        and root_id not in component["root_ids"]:
                    component["root_ids"].append(root_id)
        components.sort(key=lambda item: tuple(sorted(item["root_ids"])))
        for component in components:
            component["root_ids"].sort()

        entity_union = {}
        relation_union = {}
        provenance_union = {}
        causal_by_relation = {}
        missing = set()
        for component in components:
            entity_union.update(component["entities"])
            relation_union.update(component["relations"])
            provenance_union.update(component["provenance"])
            for link in component["causal_links"]:
                causal_by_relation[link["relation_id"]] = link["provenance_ids"]
            missing.update(component["missing"])
        if not components:
            missing.add("QUERY_MATCH")
        complete = bool(components) and all(
            not component["missing"] for component in components)
        nodes = [self._render_included(canon, entity, None)
                 for _eid, entity in sorted(entity_union.items())
                 if self._entity_type_of(entity)
                 in ("MEMORY", "DECISION", "INCIDENT")]
        relation_rows = [{
            "relation_id": rel["relation_id"],
            "relation_type": rel.get("relation_type"),
            "from_entity_id": rel.get("from_entity_id"),
            "to_entity_id": rel.get("to_entity_id"),
            "direction": "from_to",
            "causal_decision_incident": rid in causal_by_relation,
            "chain_provenance_ids": causal_by_relation.get(rid, []),
        } for rid, rel in sorted(
            relation_union.items(),
            key=lambda item: (item[0] not in causal_by_relation, item[0]))]
        result = {
            "evidence_status": (
                "EVIDENCE_COMPLETE" if complete else "EVIDENCE_GAP"),
            "missing_chain_elements": sorted(missing),
            "nodes": nodes,
            "relations": relation_rows,
            "provenance": [self._render_provenance_item(item)
                           for _pid, item in sorted(provenance_union.items())],
            "components": [{
                "root_ids": component["root_ids"],
                "entity_ids": sorted(component["entities"]),
                "relation_ids": sorted(component["relations"]),
                "causal_relation_ids": [
                    link["relation_id"] for link in component["causal_links"]],
                "evidence_status": (
                    "EVIDENCE_GAP" if component["missing"]
                    else "EVIDENCE_COMPLETE"),
                "missing_chain_elements": component["missing"],
            } for component in components],
            "warnings": ([] if complete else [
                "Explicit query-connected causal evidence chain incomplete; "
                "no causal fact was inferred."]),
            "truncated": False,
        }
        return self._bound_why_explanation(result, budget)

    @staticmethod
    def _bound_why_explanation(result, budget):
        if budget is None or len(str(result)) <= budget:
            return result
        warning = (
            "WHY evidence output truncated by context budget; "
            "completeness fails closed.")
        bounded = {
            "evidence_status": "EVIDENCE_GAP",
            "missing_chain_elements": sorted(set(
                list(result.get("missing_chain_elements") or [])
                + ["BUDGET_TRUNCATED"])),
            "nodes": [],
            "relations": [],
            "provenance": [],
            "components": [],
            "warnings": list(result.get("warnings") or []) + [warning],
            "truncated": True,
        }
        if len(str(bounded)) > budget:
            return {
                "evidence_status": "EVIDENCE_GAP",
                "missing_chain_elements": ["BUDGET_TRUNCATED"],
                "warnings": [warning],
                "truncated": True,
            }
        for field in ("nodes", "relations", "provenance", "components"):
            for item in result.get(field) or []:
                emitted = item
                if field == "components":
                    emitted = dict(item)
                    emitted["evidence_status"] = "EVIDENCE_GAP"
                    emitted["missing_chain_elements"] = sorted(set(
                        list(item.get("missing_chain_elements") or [])
                        + ["BUDGET_TRUNCATED"]))
                trial = dict(bounded)
                trial[field] = list(bounded[field]) + [emitted]
                if len(str(trial)) > budget:
                    break
                bounded = trial
        return bounded

    # ---- budget / chars（deterministic 渲染文本） ----
    def _item_chars(self, item):
        return len(self._render_text(item))

    def _within_budget(self, used, item, budget):
        return used + self._item_chars(item) <= budget

    @staticmethod
    def _render_text(item):
        lines = []
        etype = item.get("entity_type")
        if etype == "MEMORY":
            lines.append("MEMORY %s [%s] %s" % (item.get("memory_type"),
                                                item.get("status"),
                                                item.get("claim") or ""))
        elif etype == "DECISION":
            lines.append("DECISION [%s] %s: %s" % (item.get("status"),
                                                   item.get("title") or "",
                                                   item.get("decision") or ""))
        elif etype == "INCIDENT":
            lines.append("INCIDENT [%s/%s] %s" % (item.get("severity"),
                                                  item.get("status"),
                                                  item.get("title") or ""))
        else:
            lines.append("%s %s" % (etype, item.get("claim") or item.get("title") or ""))
        temporal = item.get("temporal") or {}
        for key, value in sorted(temporal.items()):
            if value:
                lines.append("  %s=%s" % (key, value))
        return "\n".join(lines)

    def _context_chars(self, pack):
        total = 0
        for bucket in pack.get("included", {}).values():
            for item in bucket:
                total += self._item_chars(item)
        historical = pack.get("historical")
        if historical:
            for bucket in historical.values():
                for item in bucket:
                    total += len(str(item))
        for key in ("provenance", "timeline", "explanation"):
            value = pack.get(key)
            if value:
                total += len(str(value))
        return total

    @staticmethod
    def _why_reserved_chars(req):
        if req["intent"] != "WHY" or req["budget"] < _WHY_MIN_RESERVED_CHARS * 2:
            return 0
        return min(
            _WHY_MAX_RESERVED_CHARS,
            max(_WHY_MIN_RESERVED_CHARS, req["budget"] // 4))

    def _policy_domain_constraint(self, canon, entity):
        if entity.get("claim_domain") == "POLICY":
            return True
        for provenance_id in entity.get("provenance_refs") or []:
            provenance = canon.get_entity(provenance_id)
            if provenance is not None and provenance.get("claim_domain") == "POLICY":
                return True
        return False

    def _hard_invariant(self, canon, entity):
        if entity.get("authority_scope") != "GLOBAL":
            return False
        for provenance_id in entity.get("provenance_refs") or []:
            provenance = canon.get_entity(provenance_id)
            if provenance is None or provenance.get("claim_domain") != "POLICY":
                continue
            if provenance.get("authority_level") == "AUTHORITATIVE_RULING" \
                    and provenance.get("verification_status") == "VERIFIED":
                return True
        return False

    def _memory_receipt_type(self, entity):
        entity_id = self._entity_id_of(entity)
        if entity_id in LEGACY_RECEIPT_SEMANTIC_OVERRIDES:
            return LEGACY_RECEIPT_SEMANTIC_OVERRIDES[entity_id]
        return receipt_type_from_claim(entity.get("claim"))

    def _incident_memory(self, entity):
        if entity.get("memory_type") == "EVENT":
            return True
        receipt_type = self._memory_receipt_type(entity)
        profile, _known = receipt_semantic_profile(receipt_type)
        return "INCIDENT" in profile.recall_intents

    def _decision_memory(self, entity):
        receipt_type = self._memory_receipt_type(entity)
        profile, _known = receipt_semantic_profile(receipt_type)
        return "DECISION" in profile.recall_intents
