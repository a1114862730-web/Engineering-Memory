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
import heapq
import json
import re
from datetime import datetime, timezone

from runtime.fts5_discovery import (
    SEARCH_FIELD_POLICY,
    FTS_HEALTH_EMPTY, FTS_HEALTH_LAGGING, FTS_HEALTH_REBUILD_REQUIRED,
    FTS_HEALTH_UNAVAILABLE,
)

from .contracts import (
    CONTEXT_PACK_CONTRACT_VERSION,
    DEEP_HISTORY_INTENTS,
    DEFAULT_RECALL_BUDGET,
    MAX_RECALL_BUDGET,
    MAX_RECALL_CLOSED_ROOMS,
    MAX_RECALL_QUERY_CHARS,
    RECALL_CONTRACT_VERSION,
    RECALL_INTENTS,
    RECEIPT_SEMANTIC_PROFILES,
    LEGACY_RECEIPT_SEMANTIC_OVERRIDES,
    receipt_semantic_profile,
    receipt_type_from_claim,
)
from .candidate_store import now_iso
from .gateway_contracts import EMBEDDED_MEMORY_REF, ScopedMemoryReferences, sanitize_remote
from .canonical import CanonicalSession
from .epistemic import (
    EpistemicIndex,
    causal_gap_required_checks,
    compact_epistemic_for_wire,
    summarize_epistemic_assessments,
)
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
FILTERED_HISTORY_NOTICE = (
    "Filtered history only. Follow replacements. Check current project and visible global rules.")
_WHY_MAX_RESERVED_CHARS = 2048

GENERAL_RECALL_MAX_SERIALIZED_CHARS = 65536
DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS = 32768
_EXCLUDED_REFERENCE_LIMIT = 32
_PRIMARY_LOCATOR_LIMIT = 128


def partial_text_flags(item):
    """Carry only actual loss signals across views, never a claim of completeness."""
    flags = {}
    if item.get("text_complete") is False:
        flags["text_complete"] = False
    if item.get("claim_truncated") is True:
        flags["claim_truncated"] = True
    return flags


# INCIDENT discovery tests short literal substrings independently. Bounding the
# batch limits SQLite MATCH operations even at the maximum request length.
_MAX_INCIDENT_FRAGMENTS = 12
_QUERY_SOURCE_ORDER = {
    "user_query": 0,
    "query_fragment": 1,
    "superseding_successor": 2,
    "experience_hint": 3,
    "project_alias": 4,
}
_EVERYDAY_STOPWORDS = frozenset({
    "a", "about", "above", "after", "again", "against", "all", "am", "an",
    "and", "any", "are", "as", "at", "be", "because", "been", "before",
    "being", "below", "between", "both", "but", "by", "can", "could", "did",
    "do", "does", "doing", "down", "during", "each", "few", "for", "from",
    "further", "had", "happen", "happened", "happening", "happens", "has",
    "have", "having", "he", "her", "here", "hers", "him", "his", "how", "i",
    "if", "in", "into", "is", "it", "its", "just", "may", "me", "might",
    "more", "most", "must", "my", "no", "nor", "not", "now", "of", "off",
    "on", "once", "only", "or", "other", "our", "ours", "out", "over", "own",
    "same", "shall", "she", "should", "so", "some", "such", "than", "that",
    "the", "their", "theirs", "them", "then", "there", "these", "they",
    "this", "those", "through", "to", "too", "under", "until", "up", "us",
    "very", "was", "we", "were", "what", "when", "where", "which", "while",
    "who", "whom", "whose", "why", "will", "with", "would", "you", "your",
    "yours",
})
_UPGRADE_TIMEOUT = "UPGRADE_READINESS_TIMEOUT"


def _upgrade_timeout_query(query):
    # Tool and drive names describe the setting. Keep version/operation
    # identifiers intact so a specific request cannot match another release.
    query = re.sub(r"(?<![a-z0-9_-])(?:powershell|pwsh|ps|[a-z](?=\s*盘))(?![a-z0-9_-])",
                   " ", query, flags=re.I)
    upgrade = "升级" in query or (
        re.search(r"换(?:了|上)?新(?:包|版本|制品)", query)
        and re.search(r"网关|隧道|控制台", query))
    if (not upgrade or "超时" not in query
            or re.search(r"外层|脚本|下载|打印机|[a-zA-Z]|(?:没|未|不|无|零|0|避免|防止)"
                         r"(?:有|再|发生|出现|遇到|任何|是|曾|过|次|了|\s)*超时"
                         r"|超时(?:次数)?[为是：: ]*[零0]|升级成功", query)):
        return False
    # An explicit but negated or unparsed exit code is not an absent code.
    for match in re.finditer(r"退出码|退出(?=\s*[为是：:\-0-9零一二三四五六七八九十])", query):
        value = re.match(r"[为是：:\s]*([0-9零一二三四五六七八九十]+)", query[match.end():])
        if not value or value[1] not in ("2", "二"):
            return False
    return True


def reported_upgrade_timeout(claim):
    """Read a failed apply from the receipt header, never from a plan or quoted log."""
    if not isinstance(claim, str) or not claim.startswith("ENGINEERING_FACT_RECEIPT_V1\n"):
        return None
    fields = {}
    for line in claim.partition("\nfacts:\n")[0].splitlines()[1:]:
        key, sep, value = line.partition("=")
        if not sep or key in fields:
            return None
        fields[key] = value
    if fields.get("outcome") not in ("FAILED", "PARTIAL", "BLOCKED"):
        return None
    try:
        # Reject ambiguous duplicate fields rather than trusting the last one.
        def unique(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("duplicate state field")
            return obj
        state = json.loads(fields.get("resulting_state", ""), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(state, dict) or state.get("reason_code") != _UPGRADE_TIMEOUT
            or state.get("stage") == "COMPLETE"
            or type(state.get("actual_apply_exit")) is not int or state["actual_apply_exit"] != 2):
        return None
    observed = {"reason_code": _UPGRADE_TIMEOUT, "actual_apply_exit": 2}
    if state.get("stage") == "READ_READY":
        observed["stage"] = "READ_READY"
    for role in ("console", "gateway", "tunnel", "local_cli"):
        if state.get(role) in ("MATCH", "RUNNING", "READY", "NOT_READY"):
            observed[role] = state[role]
    if (state.get("only_generation_blocker") == "TUNNEL_GENERATION_NOT_READY"
            and observed.get("tunnel") == "NOT_READY"
            and all(observed.get(role) in ("MATCH", "RUNNING", "READY")
                    for role in ("console", "gateway", "local_cli"))):
        observed["only_generation_blocker"] = "TUNNEL_GENERATION_NOT_READY"
    return observed


def _history_concepts(query):
    """Bounded bilingual discovery for write histories, never a WHY premise."""
    if (not re.search(r"记账|入账|回执|那笔记录|第一笔", query)
            or re.search(r"升级|失败|超时|没|未|不(?!同)|[A-Za-z0-9]", query)):
        return ()
    groups = []
    if (re.search(r"独立|另(?:一|个)|不同|换个|第二个", query)
            and re.search(r"读回|回读|查到|查询|确认|核对", query)):
        groups.append(("independent readback", "independent query", "independent read-back"))
    if re.search(r"重启|重新启动|重新开机", query):
        if groups or re.search(r"记账|入账|回执", query):
            groups.append(("restart", "reboot"))
    if not groups:
        return ()
    groups.append(("submission", "receipt", "write", "commit"))
    return groups


def _matches_history_fact(claim, groups):
    """Require all concepts in a single Gateway fact, never in metadata."""
    if not isinstance(claim, str) or not claim.startswith("ENGINEERING_FACT_RECEIPT_V1\n"):
        return False
    _, _, facts = claim.partition("\nfacts:\n")
    for line in facts.splitlines():
        if not line.startswith("- "):
            break
        try:
            item = json.loads(line[2:])
        except ValueError:
            continue
        fact = item.get("fact") if isinstance(item, dict) else None
        if isinstance(fact, str) and all(
                any(re.search(r"\b" + re.escape(term) + r"s?\b", fact, re.I)
                    for term in group) for group in groups):
            return True
    return False


_DISCOVERY_WARNINGS = {
    state: "RECALL_DISCOVERY_" + state + ": historical search may be incomplete."
    for state in (FTS_HEALTH_EMPTY, FTS_HEALTH_LAGGING, FTS_HEALTH_REBUILD_REQUIRED,
                  FTS_HEALTH_UNAVAILABLE)
}


def discovery_warnings(body):
    """Only fixed discovery diagnostics may survive response-size reduction."""
    warnings = body.get("warnings")
    if not isinstance(warnings, list):
        return []
    return [warning for warning in _DISCOVERY_WARNINGS.values() if warning in warnings]


def _incident_query_fragments(query):
    fragments = []
    for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", query):
        # Five consecutive characters give more context than one trigram.
        fragments.extend(run[start:start + 5] for start in range(len(run) - 4))
    for run in re.finditer(r"[A-Za-z0-9_-]+(?:[ \t]+[A-Za-z0-9_-]+)+", query):
        words = list(re.finditer(r"[A-Za-z0-9_-]+", run.group()))
        for first, second in zip(words, words[1:]):
            pair = run.group()[first.start():second.end()]
            if len(pair) >= 7:
                fragments.append(pair)
    unique = list(dict.fromkeys(part for part in fragments if part != query))
    if len(unique) <= _MAX_INCIDENT_FRAGMENTS:
        return unique
    # Sample the whole question, including its end, with deterministic spacing.
    return [unique[i * (len(unique) - 1) // (_MAX_INCIDENT_FRAGMENTS - 1)]
            for i in range(_MAX_INCIDENT_FRAGMENTS)]


def _everyday_query_fragments(query):
    """Extract content-bearing phrase fragments for zero-literal-hit everyday recall.

    Filters out pure stopword/interrogative pairs (e.g. 'what happened') and ranks
    two-content-word phrases strictly ahead of single-content-word pairs.
    """
    scored = []
    seen = set()
    order = 0
    for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", query):
        for start in range(len(run) - 4):
            part = run[start:start + 5]
            if part != query and part not in seen:
                seen.add(part)
                scored.append(((-2, -len(part), order), part))
                order += 1
    for run in re.finditer(r"[A-Za-z0-9_-]+(?:[ \t]+[A-Za-z0-9_-]+)+", query):
        words = list(re.finditer(r"[A-Za-z0-9_-]+", run.group()))
        for first, second in zip(words, words[1:]):
            pair = run.group()[first.start():second.end()]
            if len(pair) < 7 or pair == query or pair in seen:
                continue
            w1 = first.group().casefold()
            w2 = second.group().casefold()
            content_words = int(w1 not in _EVERYDAY_STOPWORDS) + int(w2 not in _EVERYDAY_STOPWORDS)
            if content_words == 0:
                continue
            seen.add(pair)
            scored.append(((-content_words, -len(pair), order), pair))
            order += 1
    scored.sort(key=lambda item: item[0])
    return [(part, (rank[0], rank[1])) for rank, part in scored[:_MAX_INCIDENT_FRAGMENTS]]


class RecallError(ValueError):
    """recall 请求非法（intent 未知 / budget 非法 / project 无法解析）。"""


def _observation_instant(value):
    """UTC whole second and exact fractional part, including sub-microseconds."""
    if not isinstance(value, str) or len(value) > 1024:
        return None
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?"
        r"(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value, re.ASCII)
    if match is None:
        return None
    second, fraction, zone = match.groups()
    try:
        instant = datetime.fromisoformat(second + zone.replace("Z", "+00:00"))
        return instant.astimezone(timezone.utc), (fraction or "").rstrip("0")
    except (ValueError, OverflowError):
        return None


def _validate_history_filter(value):
    if (not isinstance(value, dict) or not value
            or set(value) - {"receipt_types", "target", "after", "before", "time_basis"}):
        raise RecallError("Invalid history_filter fields")
    if "time_basis" in value and (
            value["time_basis"] not in ("observed", "created")
            or not ("after" in value or "before" in value)):
        raise RecallError("history_filter.time_basis requires observed or created and a time bound")
    if "receipt_types" in value:
        types = value["receipt_types"]
        allowed = set(RECEIPT_SEMANTIC_PROFILES) | {"UNKNOWN"}
        if (not isinstance(types, list) or not 1 <= len(types) <= len(allowed)
                or any(not isinstance(t, str) or t not in allowed for t in types)
                or len(set(types)) != len(types)):
            raise RecallError("Invalid history_filter.receipt_types")
    if "target" in value:
        target = value["target"]
        if (not isinstance(target, str) or not target or target != target.strip()
                or len(target) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in target)):
            raise RecallError("Invalid history_filter.target")
    bounds = {}
    for field in ("after", "before"):
        if field in value:
            bounds[field] = _observation_instant(value[field])
            if bounds[field] is None:
                raise RecallError("history_filter.%s requires RFC3339 with timezone" % field)
    if len(bounds) == 2 and bounds["after"] >= bounds["before"]:
        raise RecallError("history_filter.after must precede before")
    return dict(value)


def _history_header(entity):
    lines = iter((entity.get("claim") or "").split("\n"))
    fields = {}
    if next(lines, "").rstrip("\r") == "ENGINEERING_FACT_RECEIPT_V1":
        for line in lines:
            key, sep, value = line.rstrip("\r").partition("=")
            if not sep or not re.fullmatch(r"[a-z_0-9]+", key):
                # End of header. Never parse narrative sections.
                break
            if key in fields:
                fields = None
                break
            fields[key] = value
    return fields


def _memory_candidates(canon, **filters):
    # In-memory graph adapters expose only the original typed read API.
    select = getattr(canon, "memory_candidates", None)
    return select(**filters) if callable(select) else canon.entities_by_type("MEMORY")


def _fields(canon, kind, keys):
    select = getattr(canon, "iter_fields", None)
    return select(kind, keys) if callable(select) else canon.entities_by_type(kind)


def _history_rows(canon):
    return _fields(canon, "MEMORY", (
        "memory_id", "room_id", "sensitivity_class", "claim", "created_at"))


def _history_ids(canon, scope_rooms, filters):
    """Qualify canonical headers before ranking. Never infer time from ingestion."""
    after = _observation_instant(filters.get("after"))
    before = _observation_instant(filters.get("before"))
    ids = set()
    for entity in _history_rows(canon):
        if (entity.get("room_id") not in scope_rooms
                or entity.get("sensitivity_class") not in ("PUBLIC", "INTERNAL")):
            continue
        fields = _history_header(entity)
        if fields is None:
            continue
        kind = LEGACY_RECEIPT_SEMANTIC_OVERRIDES.get(
            entity["memory_id"], fields.get("receipt_type"))
        if kind not in RECEIPT_SEMANTIC_PROFILES:
            kind = "UNKNOWN"
        if "receipt_types" in filters and kind not in filters["receipt_types"]:
            continue
        if "target" in filters and fields.get("observation_target") != filters["target"]:
            continue
        if after or before:
            timestamp = (entity.get("created_at") if filters.get("time_basis") == "created"
                         else fields.get("observation_observed_at"))
            instant = _observation_instant(timestamp)
            if (instant is None or (after and instant < after)
                    or (before and instant >= before)):
                continue
        ids.add(entity["memory_id"])
    return frozenset(ids)


def _recall_assessment(index, entity, eligible_ids):
    assessment = index.assess_entity(entity)
    if eligible_ids is None:
        return assessment
    # Keep conflict status and required checks. Suppress identifiers in both
    # compact assessments and check text when a counterpart cannot be shown.
    conflicts = assessment["conflicts"]
    for key, field, reason in (
            ("contradictions", "counterpart_entity_id", "ACTIVE_CONTRADICTS_RELATION"),
            ("superseded_by", "successor_entity_id", "ACTIVE_SUPERSEDES_RELATION"),
            ("invalidated_by", "source_entity_id", "ACTIVE_INVALIDATES_RELATION")):
        refs = conflicts[key]
        visible = [ref for ref in refs if ref[field] in eligible_ids]
        if len(visible) != len(refs):
            conflicts[key] = visible
            for check in assessment["required_checks"]:
                if check["reason_code"] == reason:
                    check["what_to_check"] = "Review linked evidence outside this history view."
    return assessment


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
    filtered = {}
    if request.get("history_filter") is not None:
        if intent != "WHY" or request.get("include_history") is not True:
            raise RecallError("history_filter requires WHY with include_history=true")
        filtered["history_filter"] = _validate_history_filter(request["history_filter"])
    return {
        **filtered,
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

    def __init__(self, data_dir, tokenizer="trigram", *, client_view=False):
        self.data_dir = data_dir
        self._tokenizer = tokenizer
        self._client_view = client_view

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
            epistemic_index = EpistemicIndex.from_canonical(
                canon, allowed_rooms=scope_rooms)
            superseded_ids = set(epistemic_index.superseded_by_entity)
            if "history_filter" in req:
                req["eligible_ids"] = _history_ids(canon, scope_rooms, req["history_filter"])
                pack["scope"]["history_filter_applied"] = True
                filters = req["history_filter"]
                if "after" in filters or "before" in filters:
                    pack["scope"]["history_time_basis"] = filters.get("time_basis", "observed")
                l1 = {"decisions": [], "constraints": [], "hard_invariants": []}
            else:
                l1 = self._l1_bootstrap(
                    canon, project["project_id"], scope_rooms, superseded_ids)
            l2 = self._l2_relevant(canon, req, scope_rooms, epistemic_index)
            if req["intent"] == "INCIDENT" and _upgrade_timeout_query(req["query"]):
                pack["suggested_intent"] = "HISTORY"
            index_state = l2.get("index_state")
            health = index_state.get("health") if isinstance(index_state, dict) else None
            if health in _DISCOVERY_WARNINGS:
                pack["warnings"] = [_DISCOVERY_WARNINGS[health]]
                if req["intent"] == "INCIDENT" or "history_filter" in req:
                    pack.update(status="EVIDENCE_GAP", reason_code="RECALL_DISCOVERY_" + health)
            l3 = self._l3_history(
                canon, scope_rooms, l1, l2, superseded_ids,
                visible_relations=epistemic_index.visible_relation_ids) if deep else None
            why_reserved = self._why_reserved_chars(req)
            content_budget = req["budget"] - why_reserved
            pack.update(self._assemble(
                canon, req, project, scope_rooms, l1, l2, l3,
                superseded_ids, content_budget=content_budget,
                why_reserved=why_reserved))
            self._attach_epistemic(canon, epistemic_index, pack, req.get("eligible_ids"))
            if req["intent"] == "PROVENANCE":
                pack["provenance"] = self._provenance_search(
                    canon, req, scope_rooms, pack)
            if req["intent"] == "TIMELINE":
                pack["timeline"] = self._timeline(canon, scope_rooms, req["budget"])
            if req["intent"] == "WHY":
                explanation_budget = max(
                    why_reserved, req["budget"] - self._context_chars(pack))
                pack["explanation"] = self._why_evidence_chain(
                    canon, scope_rooms, pack, budget=explanation_budget,
                    epistemic_index=epistemic_index,
                    **({"eligible_ids": req["eligible_ids"]} if "eligible_ids" in req else {}))
                if "history_filter" in req:
                    pack["explanation"].setdefault("warnings", []).append(FILTERED_HISTORY_NOTICE)
            pack = self._scoped_pack(canon, scope_rooms, pack)
            if req["intent"] == "CURRENT_CONTEXT" and not deep:
                self._compact_current_context_pack(pack)
            pack["context_chars"] = self._context_chars(pack)
            pack["budget_report"]["context_chars"] = pack["context_chars"]
            pack["budget_report"]["overflow"] = bool(
                pack["budget_report"]["overflow_count"])
            pack["generated_at"] = now_iso()  # 唯一时间戳字段（deterministic 验证排除）
            return self._bound_context_pack(pack, req)

    def _scoped_pack(self, canon, rooms, pack):
        view = ScopedMemoryReferences(canon, rooms).project(pack)
        if not self._client_view:
            # The in-process diagnostic contract retains the identities of
            # hits and rejected candidates. Never restore pasted references.
            view["excluded"]["wrong_project"] = pack["excluded"]["wrong_project"]
            for bucket, rows in pack["included"].items():
                for source, item in zip(rows, view["included"][bucket]):
                    item["entity_id"] = source["entity_id"]
        return view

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
                "recall_semantic", "temporal", "epistemic",
            ) if key in item
        }
        if item.get("entity_type") == "MEMORY":
            compact.update(partial_text_flags(item))
            compact["receipt_identity"] = self._receipt_identity_from_claim(
                item.get("claim"))
        elif item.get("entity_type") == "DECISION":
            compact["title"] = self._bounded_text(item.get("title"), 160)
            compact["decision"] = self._bounded_text(item.get("decision"), 512)
        elif item.get("entity_type") == "INCIDENT":
            compact["title"] = self._bounded_text(item.get("title"), 160)
            compact["severity"] = item.get("severity")
        return compact

    def _attach_epistemic(self, canon, epistemic_index, pack, eligible_ids=None):
        included = pack.get("included") or {}
        assessments = []
        distinct_checks = {}
        for bucket in ("memories", "decisions", "incidents", "constraints"):
            for item in included.get(bucket) or ():
                eid = item.get("entity_id")
                entity = canon.get_entity(eid) if eid else None
                if not isinstance(entity, dict):
                    continue
                assessment = _recall_assessment(epistemic_index, entity, eligible_ids)
                assessments.append(assessment)
                item["epistemic"] = compact_epistemic_for_wire(assessment)
                for check in assessment.get("required_checks") or ():
                    key = (check["check_code"], check["reason_code"])
                    if key not in distinct_checks:
                        distinct_checks[key] = check
        pack["epistemic_summary"] = summarize_epistemic_assessments(assessments)
        pack["epistemic_required_checks"] = [
            distinct_checks[key] for key in sorted(distinct_checks)[:8]
        ]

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
            rows = (_memory_candidates(canon, policy=True) if entity_type == "MEMORY"
                    else canon.entities_by_type(entity_type))
            for entity in rows:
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
    def _l2_relevant(self, canon, req, scope_rooms, epistemic_index=None):
        """Discover by literal phrases in one snapshot; qualify from Canonical."""
        query = req["query"]
        terms = [(query, "user_query")]
        if req["intent"] == "INCIDENT":
            terms.extend((part, "query_fragment") for part in _incident_query_fragments(query))
        concepts = _history_concepts(query) if req["intent"] == "HISTORY" else ()
        timeout = req["intent"] == "HISTORY" and _upgrade_timeout_query(query)
        if timeout:
            terms.append((_UPGRADE_TIMEOUT, "experience_hint"))
        elif concepts:
            # Search only the most specific group in the existing snapshot.
            terms.extend((term, "experience_hint") for term in concepts[0])
        filter_args = {}
        if "eligible_ids" in req:
            filter_args["eligible_ids"] = req["eligible_ids"]
        else:
            terms.extend((alias, "project_alias") for alias in self._project_alias_queries(req["project_id"])
                         if alias.lower() not in query.lower())
        results = self._fts_searches(canon, [term for term, _ in terms], scope_rooms,
                                     self._l2_entity_types(req["intent"]), **filter_args)
        matches = {}
        literal_hit = False
        user_or_hint_hit = False

        def _collect_hits(term_pairs, search_results, frag_ranks=None):
            nonlocal literal_hit, user_or_hint_hit
            for (term, source), result in zip(term_pairs, search_results):
                if source == "experience_hint" and literal_hit:
                    continue  # A hint must not consume a literal historical hit's budget.
                new_src_order = _QUERY_SOURCE_ORDER.get(source, 5)
                new_frag_rank = (frag_ranks or {}).get(term, (0, 0)) if source == "query_fragment" else (0, 0)
                for candidate in (result or {}).get("candidates") or []:
                    eid = candidate["entity_id"]
                    if filter_args and eid not in req["eligible_ids"]:
                        continue
                    existing = matches.get(eid)
                    if existing is not None:
                        old_src = existing["candidate"].get("query_source")
                        old_src_order = _QUERY_SOURCE_ORDER.get(old_src, 5)
                        old_frag_rank = existing.get("_frag_rank", (0, 0))
                        if (new_src_order, new_frag_rank) >= (old_src_order, old_frag_rank):
                            continue
                    entity = canon.get_entity(eid)
                    if entity is None:
                        continue
                    if filter_args:
                        entity = dict(entity, related_entities=[
                            ref for ref in entity.get("related_entities") or ()
                            if ref in req["eligible_ids"]])
                    if source == "user_query":
                        literal_hit = True
                        user_or_hint_hit = True
                    elif source == "experience_hint":
                        user_or_hint_hit = True
                    candidate = dict(candidate, query_source=source)
                    if source == "experience_hint":
                        if (candidate["entity_type"] != "MEMORY"
                                or entity.get("room_id") not in scope_rooms):
                            continue
                        if timeout:
                            claim = entity.get("claim")
                            if not reported_upgrade_timeout(claim) or "\nfacts:\n" not in claim:
                                continue
                            candidate["upgrade_timeout"] = True
                        elif not _matches_history_fact(entity.get("claim"), concepts):
                            continue
                        candidate["excerpt"] = ""
                    if source == "query_fragment":
                        # A match in indexed metadata is insufficient for a remembered phrase.
                        fields = [entity.get(field) for field in ("title", "description", "claim", "decision")]
                        matching = [v for v in fields if isinstance(v, str) and term.casefold() in v.casefold()]
                        if not matching:
                            continue
                        # Prefer a complete short field that the user actually typed.
                        # A fragment remains evidence only of the literal match.
                        candidate["matched_phrase"] = max(
                            (v for v in matching if len(term) < len(v) <= 64 and v in query),
                            key=len, default=term)
                    matches[eid] = {
                        "candidate": candidate, "entity": entity,
                        "bucket": _BUCKET_BY_TYPE.get(candidate["entity_type"], "memories"),
                        "_frag_rank": new_frag_rank,
                    }

        _collect_hits(terms, results)
        # Project aliases are a scope fallback, never an answer to the user's question:
        # trigger content-weighted phrase fallback whenever user_query/experience_hint
        # found zero literal hits, even if project_alias matched an unrelated record.
        if (not user_or_hint_hit
                and req["intent"] in ("CURRENT_CONTEXT", "HISTORY", "DECISION", "WHY")):
            weighted_frags = _everyday_query_fragments(query)
            if weighted_frags:
                frag_terms = [(part, "query_fragment") for part, _rank in weighted_frags]
                frag_ranks = {part: rank for part, rank in weighted_frags}
                frag_results = self._fts_searches(
                    canon, [term for term, _ in frag_terms], scope_rooms,
                    self._l2_entity_types(req["intent"]), **filter_args)
                _collect_hits(frag_terms, frag_results, frag_ranks=frag_ranks)

        # Follow explicit Canonical SUPERSEDES relations forward from any non-alias
        # superseded hit so the active replacement is surfaced even if it omits old wording.
        from collections import deque
        if epistemic_index is None:
            epistemic_index = EpistemicIndex.from_canonical(canon, allowed_rooms=scope_rooms)
        superseded_targets = {
            old: [link["successor_entity_id"] for link in links]
            for old, links in epistemic_index.superseded_by_entity.items()
        }
        if superseded_targets:
            all_superseded = set(superseded_targets)
            seed_matches = [
                (eid, m) for eid, m in list(matches.items())
                if m["candidate"].get("query_source") in ("user_query", "query_fragment", "experience_hint")
                and eid in superseded_targets
            ]
            visited = set()
            seed_matches.sort(key=lambda pair: (pair[1]["candidate"]["rank"], pair[0]))
            for seed_eid, seed_match in seed_matches:
                frontier = deque(superseded_targets.get(seed_eid, ()))
                while frontier:
                    succ_id = frontier.popleft()
                    if succ_id in visited:
                        continue
                    visited.add(succ_id)
                    if succ_id in superseded_targets:
                        frontier.extend(superseded_targets[succ_id])
                    if succ_id in all_superseded or succ_id in matches:
                        continue
                    if filter_args and succ_id not in req["eligible_ids"]:
                        continue
                    succ_entity = canon.get_entity(succ_id)
                    if succ_entity is None or succ_entity.get("room_id") not in scope_rooms:
                        continue
                    succ_type = self._entity_type_of(succ_entity)
                    if succ_type not in self._l2_entity_types(req["intent"]):
                        continue
                    if (succ_entity.get("freshness_status") == "STALE"
                            or (succ_type == "MEMORY" and succ_entity.get("status") in _MEMORY_SUPERSEDED_STATUSES)
                            or (succ_type == "DECISION" and succ_entity.get("decision_status") in _DECISION_NON_CURRENT_STATUSES)):
                        continue
                    if filter_args:
                        succ_entity = dict(succ_entity, related_entities=[
                            ref for ref in succ_entity.get("related_entities") or ()
                            if ref in req["eligible_ids"]])
                    matches[succ_id] = {
                        "candidate": {
                            "entity_id": succ_id,
                            "entity_type": succ_type,
                            "score": seed_match["candidate"]["score"],
                            "rank": seed_match["candidate"]["rank"],
                            "excerpt": "",
                            "query_source": "superseding_successor",
                        },
                        "entity": succ_entity,
                        "bucket": _BUCKET_BY_TYPE.get(succ_type, "memories"),
                        "_frag_rank": seed_match.get("_frag_rank", (0, 0)),
                    }
        return {"candidates": matches, "index_state": (results[0] or {}).get("index_state"),
                **filter_args}

    @staticmethod
    def _project_alias_queries(project_id):
        from .projects import PROJECT_QUERY_ALIASES
        return list(PROJECT_QUERY_ALIASES.get(project_id) or ())

    def _fts_searches(self, canon, queries, scope_rooms, entity_types, **filter_args):
        try:
            return canon.fts.search_many(
                queries, allowed_room_scope=scope_rooms,
                entity_types=entity_types, limit=200, **filter_args)
        except Exception:
            return [{"candidates": [], "index_state": {"health": FTS_HEALTH_UNAVAILABLE}}
                    for _query in queries]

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
    def _l3_history(self, canon, scope_rooms, l1, l2, superseded_ids, *, visible_relations=None):
        """STALE/SUPERSEDED 实体 + Relations + Incident chain + Provenance。"""
        eligible = l2.get("eligible_ids")
        related_ids = set()
        for bucket in (l1["decisions"], l1["constraints"]):
            for entity in bucket:
                related_ids.add(self._entity_id_of(entity))
        for match in (l2.get("candidates") or {}).values():
            related_ids.add(self._entity_id_of(match["entity"]))
        superseded = []
        stale = []
        for entity_type in ("MEMORY", "DECISION", "INCIDENT"):
            if eligible is None and entity_type == "MEMORY":
                rows = _memory_candidates(canon, statuses=_MEMORY_SUPERSEDED_STATUSES,
                                          superseded_ids=superseded_ids)
            elif eligible is None:
                rows = canon.entities_by_type(entity_type)
            elif entity_type == "MEMORY":
                rows = (m["entity"] for m in l2["candidates"].values())
            else:
                continue
            for entity in rows:
                if entity.get("room_id") not in scope_rooms:
                    continue
                eid = self._entity_id_of(entity)
                # Related incidents have their own list. L2 discovery must
                # still allow non-current memories and decisions in history.
                if entity_type == "INCIDENT" and eid in related_ids:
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
        history_ids = {self._entity_id_of(e) for e in superseded + stale}
        for rel in canon.entities_by_type("RELATION"):
            if rel.get("status") != "ACTIVE":
                continue
            if visible_relations is not None and rel.get("relation_id") not in visible_relations:
                continue
            endpoints = {rel.get("from_entity_id"), rel.get("to_entity_id")}
            if eligible is not None:
                if not endpoints & related_ids:
                    continue
                if not endpoints <= eligible:
                    if (rel.get("relation_type") != "SUPERSEDES"
                            or rel.get("to_entity_id") not in related_ids):
                        continue
                    replacement = canon.get_entity(rel.get("from_entity_id")) or {}
                    if (replacement.get("room_id") not in scope_rooms
                            or replacement.get("sensitivity_class") not in ("PUBLIC", "INTERNAL")):
                        continue
                    rel = dict(rel, outside_filter=True)
                if any((canon.get_entity(pid) or {}).get("room_scope") not in scope_rooms
                       for pid in rel.get("provenance_refs") or ()):
                    continue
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
            if endpoints & related_ids or endpoints & history_ids:
                relations.append(rel)
        incidents = []
        relation_endpoints = {
            endpoint for rel in relations
            for endpoint in (rel.get("from_entity_id"), rel.get("to_entity_id"))
        }
        for incident in (canon.entities_by_type("INCIDENT") if eligible is None else ()):
            if incident.get("room_id") not in scope_rooms:
                continue
            iid = incident.get("incident_id")
            if iid in related_ids or iid in relation_endpoints:
                incidents.append(incident)
        provenance_ids = set()
        for entity in superseded + stale + incidents:
            provenance_ids.update(entity.get("provenance_refs") or ())
            provenance_ids.update(entity.get("evidence_refs") or ())
        for rel in relations:
            provenance_ids.update(rel.get("provenance_refs") or ())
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
                _QUERY_SOURCE_ORDER.get(m["candidate"].get("query_source"), 5),
                m.get("_frag_rank", (0, 0)),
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
                "query_source") in ("user_query", "query_fragment", "superseding_successor") else alias_sizes)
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

        available = (self._render_provenance(canon, included)
                     if req["include_provenance"] else [])
        historical = None
        if l3 is not None:
            hints = {m["candidate"]["entity_id"]: m["candidate"] for m in matches
                     if m["candidate"].get("query_source") == "experience_hint"}
            rendered_history = self._render_historical(canon, l3, hints)
            historical = {key: [] for key in rendered_history}
            # Protect literal historical hits within the remaining budget,
            # without changing current allocations or historical output order.
            reserved = {}
            history_room = budget - chars
            if req["intent"] == "HISTORY":
                literal = {m["candidate"]["entity_id"] for m in matches
                           if m["candidate"].get("query_source") == "user_query"}
                for key in ("stale", "superseded"):
                    for item in rendered_history[key]:
                        if item["entity_id"] in literal or item["entity_id"] in hints:
                            size = len(str(item))
                            if size <= history_room:
                                reserved[item["entity_id"]] = size
                                history_room -= size
                # Keep a requested source for a returned hint ahead of
                # unrelated history. Charge it only in the provenance lane.
                if hints and available:
                    linked = {}
                    for match in matches:
                        eid = match["candidate"]["entity_id"]
                        if eid not in hints or eid not in why_recalled:
                            continue
                        entity = match["entity"]
                        refs = set(entity.get("provenance_refs") or [])
                        # A single visible source after truncation is not
                        # proof that the original entity had a single source.
                        unique = len(refs.union(entity.get("evidence_refs") or [])) == 1
                        for ref in refs:
                            key = (ref, entity.get("room_id"))
                            linked.setdefault(key, []).append(eid if unique else None)
                    for index, source in enumerate(available):
                        owners = linked.get((source["provenance_id"], source["room_scope"]))
                        if not owners:
                            continue
                        cost = len(str([source]))
                        if cost <= history_room:
                            history_room -= cost
                            available.insert(0, available.pop(index))
                            if len(owners) == 1 and owners[0] is not None:
                                why_recalled[owners[0]]["provenance_id"] = source["provenance_id"]
                            break
            for key in ("stale", "superseded", "relations", "incidents",
                        "provenance"):
                for item in rendered_history[key]:
                    size = len(str(item))
                    history_room += reserved.pop(item.get("entity_id"), 0)
                    if size > history_room:
                        self._exclude(
                            excluded, "budget", item, why_excluded,
                            "historical context lane full; total budget=%d"
                            % req["budget"])
                        continue
                    historical[key].append(item)
                    chars += size
                    history_room -= size
            for key in ("stale", "superseded"):
                reported = {item["entity_id"] for item in excluded[key]}
                for entity in l3[key]:
                    if self._entity_id_of(entity) not in reported:
                        self._exclude(excluded, key, entity, why_excluded,
                                      "historical (deep intent)")

        provenance = []
        if req["include_provenance"]:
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
        if pack.get("epistemic_required_checks"):
            pack["epistemic_required_checks"] = []
            serialized = self._serialized_chars(pack)
            pack["response_bound"]["serialized_chars"] = serialized
            if serialized <= hard_limit:
                return pack
        for bucket_items in (pack.get("included") or {}).values():
            for item in bucket_items:
                item.pop("epistemic", None)
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        serialized = self._serialized_chars(pack)
        pack["response_bound"]["serialized_chars"] = serialized
        if serialized <= hard_limit:
            return pack
        return self._response_bound_gap(pack, hard_limit)

    def _response_bound_gap(self, pack, hard_limit):
        # The gateway can have to bound an already reduced engine response.
        primary = list(pack.get("primary_entity_locators") or [])
        counts = dict(pack.get("primary_entity_counts") or {})
        for bucket, items in (pack.get("included") or {}).items():
            counts[bucket] = len(items)
            for item in items:
                primary.append({
                    "entity_id": item.get("entity_id"),
                    "entity_type": item.get("entity_type"),
                    "locator": self._entity_locator(
                        item.get("entity_type"), item.get("entity_id")),
                    "bucket": bucket,
                    **partial_text_flags(item),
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
            "omitted_primary_locator_count": sum(counts.values()) - len(returned),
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
                "structured_response_complete": False,
            },
        }
        if warnings := discovery_warnings(pack):
            gap["warnings"] = warnings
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
            # Snippets can split identifiers or secrets across highlights.
            # Screen full indexed inputs, even fields omitted from this view.
            excerpt = candidate["excerpt"]
            if excerpt:
                for field in SEARCH_FIELD_POLICY[etype]:
                    source = entity.get(field)
                    if source and (EMBEDDED_MEMORY_REF.search(str(source))
                                   or sanitize_remote(source, field) != source):
                        excerpt = ""
                        break
            item["fts"] = {"score": candidate["score"], "rank": candidate["rank"],
                           "excerpt": excerpt,
                           "query_source": candidate.get("query_source", "user_query")}
            if candidate.get("upgrade_timeout") and candidate.get("query_source") == "experience_hint":
                # Keep the original outcome and state together even at the default
                # budget. The rest remains available via the linked receipt.
                header, sep, _ = entity["claim"].partition("\nfacts:\n")
                if sep:
                    item.update(claim=header, claim_truncated=True)
        return item

    def _render_historical(self, canon, l3, hints):
        blocks = {"stale": [], "superseded": [], "relations": [],
                  "incidents": [], "provenance": []}
        for key in ("stale", "superseded"):
            for entity in l3[key]:
                hint = hints.get(self._entity_id_of(entity))
                blocks[key].append(self._render_included(canon, entity, hint))
        for rel in l3["relations"]:
            blocks["relations"].append({
                "relation_id": rel["relation_id"], "relation_type": rel.get("relation_type"),
                "from_entity_id": rel.get("from_entity_id"),
                "to_entity_id": rel.get("to_entity_id"),
                "status": rel.get("status"),
                **({"outside_filter": True} if rel.get("outside_filter") else {}),
            })
        for incident in l3.get("incidents") or []:
            blocks["incidents"].append(
                self._render_included(canon, incident, None))
        for pid in l3["provenance_ids"]:
            prov = canon.get_entity(pid)
            if prov is not None:
                blocks["provenance"].append(self._render_provenance_item(prov))
        return blocks

    def _render_provenance(self, canon, included):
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
            "query_match": candidate is not None and candidate.get("query_source") != "experience_hint",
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
            if candidate.get("query_source") == "query_fragment":
                why["fts"]["matched_phrase"] = candidate["matched_phrase"]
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
        search_fields = (
            "provenance_id", "source_type", "source_ref", "source_revision",
            "authority_level", "claim_domain", "verification_status", "content_hash", "notes")

        def candidates():
            keys = search_fields + ("room_scope", "captured_at")
            for prov in _fields(canon, "PROVENANCE", keys):
                if prov.get("room_scope") not in scope_rooms:
                    continue
                priority = 0
                if prov["provenance_id"] not in referenced:
                    haystack = " ".join(str(prov.get(k) or "") for k in search_fields)
                    priority = 1 if query in haystack.casefold() else 2
                yield priority, prov["provenance_id"], prov

        # Even the fixed output key names take more than 32 characters.
        # Keep enough rows for the entire budget plus the first non-fitting row.
        limit = req["budget"] // 32 + 1
        reasons = ("referenced_by_result", "query_match", "scope_catalog")
        out, used = [], 0
        for priority, _, prov in heapq.nsmallest(limit, candidates(), key=lambda row: row[:2]):
            item = self._render_provenance_item(prov)
            item["why_recalled"] = reasons[priority]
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

    def _why_evidence_chain(self, canon, scope_rooms, pack, budget=None,
                            epistemic_index=None, eligible_ids=None):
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
            if epistemic_index is not None and relation.get("relation_id") not in epistemic_index.visible_relation_ids:
                continue
            if eligible_ids is not None and not {
                    relation.get("from_entity_id"), relation.get("to_entity_id")
            }.issubset(eligible_ids):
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
        if epistemic_index is None:
            epistemic_index = EpistemicIndex.from_canonical(
                canon, allowed_rooms=allowed)
        root_assessments = []
        distinct_checks = {}
        for check in causal_gap_required_checks(missing):
            distinct_checks[(check["check_code"], check["reason_code"])] = check
        conflict_rels = {}
        for eid, entity in sorted(entity_union.items()):
            for rel_info in epistemic_index.contradicts_by_entity.get(eid) or ():
                if (eligible_ids is not None
                        and rel_info["counterpart_entity_id"] not in eligible_ids):
                    continue
                conflict_rels[rel_info["relation_id"]] = {
                    "relation_id": rel_info["relation_id"],
                    "entity_id": eid,
                    "counterpart_entity_id": rel_info["counterpart_entity_id"],
                    "relation_provenance_verified": rel_info["relation_provenance_verified"],
                }
        for root_id in roots:
            entity = included_entities.get(root_id)
            if entity is None:
                continue
            assessment = _recall_assessment(epistemic_index, entity, eligible_ids)
            compact = compact_epistemic_for_wire(assessment)
            compact["entity_id"] = root_id
            root_assessments.append(compact)
            for check in assessment.get("required_checks") or ():
                key = (check["check_code"], check["reason_code"])
                if key not in distinct_checks:
                    distinct_checks[key] = check

        warnings = ([] if complete else [
            "Explicit query-connected causal evidence chain incomplete; "
            "no causal fact was inferred."])
        if conflict_rels:
            warnings.append(
                "Active CONTRADICTS relation(s) detected in explanation scope; "
                "no automatic winner was selected.")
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
            "conflicts": [conflict_rels[rid] for rid in sorted(conflict_rels)],
            "auto_winner_selected": False,
            "epistemic_assessments": root_assessments,
            "required_checks": [
                distinct_checks[key] for key in sorted(distinct_checks)[:8]
            ],
            "warnings": warnings,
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
        truncated_missing = sorted(set(
            list(result.get("missing_chain_elements") or [])
            + ["BUDGET_TRUNCATED"]))
        bounded = {
            "evidence_status": "EVIDENCE_GAP",
            "missing_chain_elements": truncated_missing,
            "nodes": [],
            "relations": [],
            "provenance": [],
            "components": [],
            "conflicts": [],
            "auto_winner_selected": False,
            "epistemic_assessments": [],
            "required_checks": [],
            "warnings": list(result.get("warnings") or []) + [warning],
            "truncated": True,
        }
        if len(str(bounded)) > budget:
            return {
                "evidence_status": "EVIDENCE_GAP",
                "missing_chain_elements": ["BUDGET_TRUNCATED"],
                "auto_winner_selected": False,
                "warnings": [warning],
                "truncated": True,
            }
        checks_source = list(result.get("required_checks") or []) + causal_gap_required_checks(
            ["BUDGET_TRUNCATED"])
        seen_checks = set()
        for check in checks_source:
            key = (check.get("check_code"), check.get("reason_code"))
            if key in seen_checks:
                continue
            seen_checks.add(key)
            trial = dict(bounded)
            trial["required_checks"] = list(bounded["required_checks"]) + [check]
            if len(str(trial)) > budget:
                break
            bounded = trial
        for field in ("conflicts", "epistemic_assessments",
                      "nodes", "relations", "provenance", "components"):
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
