"""The same text policy for publishing search documents and checking their contents."""

# §5 SEARCH_FIELD_POLICY：每类实体只索引下列 textual canonical 字段。
# 字段名与冻结 schema/v0.1/*.schema.json 的 properties 逐一对应（测试机械校验）。
# RELATION 冻结 schema 无自由文本字段（无 note），只索引关系类型与两端标识；
# PROMOTION 索引候选声明/理由与评审者/推广目标标识。
SEARCH_FIELD_POLICY = {
    "ROOM": ("title", "description", "project_id", "legacy_ids"),
    "MEMORY": ("claim", "summary", "topics"),
    "DECISION": ("title", "decision", "rationale", "alternatives_considered"),
    "INCIDENT": ("title", "description", "symptoms", "impact", "root_cause"),
    "PROVENANCE": ("source_ref", "source_locator", "source_revision", "notes", "legacy_refs"),
    "RELATION": ("relation_type", "from_entity_id", "to_entity_id"),
    "PROMOTION": ("candidate_claim", "reason", "promoted_entity_id", "reviewed_by"),
}

# 明确不索引（理由统一）：entity_digest（完整性字段）/ schema_version（常量）/
# 全部时间戳（created_at、valid_from/to、observed_at、last_verified_at、stale_since、
# decided_at、effective_from/to、reviewed_at、started_at、detected_at、resolved_at、
# captured_at、source_timestamp）/ 结构引用（room_id、parent_room_id、provenance_refs、
# evidence_refs、trigger_refs、related_*、derived_from、source_entity_refs、
# review_refs、cross_project_evidence、target_room_id）/ 枚举与状态常量（status、
# freshness_status、confidence、authority_scope、sensitivity_class、room_type、
# memory_type、severity、source_type、authority_level、claim_domain、
# verification_status、promotion_state、default_detail_search、
# catalog_discoverable、summary_readable）/ extensions（非 core 扩展槽）。

def extract_text(field, value):
    """Preserve existing list, null and empty string formatting."""
    if value is None:
        return None
    if isinstance(value, list):
        return " | ".join(str(x) for x in value) if value else None
    return str(value)


def search_text(entity_type, entity):
    parts = []
    for field in SEARCH_FIELD_POLICY[entity_type]:
        text = extract_text(field, entity.get(field))
        if text:
            parts.append(text)
    return "\n".join(parts)
