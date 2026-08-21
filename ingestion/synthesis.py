"""Deterministic Package-2 synthesis from attributed engineering materials."""
import json
import re
from dataclasses import dataclass
from datetime import date

from runtime.jcs import canonical_json, jcs_sha256_hex

HANDOFF_FIELDS = (
    "current_goal", "current_state", "git_facts", "completed", "unresolved",
    "next_route", "constraints", "decisions", "what_happened", "why",
    "evidence_refs", "friction_and_adaptation", "superseded",
)
_ALIASES = {
    "current goal": "current_goal", "current_goal": "current_goal",
    "what happened": "what_happened", "what_happened": "what_happened",
    "current state": "current_state", "current_state": "current_state",
    "git facts": "git_facts", "git_facts": "git_facts",
    "completed": "completed", "decisions": "decisions", "why": "why",
    "evidence refs": "evidence_refs", "evidence_refs": "evidence_refs",
    "friction and adaptation": "friction_and_adaptation",
    "friction_and_adaptation": "friction_and_adaptation",
    "superseded": "superseded", "constraints": "constraints",
    "unresolved": "unresolved", "next route": "next_route",
    "next_route": "next_route",
}
_LABELS = {
    "current_goal": "Current goal", "current_state": "Current state",
    "git_facts": "Current Git facts",
    "what_happened": "What happened",
    "completed": "Completed", "decisions": "Decisions", "why": "Why",
    "evidence_refs": "Verification evidence",
    "friction_and_adaptation": "Friction and adaptation",
    "superseded": "Superseded references", "constraints": "Constraints",
    "unresolved": "Unresolved", "next_route": "Next route",
}
MAX_SYNTHESIS_CLAIM_CHARS = 16000
MAX_METADATA_VALUE_CHARS = 2048
MAX_CONTENT_ALTERNATIVES = 8
MAX_OBSERVATION_VALUE_CHARS = 640
MAX_ASSIGNMENT_CONFLICTS = 16
_FIELD_CLAIM_BUDGETS = {
    "current_goal": 1400, "current_state": 1800, "git_facts": 1400,
    "completed": 1200, "unresolved": 1200, "next_route": 1200,
    "constraints": 1400, "decisions": 1000, "what_happened": 700,
    "why": 500, "evidence_refs": 600,
    "friction_and_adaptation": 500, "superseded": 400,
}
MAX_OBSERVATION_CLAIM_CHARS = 900

_HEADING_PATTERNS = (
    ("current_goal", ("current goal", "active goal", "当前目标", "当前任务目标")),
    ("current_state", ("current state", "current facts",
                       "current authoritative state", "当前状态", "当前事实",
                       "当前权威状态", "当前交班事实", "当前阶段",
                       "当前授权状态", "current authorization")),
    ("git_facts", ("current head", "current revision", "git revision",
                   "当前 head", "当前修订", "当前版本")),
    ("unresolved", ("unresolved", "open issue", "尚未完成", "当前未完成",
                    "未完成", "未解决", "待解决", "未完成能力", "遗留问题")),
    ("completed", ("completed", "已完成", "完成能力", "稳定能力")),
    ("next_route", ("next route", "immediate next", "下一路线", "下一主线",
                    "下一步路线", "当前路线")),
    ("constraints", ("constraints", "safety boundary", "authorization",
                     "安全边界", "永久安全边界", "当前约束", "数据约束",
                     "当前历史风险", "current historical risk",
                     "禁止路线", "风险边界", "保护架构")),
    ("decisions", ("decisions", "decision", "决策")),
    ("why", ("why", "reason", "理由", "原因")),
    ("evidence_refs", ("evidence refs", "verification evidence", "证据")),
)
_HISTORICAL_HEADING_MARKERS = (
    "historical", "history", "历史", "旧锚", "旧任务", "旧阶段",
)
_SOURCE_PRIORITY = {
    "CHAT_RECORD": 0, "AGENT_REPORT": 1, "GIT_COMMIT": 2,
    "TEST_RESULT": 3, "DOCUMENT": 4, "GIT_FILE": 5,
}
_STRUCTURED_CURRENT_PRIORITY = -1
MAX_COLLECTION_ALTERNATIVES = 16
_STRUCTURED_FIELD_KEYS = {
    "current_goal": "current_goal",
    "current_state": "current_state",
    "state": "current_state",
    "next_route": "next_route",
    "next_action": "next_route",
    "current_head": "git_facts",
    "git_revision": "git_facts",
    "revision": "git_facts",
    "completed": "completed",
    "unresolved": "unresolved",
    "constraints": "constraints",
}
_SINGLETON_CURRENT_FIELDS = frozenset({
    "current_goal", "current_state", "git_facts", "next_route",
})
_COLLECTION_FIELDS = frozenset({
    "completed", "unresolved", "constraints", "evidence_refs",
    "friction_and_adaptation", "superseded",
})
_NEGATIVE_CONSTRAINT_VALUES = frozenset({
    "NOT_AUTHORIZED", "NOT_ACTIVATED", "NOT_PERFORMED",
})


class SynthesisError(ValueError):
    """Safe deterministic synthesis failure."""


@dataclass
class SynthesisResult:
    claim: str
    metadata: dict
    material_set_digest: str


def _values(value):
    if value is None:
        return []
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_values(item))
        return out
    if isinstance(value, dict):
        return [canonical_json(value)]
    text = str(value).strip()
    return [text] if text else []


def _parse_json(text):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    found = {}
    assignments = {}
    for key, item in value.items():
        normalized = _ALIASES.get(str(key).strip().lower())
        if normalized:
            found.setdefault(normalized, []).extend(_values(item))
        elif str(key).strip().lower() == "assignments" and isinstance(item, dict):
            for assignment_key, assignment_value in item.items():
                values = _values(assignment_value)
                if values:
                    assignments[str(assignment_key).strip().lower()] = values
    if not found and not assignments:
        return None
    return found, assignments


def _normalized_heading(value):
    text = value.strip().lower().replace("_", " ")
    text = re.sub(r"^\d+(?:\.\d+)*[.)、：:]\s*", "", text)
    return re.sub(r"\s+", " ", text)


def _heading_field(value):
    normalized = _normalized_heading(value)
    exact = _ALIASES.get(normalized)
    if exact:
        return exact
    for field, patterns in _HEADING_PATTERNS:
        if any(pattern in normalized for pattern in patterns):
            return field
    return None


def _is_historical_heading(value):
    normalized = _normalized_heading(value)
    return any(marker in normalized
               for marker in _HISTORICAL_HEADING_MARKERS)


def _heading_date(value):
    patterns = (
        (r"(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)",
         "DAY"),
        (r"(?<!\d)((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日", "DAY"),
        (r"(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})(?![-/.\d])", "MONTH"),
        (r"(?<!\d)((?:19|20)\d{2})年(\d{1,2})月", "MONTH"),
        (r"(?<!\d)((?:19|20)\d{2})(?!\d)", "YEAR"),
    )
    for pattern, precision in patterns:
        match = re.search(pattern, value)
        if not match:
            continue
        year = int(match.group(1))
        month = int(match.group(2)) if match.lastindex >= 2 else 1
        day = int(match.group(3)) if match.lastindex >= 3 else 1
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None
        if precision == "DAY":
            label = parsed.isoformat()
        elif precision == "MONTH":
            label = "%04d-%02d" % (year, month)
        else:
            label = "%04d" % year
        return {"key": (year, month, day), "precision": precision,
                "label": label}
    return None


def _looks_like_snapshot_date(value):
    normalized = _normalized_heading(value)
    return bool(
        re.search(r"\b(?:19|20)[0-9x?]{2}\b", normalized)
        or re.search(r"\b(?:fy\s*[0-9x?]+|q[1-4x?]|spring|summer|"
                     r"autumn|fall|winter)\b", normalized)
        or any(marker in normalized for marker in ("季度", "年度", "年份")))


def _new_markdown_section(title=None, inherited_date=None):
    field = _heading_field(title) if title is not None else None
    historical = bool(title is not None and field is None
                      and _is_historical_heading(title))
    heading_date = _heading_date(title or "")
    return {
        "field": field,
        "date": heading_date or inherited_date,
        "date_like": bool(
            heading_date or inherited_date
            or _looks_like_snapshot_date(title or "")),
        "historical": historical,
        "values": [],
        "structured": {},
        "derived": {},
    }


def _clean_structured_value(value):
    cleaned = value.strip()
    if (len(cleaned) >= 2 and cleaned[0] == cleaned[-1]
            and cleaned[0] in ('"', "'")):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _structured_binding(line):
    match = re.match(
        r"^\s*([A-Za-z0-9][A-Za-z0-9_-]*)\s*:\s*(.*?)\s*$", line)
    if not match:
        return None
    raw_key = match.group(1)
    key = raw_key.lower().replace("-", "_")
    value = _clean_structured_value(match.group(2))
    field = _STRUCTURED_FIELD_KEYS.get(key)
    if field is not None:
        return {"field": field, "key": raw_key, "value": value}
    upper = value.upper()
    constraint_key = (
        key == "research_only" or key.startswith("allow_")
        or any(marker in key for marker in (
            "authorization", "authority", "runtime_activation",
            "migration", "broker", "trading", "order", "account",
            "fund")))
    if (upper in _NEGATIVE_CONSTRAINT_VALUES
            or (constraint_key and upper in {
                "TRUE", "FALSE", "NONE", *_NEGATIVE_CONSTRAINT_VALUES})):
        rendered = value.lower() if upper in ("TRUE", "FALSE") else value
        return {"field": "constraints", "key": raw_key,
                "value": "%s=%s" % (raw_key, rendered)}
    return None


def _append_unique(target, value):
    cleaned = value.strip()
    if cleaned and cleaned not in target:
        target.append(cleaned)


def _append_structured(section, field, value):
    _append_unique(section["structured"].setdefault(field, []), value)


def _derive_state_facts(section, value):
    match = re.search(r"(?:^|_)AWAITING_([A-Z0-9_]+)$", value.upper())
    if not match:
        return
    route = match.group(1)
    _append_unique(section["derived"].setdefault("next_route", []), route)
    _append_structured(
        section, "unresolved", route.replace("_", " ").title())


def _append_natural_current_facts(section, line):
    waiting = re.search(
        r"(?:当前等待|awaiting)\s+([A-Za-z][A-Za-z0-9 _-]*?)"
        r"(?=[，,。.;；]|$)", line, re.IGNORECASE)
    if waiting:
        _append_structured(section, "unresolved", waiting.group(1))
    not_closed = re.search(
        r"(?:不是|not yet)\s+`?([A-Za-z0-9][A-Za-z0-9-]*)`?\s+CLOSED",
        line, re.IGNORECASE)
    if not not_closed:
        not_closed = re.search(
            r"`?([A-Za-z0-9][A-Za-z0-9-]*)`?\s+(?:is\s+)?"
            r"not yet\s+CLOSED", line, re.IGNORECASE)
    if not_closed:
        _append_structured(
            section, "unresolved",
            "%s not yet CLOSED" % not_closed.group(1))
    negative = re.search(
        r"\b([A-Za-z0-9][A-Za-z0-9_-]*)\s+(?:is\s+)?NOT\s+"
        r"(authorized|activated|performed)", line, re.IGNORECASE)
    if (negative and (re.search(r"[0-9_-]", negative.group(1))
                      is not None)):
        _append_structured(
            section, "constraints", "%s not %s" % (
                negative.group(1), negative.group(2).lower()))
    chinese_negative = re.search(
        r"([A-Za-z0-9][A-Za-z0-9_-]*)\s*(未授权|未激活|未执行|未迁移)",
        line)
    if (chinese_negative and (re.search(
            r"[0-9_-]", chinese_negative.group(1)) is not None)):
        labels = {"未授权": "not authorized", "未激活": "not activated",
                  "未执行": "not performed", "未迁移": "not migrated"}
        _append_structured(
            section, "constraints", "%s %s" % (
                chinese_negative.group(1), labels[chinese_negative.group(2)]))
    if (re.match(r"^\s*(?:no|禁止)\b", line, re.IGNORECASE)
            and re.search(r"\b(trading|broker|orders?|accounts?|funds?)\b",
                          line, re.IGNORECASE)):
        _append_structured(section, "constraints", line.strip())
    if re.search(
            r"(?:不连接券商|不接券商|不自动下单|不提交真实订单|"
            r"不读取真实交易账户|不影响真实资金|不进入实盘|"
            r"禁止[^。；;]*(?:交易|券商|下单))", line):
        _append_structured(section, "constraints", line.strip())


def _parse_markdown_with_info(text):
    root = _new_markdown_section()
    sections = [root]
    current = root
    heading_stack = []
    pending = None
    active_structured_field = None
    prohibition_mode = False
    info = {"historical_sections_omitted": 0,
            "unmapped_sections": 0,
            "recognized_current_sections_omitted": 0,
            "dated_snapshot_selections": [],
            "ambiguous_current_fields": [],
            "_structured_values": {}}
    for line in text.splitlines():
        heading = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            inherited_date = (heading_stack[-1][1]
                              if heading_stack else None)
            current = _new_markdown_section(title, inherited_date)
            heading_stack.append((level, current["date"]))
            sections.append(current)
            pending = None
            active_structured_field = None
            prohibition_mode = False
            if current["historical"]:
                info["historical_sections_omitted"] += 1
            elif current["field"] is None:
                info["unmapped_sections"] += 1
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            continue
        if current["historical"]:
            continue
        is_bullet = bool(re.match(r"^\s*[-*+]\s+", line))
        value = re.sub(r"^\s*[-*+]\s+", "", line).strip()
        label = value.rstrip(":").strip().lower()
        if current["field"] == "next_route":
            if label in ("immediate next action", "next action", "立即下一步"):
                pending = {"field": "next_route", "key": "next_action"}
                active_structured_field = None
                prohibition_mode = False
                continue
            if label in ("not", "do not", "禁止", "不得"):
                pending = None
                active_structured_field = "constraints"
                prohibition_mode = True
                continue

        binding = _structured_binding(line)
        if binding is not None:
            pending = None
            active_structured_field = None
            prohibition_mode = False
            if binding["value"]:
                _append_structured(
                    current, binding["field"], binding["value"])
                if binding["field"] == "current_state":
                    _derive_state_facts(current, binding["value"])
                if binding["field"] in _COLLECTION_FIELDS:
                    active_structured_field = binding["field"]
            else:
                pending = {"field": binding["field"],
                           "key": binding["key"]}
            continue

        if pending is not None:
            _append_structured(current, pending["field"], value)
            if pending["field"] == "current_state":
                _derive_state_facts(current, value)
            active_structured_field = (
                pending["field"] if pending["field"] in _COLLECTION_FIELDS
                else None)
            pending = None
            continue

        _append_natural_current_facts(current, value)
        if prohibition_mode and is_bullet:
            _append_structured(
                current, "constraints", "prohibited: %s" % value)
            continue
        if active_structured_field is not None and is_bullet:
            _append_structured(current, active_structured_field, value)
            continue
        if current["field"] is not None and not value.endswith(":"):
            _append_unique(current["values"], value)

    found = {}
    explicit_next_route = any(
        item["structured"].get("next_route") for item in sections)
    for field in HANDOFF_FIELDS:
        field_sections = []
        for item in sections:
            if item["historical"]:
                continue
            heading_values = item["values"] if item["field"] == field else []
            structured_values = list(item["structured"].get(field, []))
            if field == "next_route" and not explicit_next_route:
                for value in item["derived"].get(field, []):
                    _append_unique(structured_values, value)
            values = []
            for value in heading_values + structured_values:
                _append_unique(values, value)
            if values:
                field_sections.append({**item, "values": values,
                                       "selected_structured": structured_values})
        if not field_sections:
            continue
        selected = field_sections
        if len(field_sections) > 1 and any(
                item["date"] is not None or item["date_like"]
                for item in field_sections):
            comparable = [item for item in field_sections
                          if item["date"] is not None]
            if comparable:
                newest_key = max(item["date"]["key"]
                                 for item in comparable)
                selected = [item for item in comparable
                            if item["date"]["key"] == newest_key]
                omitted = len(field_sections) - len(selected)
                info["recognized_current_sections_omitted"] += omitted
                info["dated_snapshot_selections"].append({
                    "field": field,
                    "selected_date": selected[0]["date"]["label"],
                    "omitted_older_sections": omitted,
                })
                distinct = {canonical_json(item["values"])
                            for item in selected}
                if len(distinct) > 1:
                    info["ambiguous_current_fields"].append(field)
            else:
                info["ambiguous_current_fields"].append(field)
        for item in selected:
            found.setdefault(field, []).extend(item["values"])
            for value in item["selected_structured"]:
                _append_unique(
                    info["_structured_values"].setdefault(field, []), value)
    return found or None, info


def _parse_markdown(text):
    parsed, _ = _parse_markdown_with_info(text)
    return parsed


def _git_material_facts(text):
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    kind = document.get("material_kind")
    repository = document.get("repository_identity")
    if kind == "GIT_COMMIT" and isinstance(document.get("commit"), dict):
        commit = document["commit"]
        return {"git_facts": [
            "repository=%s; revision=%s" % (
                repository or "EVIDENCE_GAP",
                commit.get("commit_sha") or "EVIDENCE_GAP")]}
    if kind == "GIT_HISTORY" and isinstance(document.get("head_facts"), dict):
        head = document["head_facts"]
        return {"git_facts": [
            "repository=%s; revision=%s" % (
                repository or "EVIDENCE_GAP",
                head.get("head_sha") or "EVIDENCE_GAP")]}
    return None


def _bounded_text(value, limit):
    """Bound one accepted statement with an explicit deterministic marker."""
    if len(value) <= limit:
        return value, 0
    digest = jcs_sha256_hex(value)[:12]
    omitted = len(value) - limit
    marker = "\n[OMITTED %d chars; digest=%s]\n" % (omitted, digest)
    available = max(0, limit - len(marker))
    omitted = len(value) - available
    marker = "\n[OMITTED %d chars; digest=%s]\n" % (omitted, digest)
    available = max(0, limit - len(marker))
    head_chars = (available * 2) // 3
    tail_chars = available - head_chars
    bounded = value[:head_chars].rstrip() + marker
    if tail_chars:
        bounded += value[-tail_chars:].lstrip()
    return bounded[:limit], omitted


def _document_observation(text):
    headings = []
    lead_lines = []
    for line in text.splitlines():
        match = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", line)
        if not match:
            compact = line.strip()
            if (compact and not compact.startswith("```")
                    and not re.match(r"^[-:| ]+$", compact)
                    and compact not in lead_lines and len(lead_lines) < 8):
                lead_lines.append(compact)
            continue
        title = match.group(1).strip()
        if _heading_field(title) is None and _is_historical_heading(title):
            continue
        if title not in headings and len(headings) < 6:
            headings.append(title)
    parts = []
    if lead_lines:
        parts.append("lead: %s" % " | ".join(lead_lines))
    if headings:
        parts.append("headings: %s" % " | ".join(headings))
    value = "Document context: %s" % "; ".join(parts)
    return _bounded_text(value, MAX_OBSERVATION_VALUE_CHARS)[0]


def _content_entry(value, item, semantic_priority=None):
    bounded, omitted = _bounded_text(value, MAX_METADATA_VALUE_CHARS)
    source_priority = _SOURCE_PRIORITY.get(item.source_type, 99)
    if semantic_priority is not None:
        source_priority = min(source_priority, semantic_priority)
    entry = {
        "value": bounded, "source_ref": item.source_ref,
        "source_revision": item.source_revision,
        "source_content_hash": item.source_content_hash,
        "source_priority": source_priority,
    }
    if omitted:
        entry["value_bounded"] = True
        entry["omitted_chars"] = omitted
    return entry


def _limited_alternatives(entries):
    alternatives = _value_alternatives(entries)
    return (alternatives[:MAX_CONTENT_ALTERNATIVES],
            max(0, len(alternatives) - MAX_CONTENT_ALTERNATIVES))


def _limited_values(alternatives, limit=MAX_CONTENT_ALTERNATIVES):
    return (alternatives[:limit], max(0, len(alternatives) - limit))


def _render_section(label, alternatives, budget, omitted_alternatives=0):
    values = [item["value"] for item in alternatives]
    if len(values) == 1:
        block = "%s: %s" % (label, values[0])
    else:
        block = "%s:\n%s" % (
            label, "\n".join("- %s" % value for value in values))
    if omitted_alternatives:
        block += ("\n[OMITTED %d additional alternatives; provenance "
                  "is limited to aggregate source identities; individual "
                  "alternative-to-source attribution is not retained]"
                  % omitted_alternatives)
    return _bounded_text(block, budget)


class MemorySynthesizer:
    """Reconcile explicit material statements without causal invention."""

    def synthesize(self, materials, *, explicit_claim=None):
        if not materials:
            raise SynthesisError("NO_ACCEPTED_MATERIAL")
        ordered = sorted(materials, key=lambda item: (
            item.source_content_hash, item.source_ref,
            item.source_revision or ""))
        material_identity = [{
            "source_type": item.source_type,
            "source_ref": item.source_ref,
            "source_revision": item.source_revision,
            "source_content_hash": item.source_content_hash,
        } for item in ordered]
        material_set_digest = jcs_sha256_hex(material_identity)
        if explicit_claim is not None:
            claim = explicit_claim.strip()
            if not claim:
                raise SynthesisError("EXPLICIT_CLAIM_EMPTY")
            if len(claim) > MAX_SYNTHESIS_CLAIM_CHARS:
                raise SynthesisError("SYNTHESIS_OUTPUT_OVERSIZE")
            return SynthesisResult(
                claim=claim,
                material_set_digest=material_set_digest,
                metadata={
                    "synthesis_contract_version": "EMH_MEMORY_SYNTHESIS_V1",
                    "mode": "EXPLICIT_CLAIM",
                    "sources": material_identity,
                    "conflicts": [], "evidence_gaps": [],
                    "causality_inferred": False,
                })

        statements = {field: [] for field in HANDOFF_FIELDS}
        observations = []
        assignment_values = {}
        ambiguous_fields = set()
        content_bounds = {
            "claim_char_limit": MAX_SYNTHESIS_CLAIM_CHARS,
            "source_bodies_summarized": 0,
            "historical_sections_omitted": 0,
            "recognized_current_sections_omitted": 0,
            "dated_snapshot_selections": [],
            "ambiguous_current_fields": [],
            "value_chars_omitted": 0,
            "content_alternatives_omitted": 0,
            "background_alternatives_omitted": 0,
            "assignment_conflicts_omitted": 0,
            "claim_sections_bounded": [],
        }
        content_ordered = sorted(materials, key=lambda item: (
            _SOURCE_PRIORITY.get(item.source_type, 99),
            item.source_content_hash, item.source_ref,
            item.source_revision or ""))
        for item in content_ordered:
            try:
                text = item.exact_source_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SynthesisError("UNSUPPORTED_SOURCE_ENCODING") from exc
            parsed_git = _git_material_facts(text)
            parse_info = {
                "historical_sections_omitted": 0,
                "recognized_current_sections_omitted": 0,
                "dated_snapshot_selections": [],
                "ambiguous_current_fields": [],
                "_structured_values": {},
            }
            if parsed_git is not None:
                parsed, structured_assignments = parsed_git, {}
            else:
                parsed_json = _parse_json(text)
                if parsed_json is not None:
                    parsed, structured_assignments = parsed_json
                else:
                    parsed, parse_info = _parse_markdown_with_info(text)
                    structured_assignments = {}
            content_bounds["historical_sections_omitted"] += parse_info.get(
                "historical_sections_omitted", 0)
            content_bounds["recognized_current_sections_omitted"] += (
                parse_info.get("recognized_current_sections_omitted", 0))
            for selection in parse_info.get("dated_snapshot_selections", []):
                content_bounds["dated_snapshot_selections"].append({
                    **selection,
                    "source_ref": item.source_ref,
                    "source_content_hash": item.source_content_hash,
                })
            ambiguous_fields.update(
                parse_info.get("ambiguous_current_fields", []))
            if parsed or structured_assignments:
                structured_values = {
                    field: set(values) for field, values in
                    parse_info.get("_structured_values", {}).items()
                }
                for field, values in parsed.items():
                    for value in values:
                        semantic_priority = None
                        if (field != "git_facts"
                                and value in structured_values.get(field, ())):
                            semantic_priority = _STRUCTURED_CURRENT_PRIORITY
                        entry = _content_entry(
                            value, item, semantic_priority=semantic_priority)
                        content_bounds["value_chars_omitted"] += entry.get(
                            "omitted_chars", 0)
                        statements[field].append(entry)
                for key, values in structured_assignments.items():
                    for value in values:
                        entry = _content_entry(value, item)
                        content_bounds["value_chars_omitted"] += entry.get(
                            "omitted_chars", 0)
                        assignment_values.setdefault(key, []).append(entry)
            else:
                observation = _document_observation(text)
                if observation:
                    observations.append(_content_entry(observation, item))
                    content_bounds["source_bodies_summarized"] += 1

        conflicts = []
        statement_groups = {}
        statement_omitted = {}
        background_alternatives = {}
        current_fact_resolution = {}
        for field in HANDOFF_FIELDS:
            entries = statements[field]
            all_values = _value_alternatives(entries)
            conflict_alternatives = []
            if field in _SINGLETON_CURRENT_FIELDS:
                if all_values:
                    best_priority = all_values[0]["source_priority"]
                    selected = [item for item in all_values
                                if item["source_priority"] == best_priority]
                    background = [item for item in all_values
                                  if item["source_priority"] > best_priority]
                else:
                    best_priority = None
                    selected = []
                    background = []
                grouped, omitted = _limited_values(selected)
                retained_background, background_omitted = _limited_values(
                    background)
                if retained_background or background_omitted:
                    background_alternatives[field] = {
                        "alternatives": retained_background,
                        "omitted_alternative_count": background_omitted,
                    }
                content_bounds["background_alternatives_omitted"] += (
                    background_omitted)
                current_fact_resolution[field] = {
                    "selected_source_priority": best_priority,
                    "selected_alternative_count": len(selected),
                    "background_alternative_count": len(background),
                }
                conflict_alternatives = selected
            elif field in _COLLECTION_FIELDS:
                grouped, omitted = _limited_values(
                    all_values, MAX_COLLECTION_ALTERNATIVES)
            else:
                grouped, omitted = _limited_values(all_values)
                conflict_alternatives = (
                    all_values if field in ambiguous_fields
                    else _field_alternatives(entries))
            statement_groups[field] = grouped
            statement_omitted[field] = omitted
            content_bounds["content_alternatives_omitted"] += omitted
            if len(conflict_alternatives) > 1:
                conflict = {
                    "field": field,
                    "alternatives": conflict_alternatives[
                        :MAX_CONTENT_ALTERNATIVES],
                }
                omitted_conflicts = max(
                    0, len(conflict_alternatives)
                    - MAX_CONTENT_ALTERNATIVES)
                if omitted_conflicts:
                    conflict["omitted_alternative_count"] = omitted_conflicts
                    conflict["omitted_attribution"] = (
                        "AGGREGATE_SOURCE_IDENTITIES_ONLY")
                conflicts.append(conflict)
        assignment_conflict_count = 0
        for key, entries in sorted(assignment_values.items()):
            alternatives = _value_alternatives(entries)
            if len(alternatives) > 1:
                if assignment_conflict_count >= MAX_ASSIGNMENT_CONFLICTS:
                    content_bounds["assignment_conflicts_omitted"] += 1
                    continue
                conflict = {
                    "field": "assignment:%s" % key,
                    "alternatives": alternatives[:MAX_CONTENT_ALTERNATIVES],
                }
                omitted_conflicts = max(
                    0, len(alternatives) - MAX_CONTENT_ALTERNATIVES)
                if omitted_conflicts:
                    conflict["omitted_alternative_count"] = omitted_conflicts
                    conflict["omitted_attribution"] = (
                        "AGGREGATE_SOURCE_IDENTITIES_ONLY")
                conflicts.append(conflict)
                assignment_conflict_count += 1

        observation_groups, omitted_observations = _limited_alternatives(
            observations)
        content_bounds["content_alternatives_omitted"] += omitted_observations
        content_bounds["ambiguous_current_fields"] = sorted(ambiguous_fields)
        if content_bounds["content_alternatives_omitted"]:
            content_bounds["omitted_attribution"] = (
                "AGGREGATE_SOURCE_IDENTITIES_ONLY; INDIVIDUAL_"
                "ALTERNATIVE_TO_SOURCE_LINKS_NOT_RETAINED")

        conflicting_fields = {item["field"] for item in conflicts}
        conflicts_by_field = {item["field"]: item for item in conflicts}
        evidence_gaps = []
        lines = []
        for field in HANDOFF_FIELDS:
            alternatives = statement_groups[field]
            if not alternatives:
                continue
            if field in conflicting_fields:
                line = "%s: EVIDENCE_GAP (conflicting attributed sources)" \
                    % _LABELS[field]
                omitted = conflicts_by_field[field].get(
                    "omitted_alternative_count", 0)
                if omitted:
                    line += (" [OMITTED %d alternatives; aggregate source "
                             "identities remain, individual alternative-to-"
                             "source attribution is not retained]" % omitted)
                lines.append(line)
                evidence_gaps.append("conflicting_%s" % field)
                continue
            section, omitted_chars = _render_section(
                _LABELS[field], alternatives,
                _FIELD_CLAIM_BUDGETS[field], statement_omitted[field])
            lines.append(section)
            if omitted_chars:
                content_bounds["claim_sections_bounded"].append(field)
        if observation_groups:
            section, omitted_chars = _render_section(
                "Attributed observations", observation_groups,
                MAX_OBSERVATION_CLAIM_CHARS, omitted_observations)
            lines.append(section)
            if omitted_chars:
                content_bounds["claim_sections_bounded"].append(
                    "observations")
        for conflict in conflicts:
            if conflict["field"].startswith("assignment:"):
                lines.append("Structured %s: EVIDENCE_GAP (conflicting "
                             "attributed sources)" % conflict["field"])
                evidence_gaps.append("conflicting_%s" % conflict["field"])
        if content_bounds["assignment_conflicts_omitted"]:
            lines.append("Structured assignments: EVIDENCE_GAP "
                         "(additional conflicts omitted under budget)")
            evidence_gaps.append("bounded_assignment_conflicts")
        if not statements["current_state"]:
            evidence_gaps.append("current_state_not_explicit")
            lines.append("Current state: EVIDENCE_GAP (not explicitly supplied)")
        if not statements["why"]:
            evidence_gaps.append("causality_not_explicit")
        content_bounds["applied"] = any((
            content_bounds["source_bodies_summarized"],
            content_bounds["historical_sections_omitted"],
            content_bounds["recognized_current_sections_omitted"],
            content_bounds["value_chars_omitted"],
            content_bounds["content_alternatives_omitted"],
            content_bounds["background_alternatives_omitted"],
            content_bounds["assignment_conflicts_omitted"],
            content_bounds["claim_sections_bounded"],
        ))
        if content_bounds["applied"]:
            evidence_gaps.append("synthesis_content_bounded")
        if not lines:
            raise SynthesisError("NO_SYNTHESIZABLE_STATEMENT")
        claim = "\n".join(lines)
        if len(claim) > MAX_SYNTHESIS_CLAIM_CHARS:
            raise SynthesisError("SYNTHESIS_OUTPUT_OVERSIZE")
        metadata = {
            "synthesis_contract_version": "EMH_MEMORY_SYNTHESIS_V1",
            "mode": "DETERMINISTIC_RECONCILIATION",
            "sources": material_identity,
            "statements": statement_groups,
            "background_alternatives": background_alternatives,
            "current_fact_resolution": current_fact_resolution,
            "observations": observation_groups,
            "conflicts": conflicts,
            "evidence_gaps": sorted(set(evidence_gaps)),
            "content_bounds": content_bounds,
            "causality_inferred": False,
        }
        return SynthesisResult(claim=claim, metadata=metadata,
                               material_set_digest=material_set_digest)


def _entry_provenance(entry):
    return {
        "source_ref": entry["source_ref"],
        "source_revision": entry.get("source_revision"),
        "source_content_hash": entry["source_content_hash"],
    }


def _value_alternatives(entries):
    grouped = {}
    for entry in entries:
        group = grouped.setdefault(entry["value"], {
            "provenance": [], "priority": entry.get("source_priority", 99)})
        group["provenance"].append(_entry_provenance(entry))
        group["priority"] = min(
            group["priority"], entry.get("source_priority", 99))
    return [{
        "value": value,
        "source_priority": group["priority"],
        "sources": sorted({item["source_ref"] for item in provenance}),
        "provenance": sorted(provenance, key=lambda item: (
            item["source_ref"], item.get("source_revision") or "",
            item["source_content_hash"])),
    } for value, group in sorted(
        grouped.items(), key=lambda item: (item[1]["priority"], item[0]))
       for provenance in (group["provenance"],)]


def _field_alternatives(entries):
    """Group each source's full field value list before comparing alternatives."""
    by_source = {}
    for entry in entries:
        identity = (entry["source_ref"], entry.get("source_revision"),
                    entry["source_content_hash"])
        source = by_source.setdefault(identity, {
            "values": [], "priority": entry.get("source_priority", 99)})
        if entry["value"] not in source["values"]:
            source["values"].append(entry["value"])
        source["priority"] = min(
            source["priority"], entry.get("source_priority", 99))
    grouped = {}
    for identity, source in by_source.items():
        values = source["values"]
        value = values[0] if len(values) == 1 else list(values)
        key = canonical_json(value)
        alternative = grouped.setdefault(key, {
            "value": value, "provenance": [],
            "priority": source["priority"]})
        alternative["provenance"].append({
            "source_ref": identity[0], "source_revision": identity[1],
            "source_content_hash": identity[2]})
        alternative["priority"] = min(
            alternative["priority"], source["priority"])
    alternatives = []
    for key in sorted(grouped, key=lambda item: (
            grouped[item]["priority"], item)):
        alternative = grouped[key]
        provenance = sorted(alternative["provenance"], key=lambda item: (
            item["source_ref"], item.get("source_revision") or "",
            item["source_content_hash"]))
        alternatives.append({
            "value": alternative["value"],
            "source_priority": alternative["priority"],
            "sources": [item["source_ref"] for item in provenance],
            "provenance": provenance,
        })
    return alternatives
