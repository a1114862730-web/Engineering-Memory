"""Explicit Approval Audit（GOAL-EMH-3 G3 / GOAL-EMH-4 §21）：review packet 确定性绑定。

每个真实 COMMIT receipt 必须能机械回答 G3 三问：
  who approved?    -> receipt.approval.approved_by
  when approved?   -> receipt.approval.approved_at
  what was approved? -> receipt.approval.review_packet_digest（绑定 specific
  review packet，含 candidate_digest 的 normalized packet identity）

Approval Binding（G3）：
- review_packet_digest = JCS-SHA256(确定性 review packet 子集)；
- dry_run 产出 digest R 并存入 receipt；approve 必须绑定同一 digest；
- commit 时重算 digest，与已批准 digest 不一致 -> APPROVAL_STALE（zero append），
  必须重新 dry-run / approve。

review packet 子集（确定性，键序由 JCS 保证）：
  {review_packet_version, ingestion_id, source_content_hash, requested_room_id,
   admission{decision, room_id}, sensitivity{class},
   adapter{adapter_id, adapter_version, source_type, source_ref, source_revision,
           source_size, authority/claim-domain proposal}（GOAL-EMH-4 §21：
   reviewer 无需根据 opaque ingestion_id 猜来源）, git{commit_sha,
   relative_path}（Git 来源时）,
   candidates[{entity_type, entity_id, entity_digest}], claim}
entity_digest = JCS-SHA256({entity_type, entity})（normalized packet identity）。
"""
from runtime.jcs import jcs_sha256_hex

REVIEW_PACKET_VERSION = "0.3"  # 0.3：GOAL-EMH-11 绑定附加 evidence envelopes

# 与 pipeline._ID_FIELD 对齐（避免循环 import，本地定义）
_ID_FIELD = {"PROVENANCE": "provenance_id", "MEMORY": "memory_id"}

# GOAL-EMH-4 §21：authority / claim-domain proposal（normalizer 默认映射值）
_AUTHORITY_PROPOSAL_FIELDS = ("authority_level", "claim_domain",
                              "verification_status")


def entity_digest(entity_type, entity):
    """单个 candidate 的确定性 digest（normalized packet identity）。"""
    return jcs_sha256_hex({"entity_type": entity_type, "entity": entity})


def candidate_digest(candidates):
    """candidates 全序（PROVENANCE -> MEMORY）的聚合 digest。"""
    return jcs_sha256_hex([
        {"entity_type": etype, "entity_digest": entity_digest(etype, entity)}
        for etype, entity in candidates])


def build_review_packet(envelope, prep):
    """prep（pipeline 全链校验结果）-> 确定性 review packet dict。

    prep 为鸭子类型 dict：{"admission", "sensitivity", "normalize",
    "normalize_params"}；normalize 为 NormalizeResult（candidates 有序列表）。
    GOAL-EMH-4 §21：adapter facts 必须展示（reviewer 不猜 opaque id）。
    """
    result = prep["normalize"]
    authority = prep.get("authority_decided") or result.authority_decided
    adapter = {
        "adapter_id": envelope["adapter_id"],
        "adapter_version": envelope["adapter_version"],
        "source_type": envelope["source_type"],
        "source_ref": envelope["source_ref"],
        "source_revision": envelope.get("source_revision"),
        "source_size": envelope["payload"]["source_byte_count"],
        "authority_proposal": {
            k: (authority.get(k, (None, False))[0])
            for k in _AUTHORITY_PROPOSAL_FIELDS},
    }
    packet = {
        "review_packet_version": REVIEW_PACKET_VERSION,
        "ingestion_id": envelope["ingestion_id"],
        "source_content_hash": envelope["source_content_hash"],
        "requested_room_id": envelope["requested_room_id"],
        "admission": {
            "decision": prep["admission"]["decision"],
            "room_id": prep["admission"]["room_id"],
        },
        "sensitivity": {"class": prep["sensitivity"]["class"]},
        "adapter": adapter,
        "candidates": [
            {"entity_type": etype, "entity_id": entity[_ID_FIELD[etype]],
             "entity_digest": entity_digest(etype, entity)}
            for etype, entity in result.candidates],
        "claim": prep["normalize_params"].get("claim_text"),
    }
    packet["attachments"] = [{
        "ingestion_id": item["ingestion_id"],
        "source_content_hash": item["source_content_hash"],
        "requested_room_id": item["requested_room_id"],
        "adapter": {
            "adapter_id": item["adapter_id"],
            "adapter_version": item["adapter_version"],
            "source_type": item["source_type"],
            "source_ref": item["source_ref"],
            "source_revision": item.get("source_revision"),
            "source_size": item["payload"]["source_byte_count"],
        },
    } for item in prep.get("additional_envelopes") or []]
    # §21 Git：resolved commit SHA + relative path 必须可展示（reviewer
    # 无需根据 opaque ingestion_id 猜来源）
    if envelope["source_type"] in ("GIT_COMMIT", "GIT_FILE"):
        packet["git"] = {
            "commit_sha": envelope.get("source_revision"),
            "relative_path": (envelope["payload"].get("source_filename")),
        }
    return packet


def review_packet_digest(packet):
    """review packet -> 绑定 digest（JCS-SHA256，确定性）。"""
    return jcs_sha256_hex(packet)
