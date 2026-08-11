"""Provenance candidate 机械完整性检查（GOAL-EMH-3 §10 Provenance Construction）。

检查对象 = Normalizer 装配出的 PROVENANCE candidate（CANDIDATE_ONLY，绝不直接
append）。覆盖 P1-P5 的机械部分：

- P1: schema required 9 字段全部存在（provenance_id / source_type / source_ref /
  captured_at / authority_level / claim_domain / verification_status /
  room_scope / schema_version）；
- P2: 来源字段与 envelope 机械一致（source_type / source_ref / source_revision /
  content_hash == source_content_hash）；
- P3: room_scope == 已准入的 room_id；
- P4: authority 四元组显式存在且枚举合法（authority_level / claim_domain /
  verification_status 全部非空）；
- P5: 确定性派生（相同 envelope -> 相同 provenance_id）由 Normalizer 保证，
  测试通过两次 normalize 比对验证（此处不重算 seed）。

失败抛 ProvenanceCheckError（写入前 REJECT）。
"""

PROVENANCE_REQUIRED_FIELDS = (
    "provenance_id", "source_type", "source_ref", "captured_at", "authority_level",
    "claim_domain", "verification_status", "room_scope", "schema_version",
)

AUTHORITY_LEVELS = (
    "OPERATIONAL_PRIMARY", "OPERATIONAL_SECONDARY", "AUTHORITATIVE_RULING",
    "DOCUMENTED_MEMORY", "AGENT_INTERPRETATION", "EXTERNAL_REFERENCE", "SYNTHETIC",
)
CLAIM_DOMAINS = ("RUNTIME", "POLICY", "SOURCE", "INTERPRETATION")
VERIFICATION_STATUSES = ("VERIFIED", "UNVERIFIED", "PARTIAL", "FAILED", "SYNTHETIC")


class ProvenanceCheckError(ValueError):
    """provenance candidate 机械检查失败（写入前 REJECT）。"""


def check_provenance_entity(prov, envelope, room_id):
    """P1-P4 机械完整性检查；通过返回 prov（不修改）。"""
    if not isinstance(prov, dict):
        raise ProvenanceCheckError("provenance candidate 必须为对象")
    # P1: 9 required 字段
    missing = [f for f in PROVENANCE_REQUIRED_FIELDS if f not in prov]
    if missing:
        raise ProvenanceCheckError("provenance candidate 缺 required 字段: %s" % missing)
    # 枚举合法（P4 的枚举部分）
    if prov["authority_level"] not in AUTHORITY_LEVELS:
        raise ProvenanceCheckError(
            "authority_level 非法: %r（P4 四元组必须显式合法）" % (prov["authority_level"],))
    if prov["claim_domain"] not in CLAIM_DOMAINS:
        raise ProvenanceCheckError("claim_domain 非法: %r" % (prov["claim_domain"],))
    if prov["verification_status"] not in VERIFICATION_STATUSES:
        raise ProvenanceCheckError(
            "verification_status 非法: %r" % (prov["verification_status"],))
    if prov["schema_version"] != "0.1":
        raise ProvenanceCheckError(
            "schema_version 非法: %r（frozen v0.1）" % (prov["schema_version"],))
    # P2: 来源字段与 envelope 机械一致（杜绝 normalizer 篡改来源 identity）
    if prov["source_type"] != envelope["source_type"]:
        raise ProvenanceCheckError(
            "source_type 与 envelope 不一致: %r != %r"
            % (prov["source_type"], envelope["source_type"]))
    if prov["source_ref"] != envelope["source_ref"]:
        raise ProvenanceCheckError("source_ref 与 envelope 不一致")
    if prov.get("source_revision") != envelope.get("source_revision"):
        raise ProvenanceCheckError("source_revision 与 envelope 不一致")
    if prov.get("content_hash") != envelope["source_content_hash"]:
        raise ProvenanceCheckError("content_hash 必须等于 envelope.source_content_hash")
    if prov["captured_at"] != envelope["received_at"]:
        raise ProvenanceCheckError("captured_at 必须等于 envelope.received_at")
    # P3: room_scope == 已准入 room
    if prov["room_scope"] != room_id:
        raise ProvenanceCheckError(
            "room_scope %r 与准入 room %r 不一致" % (prov["room_scope"], room_id))
    return prov
