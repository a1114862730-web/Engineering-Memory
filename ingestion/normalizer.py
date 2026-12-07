"""Normalizer：envelope + 准入 Room -> CANDIDATE_ONLY canonical entities（GOAL-EMH-3 §10）。

产出两类 candidate（绝不直接 append；CANDIDATE_ONLY）：
1. PROVENANCE entity：来源 identity 机械映射自 envelope（source_type /
   source_ref / source_revision / content_hash / captured_at），
   authority 四元组（authority_level / claim_domain / verification_status）
   显式决定——调用方可传入，缺省用与 readmodel_fixture_world 既有事实对齐的
   默认映射表（receipt 记录 used_default）；
2. MEMORY entity：claim 显式传入（调用方提取），引用该 provenance；
   promotion_state=LOCAL（GLOBAL promotion 禁用）；不自动 supersession。

确定性：candidate ID = prefix + deterministic_ulid( SHA-256(JCS({source_content_hash,
entity_type, index})) )（ingestion/ids.py）——同一 envelope 同一槽位永远同一 ID
（D4 review packet deterministic / P5 机械可核对）。
"""
from runtime.jcs import canonical_json

from .ids import deterministic_entity_id
from .provenance_check import check_provenance_entity
from .sensitivity import SECRET_BLOCKED, SensitivityClassifier

SCHEMA_VERSION = "0.1"

# authority 四元组默认映射（与 readmodel_fixture_world 既有事实对齐；
# 显式传入时以显式值为准，默认值仅作 documented default）
AUTHORITY_LEVEL_BY_SOURCE_TYPE = {
    "GIT_COMMIT": "OPERATIONAL_PRIMARY",
    "GIT_FILE": "OPERATIONAL_PRIMARY",
    "TEST_RESULT": "OPERATIONAL_PRIMARY",
    "RUNTIME_RECEIPT": "OPERATIONAL_PRIMARY",
    "POWERSHELL_FACT": "OPERATIONAL_PRIMARY",
    "USER_RULING": "AUTHORITATIVE_RULING",
    "AGENT_REPORT": "OPERATIONAL_SECONDARY",
    "CHAT_RECORD": "OPERATIONAL_SECONDARY",
    "DOCUMENT": "DOCUMENTED_MEMORY",
    "EXTERNAL_SOURCE": "EXTERNAL_REFERENCE",
    "SYNTHETIC_FIXTURE": "SYNTHETIC",
}
CLAIM_DOMAIN_BY_SOURCE_TYPE = {
    "GIT_COMMIT": "RUNTIME",
    "GIT_FILE": "SOURCE",
    "TEST_RESULT": "RUNTIME",
    "RUNTIME_RECEIPT": "RUNTIME",
    "POWERSHELL_FACT": "RUNTIME",
    "USER_RULING": "POLICY",
    "AGENT_REPORT": "INTERPRETATION",
    "CHAT_RECORD": "INTERPRETATION",
    "DOCUMENT": "SOURCE",
    "EXTERNAL_SOURCE": "INTERPRETATION",
    "SYNTHETIC_FIXTURE": "RUNTIME",
}
VERIFICATION_STATUS_BY_SOURCE_TYPE = {
    "GIT_COMMIT": "VERIFIED",
    "GIT_FILE": "VERIFIED",
    "TEST_RESULT": "VERIFIED",
    "RUNTIME_RECEIPT": "VERIFIED",
    "POWERSHELL_FACT": "VERIFIED",
    "USER_RULING": "VERIFIED",
    "AGENT_REPORT": "UNVERIFIED",
    "CHAT_RECORD": "UNVERIFIED",
    "DOCUMENT": "UNVERIFIED",
    "EXTERNAL_SOURCE": "UNVERIFIED",
    "SYNTHETIC_FIXTURE": "SYNTHETIC",
}


class NormalizerError(ValueError):
    """normalize 失败（candidate 装配阶段 REJECT）。"""


def candidate_seed_text(envelope, entity_type, index):
    """确定性 seed：JCS({source_content_hash, entity_type, index})。"""
    return canonical_json({
        "source_content_hash": envelope["source_content_hash"],
        "entity_type": entity_type,
        "index": index,
    })


def provenance_candidate_id(envelope):
    return deterministic_entity_id("PROV-", candidate_seed_text(envelope, "PROVENANCE", 0))


def memory_candidate_id(envelope):
    return deterministic_entity_id("MEM-", candidate_seed_text(envelope, "MEMORY", 0))


class NormalizeResult:
    """normalize 产出：provenance / memory 两个 candidate + 元信息。"""

    def __init__(self, provenance, memory, authority_decided,
                 additional_provenance=None):
        self.provenance = provenance
        self.memory = memory
        self.additional_provenance = list(additional_provenance or [])
        # candidates 顺序固定：主 PROVENANCE -> 附件 PROVENANCE（hash 排序）
        # -> MEMORY；同一 approval/checkpoint 内提交。
        self.candidates = ([('PROVENANCE', provenance)]
                           + [('PROVENANCE', item)
                              for item in self.additional_provenance]
                           + [('MEMORY', memory)])
        self.authority_decided = authority_decided  # {field: (value, used_default)}


class Normalizer:
    """envelope + room -> CANDIDATE_ONLY entities（纯装配，不触碰 Journal）。"""

    def __init__(self, classifier=None):
        self._classifier = classifier if classifier is not None else SensitivityClassifier()

    def normalize(self, envelope, room_entity, *, claim_text, memory_type="FACT",
                  confidence="MEDIUM", authority_level=None, claim_domain=None,
                  verification_status=None, sensitivity_class=None,
                  observed_at=None, valid_from=None, valid_to=None,
                  summary=None, topics=("ingested",), additional_envelopes=()):
        """装配 PROVENANCE + MEMORY candidate。

        必填：claim_text（非空，调用方提取的 claim 陈述）。
        可选覆盖：authority_level / claim_domain / verification_status /
        sensitivity_class（显式四元组/敏感裁定）；缺省按文档化默认映射。
        """
        env = envelope
        room_id = room_entity["room_id"]
        if not (isinstance(claim_text, str) and claim_text.strip()):
            raise NormalizerError("claim_text 必须为非空字符串")
        if memory_type not in ("FACT", "POLICY", "EVENT", "SUMMARY", "LESSON", "HYPOTHESIS"):
            raise NormalizerError("memory_type 非法: %r" % (memory_type,))
        if confidence not in ("HIGH", "MEDIUM", "LOW", "UNKNOWN"):
            raise NormalizerError("confidence 非法: %r" % (confidence,))

        # ---- authority 四元组显式决定（缺省记录 used_default）-----------------
        def decide(source_envelope):
            values = {}
            for field, value, table in (
                    ("authority_level", authority_level, AUTHORITY_LEVEL_BY_SOURCE_TYPE),
                    ("claim_domain", claim_domain, CLAIM_DOMAIN_BY_SOURCE_TYPE),
                    ("verification_status", verification_status,
                     VERIFICATION_STATUS_BY_SOURCE_TYPE)):
                if value is not None:
                    values[field] = (value, False)
                else:
                    values[field] = (table[source_envelope["source_type"]], True)
            return values

        decided = decide(env)

        # ---- PROVENANCE candidate（来源 identity 机械映射自 envelope）---------
        def build_provenance(source_envelope, source_decided):
            prov_entity = {
            "provenance_id": provenance_candidate_id(source_envelope),
            "source_type": source_envelope["source_type"],
            "source_ref": source_envelope["source_ref"],
            "source_locator": None,
            "source_revision": source_envelope.get("source_revision"),
            "source_timestamp": None,
            "captured_at": source_envelope["received_at"],
            "authority_level": source_decided["authority_level"][0],
            "claim_domain": source_decided["claim_domain"][0],
            "verification_status": source_decided["verification_status"][0],
            "content_hash": source_envelope["source_content_hash"],
            "room_scope": room_id,
            "notes": "ingestion:%s producer:%s adapter:%s@%s" % (
                source_envelope["ingestion_id"], source_envelope["producer"],
                source_envelope["adapter_id"], source_envelope["adapter_version"]),
            "schema_version": SCHEMA_VERSION,
            "extensions": {},
            }
            check_provenance_entity(
                prov_entity, source_envelope, room_id)  # P1-P4 机械检查
            return prov_entity

        prov = build_provenance(env, decided)
        additional = []
        ordered_additional = sorted(
            list(additional_envelopes or ()),
            key=lambda item: (item["source_content_hash"], item["ingestion_id"]))
        for attached in ordered_additional:
            additional.append(build_provenance(attached, decide(attached)))

        # ---- MEMORY candidate（引用该 provenance；promotion 本地化）-----------
        verification = decided["verification_status"][0]
        if sensitivity_class is None:
            claim_sensitivity, _ = self._classifier.classify(
                claim_text, hint=env.get("sensitivity_hint"),
                source_type=env["source_type"])
            if claim_sensitivity == SECRET_BLOCKED:
                raise NormalizerError(
                    "SECRET_BLOCKED: unclassified claim failed sensitivity gate")
            effective_sensitivity_class = \
                self._classifier.canonical_sensitivity(claim_sensitivity)
        else:
            # An explicit value is the upstream source-security decision.  The
            # claim may be a synthesized rendering of that already-classified
            # source and is not raw external material.
            effective_sensitivity_class = sensitivity_class

        mem = {
            "memory_id": memory_candidate_id(env),
            "room_id": room_id,
            "memory_type": memory_type,
            "claim": claim_text.strip(),
            "summary": summary,
            "topics": list(topics) if topics else ["ingested"],
            "status": "ACTIVE",                      # 新摄入实体；不自动 supersession
            "freshness_status": "FRESH" if verification == "VERIFIED" else "UNKNOWN",
            "confidence": confidence,
            "authority_scope": room_entity.get("authority_scope") or "ROOM",
            "valid_from": valid_from,
            "valid_to": valid_to,
            "observed_at": observed_at or env["received_at"],
            "created_at": env["received_at"],
            "last_verified_at": None,
            "stale_since": None,
            "derived_from": [],
            "related_entities": [],
            "provenance_refs": ([prov["provenance_id"]]
                                + [item["provenance_id"] for item in additional]),
            "promotion_state": "LOCAL",              # GLOBAL promotion 禁用
            "sensitivity_class": effective_sensitivity_class,
            "schema_version": SCHEMA_VERSION,
            "extensions": {},
        }
        return NormalizeResult(prov, mem, decided, additional)
