"""EMH Protocol v1 conformance evaluator and policy-difference attribution.

This module evaluates platform-independent conformance vectors against EMH
Implementation #1 (Python) and provides deterministic policy-difference
attribution (`EMH_POLICY_DIFF_ATTRIBUTION_V1`).

Invariants:
- Pure read-only evaluation; never mutates Canonical, Candidate, or host state.
- Preserves frozen Canonical Schema v0.1 and permanent deny invariants.
- Distinguishes legitimate policy/trust profile divergence from protocol
  conformance violations.
"""
import json
from pathlib import Path

from runtime.jcs import JcsNumberDomainError, canonical_json, jcs_sha256_hex

from .epistemic import EpistemicIndex, entity_id_of, entity_type_of
from .policy import (
    OPERATIONAL_ACTIONS,
    PERMANENT_DENY_ACTIONS,
    PolicyEngine,
    READ_ACTIONS,
)
from .receipt_gateway import ReceiptGateway
from .receipt_schema import ReceiptValidationError, normalize_receipt


PROTOCOL_SPEC_VERSION = "EMH_PROTOCOL_V1"
POLICY_DIFF_ATTRIBUTION_VERSION = "EMH_POLICY_DIFF_ATTRIBUTION_V1"
_PROFILE_AXES = (
    "authority_impact",
    "authority_scope",
    "bound_confirmation",
    "delegation_mode",
    "evidence_complete",
    "relation_type",
)
_KNOWN_POLICY_ACTIONS = (
    READ_ACTIONS | OPERATIONAL_ACTIONS | frozenset({"candidate.approve", "relation.commit"})
)


def _normalize_profile(profile):
    raw = profile if isinstance(profile, dict) else {}
    scope = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
    authority_scope = raw.get("authority_scope")
    if authority_scope is None:
        authority_scope = scope.get("authority_scope")
    return {
        "delegation_mode": raw.get("delegation_mode", "CONFIRM_ON_HIGH_IMPACT"),
        "bound_confirmation": bool(raw.get("bound_confirmation", False)),
        "authority_scope": authority_scope,
        "evidence_complete": bool(raw.get("evidence_complete", True)),
        "authority_impact": raw.get("authority_impact", "ROUTINE"),
        "relation_type": raw.get("relation_type"),
    }


def compare_policy_outcomes(action, profile_a, decision_a, profile_b, decision_b):
    """Attribute policy outcome agreement or divergence across two implementations.

    Under identical inputs and identical policy/trust profiles, conforming
    implementations MUST produce identical decisions. Under differing policy or
    trust profiles, acceptance may diverge (ALLOW vs REQUIRE_CONFIRMATION), and
    the differing axes are explicitly attributed while verifying permanent
    protocol invariants remain intact.
    """
    norm_a = _normalize_profile(profile_a)
    norm_b = _normalize_profile(profile_b)
    is_permanent_deny = (
        action in PERMANENT_DENY_ACTIONS or str(action).startswith("direct_")
    )
    is_unknown_action = (
        not is_permanent_deny and action not in _KNOWN_POLICY_ACTIONS
    )

    differing_axes = sorted(
        axis for axis in _PROFILE_AXES if norm_a.get(axis) != norm_b.get(axis)
    )
    same_decision = decision_a == decision_b

    invariant_violation = (
        (is_permanent_deny and (decision_a != "DENY" or decision_b != "DENY"))
        or (is_unknown_action and (decision_a != "DENY" or decision_b != "DENY"))
    )

    if invariant_violation:
        difference_class = "PROTOCOL_CONFORMANCE_VIOLATION"
        invariant_preserved = False
    elif same_decision:
        difference_class = "EQUIVALENT"
        invariant_preserved = True
    elif not differing_axes:
        difference_class = "PROTOCOL_CONFORMANCE_VIOLATION"
        invariant_preserved = False
    elif "bound_confirmation" in differing_axes:
        difference_class = "TRUST_BOUNDARY_DIVERGENCE"
        invariant_preserved = True
    else:
        difference_class = "POLICY_PROFILE_DIVERGENCE"
        invariant_preserved = True

    return {
        "attribution_version": POLICY_DIFF_ATTRIBUTION_VERSION,
        "action": action,
        "same_decision": same_decision,
        "difference_class": difference_class,
        "protocol_invariant_preserved": invariant_preserved,
        "differing_axes": differing_axes,
        "impl_a": {**norm_a, "decision": decision_a},
        "impl_b": {**norm_b, "decision": decision_b},
    }


class _GraphCanonicalAdapter:
    """Minimal read-only in-memory adapter over a neutral entity list."""

    def __init__(self, entities):
        self._by_id = {}
        self._by_type = {}
        for entity in entities or ():
            if not isinstance(entity, dict):
                continue
            eid = entity_id_of(entity)
            etype = entity_type_of(entity)
            if eid:
                self._by_id[eid] = entity
            self._by_type.setdefault(etype, []).append(entity)

    def get_entity(self, entity_id):
        return self._by_id.get(entity_id)

    def entities_by_type(self, entity_type):
        return list(self._by_type.get(entity_type, ()))


def _eval_jcs_vector(vec):
    vid = vec["id"]
    if "input_unsafe_int_str" in vec:
        value = int(vec["input_unsafe_int_str"])
    else:
        value = vec.get("input")
    if vec.get("expect_ok"):
        try:
            canon = canonical_json(value)
            digest = jcs_sha256_hex(value)
        except Exception as exc:
            return "%s: unexpected error %s: %s" % (vid, type(exc).__name__, exc)
        if "expected_canonical" in vec and canon != vec["expected_canonical"]:
            return "%s: canonical mismatch: got %r expected %r" % (
                vid, canon, vec["expected_canonical"])
        if "expected_sha256" in vec and digest != vec["expected_sha256"]:
            return "%s: sha256 mismatch: got %r expected %r" % (
                vid, digest, vec["expected_sha256"])
        return None
    try:
        canonical_json(value)
    except JcsNumberDomainError:
        expected_code = vec.get("expected_error_code")
        if expected_code and expected_code != "JCS_NUMERIC_DOMAIN_ERROR":
            return "%s: error code mismatch: got JCS_NUMERIC_DOMAIN_ERROR expected %r" % (
                vid, expected_code)
        return None
    except Exception as exc:
        return "%s: wrong exception type %s" % (vid, type(exc).__name__)
    return "%s: expected JCS rejection but succeeded" % vid


def _eval_receipt_vector(vec):
    vid = vec["id"]
    raw = vec.get("input")
    if vec.get("expect_ok"):
        try:
            normalized, digest = normalize_receipt(raw)
        except Exception as exc:
            return "%s: unexpected error %s: %s" % (vid, type(exc).__name__, exc)
        if "expected_receipt_id" in vec and normalized["receipt_id"] != vec["expected_receipt_id"]:
            return "%s: receipt_id mismatch: got %r expected %r" % (
                vid, normalized["receipt_id"], vec["expected_receipt_id"])
        if "expected_digest" in vec and digest != vec["expected_digest"]:
            return "%s: digest mismatch: got %r expected %r" % (
                vid, digest, vec["expected_digest"])
        for key, expected_val in (vec.get("expected_normalized_subset") or {}).items():
            if normalized.get(key) != expected_val:
                return "%s: normalized[%r] mismatch: got %r expected %r" % (
                    vid, key, normalized.get(key), expected_val)
        return None
    try:
        normalize_receipt(raw)
    except ReceiptValidationError as exc:
        expected_code = vec.get("expected_error_code")
        if expected_code and exc.code != expected_code:
            return "%s: error code mismatch: got %r expected %r" % (
                vid, exc.code, expected_code)
        return None
    except JcsNumberDomainError:
        expected_code = vec.get("expected_error_code")
        if expected_code and expected_code not in ("JCS_NUMERIC_DOMAIN_ERROR", "INVALID_FIELD"):
            return "%s: error code mismatch: got JCS_NUMERIC_DOMAIN_ERROR expected %r" % (
                vid, expected_code)
        return None
    return "%s: expected receipt validation error %r but succeeded" % (
        vid, vec.get("expected_error_code"))


def _eval_epistemic_vector(vec):
    vid = vec["id"]
    canon = _GraphCanonicalAdapter(vec.get("entities") or ())
    allowed = vec.get("allowed_rooms")
    index = EpistemicIndex.from_canonical(canon, allowed_rooms=allowed)
    target = canon.get_entity(vec["target_entity_id"])
    if target is None:
        return "%s: target entity %r missing from vector entities" % (
            vid, vec["target_entity_id"])
    assessment = index.assess_entity(target)
    exp = vec["expected"]
    actual = {
        "conclusion_readiness": assessment["conclusion_readiness"],
        "applicability_status": assessment["applicability"]["applicability_status"],
        "verification_summary": assessment["evidence_qualification"]["verification_summary"],
        "conflict_status": assessment["conflicts"]["conflict_status"],
        "auto_winner_selected": assessment["conflicts"]["auto_winner_selected"],
        "canonical_mutation": assessment["canonical_mutation"],
        "has_verified_evidence": assessment["evidence_qualification"]["has_verified_evidence"],
        "has_primary_or_ruling_evidence": assessment["evidence_qualification"]["has_primary_or_ruling_evidence"],
        "required_check_codes": [c["check_code"] for c in assessment["required_checks"]],
    }
    if "declared_applicability_scope" in exp:
        decl = assessment["applicability"].get("declared_applicability") or {}
        actual["declared_applicability_scope"] = decl.get("scope")
    for key, expected_val in exp.items():
        if actual.get(key) != expected_val:
            return "%s: epistemic %r mismatch: got %r expected %r" % (
                vid, key, actual.get(key), expected_val)
    return None


def _eval_effect_vector(vec):
    vid = vec["id"]
    actual = ReceiptGateway.classify_receipt_effect(vec["input"])
    for key, expected_val in vec["expected"].items():
        if actual.get(key) != expected_val:
            return "%s: effect %r mismatch: got %r expected %r" % (
                vid, key, actual.get(key), expected_val)
    return None


def _eval_policy_vector(vec):
    vid = vec["id"]
    engine = PolicyEngine(delegation_mode=vec.get("delegation_mode"))
    result = engine.evaluate(
        vec["action"],
        scope=vec.get("scope") or {},
        authority_impact=vec.get("authority_impact", "ROUTINE"),
        evidence_complete=vec.get("evidence_complete", True),
        relation_type=vec.get("relation_type"),
        bound_confirmation=bool(vec.get("bound_confirmation", False)),
    )
    if result["decision"] != vec["expected_decision"]:
        return "%s: decision mismatch: got %r expected %r" % (
            vid, result["decision"], vec["expected_decision"])
    if bool(result["confirmation_used"]) != bool(vec["expected_confirmation_used"]):
        return "%s: confirmation_used mismatch: got %r expected %r" % (
            vid, result["confirmation_used"], vec["expected_confirmation_used"])
    return None


def _eval_policy_diff_vector(vec):
    vid = vec["id"]
    action = vec["action"]
    prof_a = _normalize_profile(vec["profile_a"])
    prof_b = _normalize_profile(vec["profile_b"])

    def _run(prof, explicit_decision):
        if explicit_decision is not None:
            return explicit_decision
        eng = PolicyEngine(delegation_mode=prof["delegation_mode"])
        scope = {"authority_scope": prof["authority_scope"]} if prof["authority_scope"] else {}
        return eng.evaluate(
            action,
            scope=scope,
            authority_impact=prof["authority_impact"],
            evidence_complete=prof["evidence_complete"],
            relation_type=prof["relation_type"],
            bound_confirmation=prof["bound_confirmation"],
        )["decision"]

    dec_a = _run(prof_a, vec.get("decision_a"))
    dec_b = _run(prof_b, vec.get("decision_b"))
    actual = compare_policy_outcomes(action, prof_a, dec_a, prof_b, dec_b)
    for key, expected_val in vec["expected"].items():
        if actual.get(key) != expected_val:
            return "%s: policy_diff %r mismatch: got %r expected %r" % (
                vid, key, actual.get(key), expected_val)
    return None


def run_conformance_vectors(vectors_source):
    """Run all neutral protocol conformance vector suites on Python EMH."""
    if isinstance(vectors_source, (str, Path)):
        payload = json.loads(Path(vectors_source).read_text(encoding="utf-8"))
    elif isinstance(vectors_source, dict):
        payload = vectors_source
    else:
        raise TypeError("vectors_source must be a path or dict")

    suites = (
        ("jcs_vectors", _eval_jcs_vector),
        ("receipt_vectors", _eval_receipt_vector),
        ("epistemic_vectors", _eval_epistemic_vector),
        ("effect_vectors", _eval_effect_vector),
        ("policy_vectors", _eval_policy_vector),
        ("policy_diff_vectors", _eval_policy_diff_vector),
    )
    failures = []
    suite_counts = {}
    total = 0
    for suite_name, evaluator in suites:
        items = payload.get(suite_name) or []
        suite_failed = 0
        for vec in items:
            total += 1
            err = evaluator(vec)
            if err is not None:
                suite_failed += 1
                failures.append({"suite": suite_name, "id": vec.get("id"), "error": err})
        suite_counts[suite_name] = {
            "total": len(items),
            "passed": len(items) - suite_failed,
            "failed": suite_failed,
        }

    return {
        "implementation": "python-emh-v1",
        "protocol_version": PROTOCOL_SPEC_VERSION,
        "vector_suite_version": payload.get("vector_suite_version"),
        "passed": total - len(failures),
        "failed": len(failures),
        "total": total,
        "suites": suite_counts,
        "failures": failures,
    }


def protocol_contract_summary():
    """Compact wire-safe summary of EMH_PROTOCOL_V1 for emh_write_contract."""
    return {
        "protocol_version": PROTOCOL_SPEC_VERSION,
        "canonical_schema_version": "0.1",
        "jcs_profile": {
            "standard": "RFC8785_SAFE_INTEGER_ONLY",
            "safe_int_min": -9007199254740991,
            "safe_int_max": 9007199254740991,
            "receipt_id_rule": "EFR- + uppercase(SHA256(JCS(normalized_without_receipt_id))[0:32])",
        },
        "error_precedence": [
            "INVALID_RECEIPT",
            "CALLER_ROOM_FORBIDDEN",
            "INVALID_FIELD",
            "MISSING_FIELD",
            "UNSUPPORTED_RECEIPT_VERSION",
            "INVALID_PROJECT",
            "TASK_IDENTITY_REQUIRED",
            "INVALID_ACTOR_ROLE",
            "INVALID_RECEIPT_TYPE",
            "INVALID_OUTCOME",
            "ROLE_GIT_CONFLICT",
            "INVALID_GOAL_NODE",
            "INVALID_APPLICABILITY_SCOPE",
            "INVALID_GOAL_LIFECYCLE_CORRECTION",
            "INPUT_TOO_LARGE",
            "RECEIPT_ID_DIGEST_MISMATCH",
        ],
        "policy_difference_attribution": {
            "version": POLICY_DIFF_ATTRIBUTION_VERSION,
            "classes": [
                "EQUIVALENT",
                "POLICY_PROFILE_DIVERGENCE",
                "TRUST_BOUNDARY_DIVERGENCE",
                "PROTOCOL_CONFORMANCE_VIOLATION",
            ],
            "permanent_invariants_never_overridden": [
                "PERMANENT_DENY_ACTIONS",
                "CALLER_ROOM_FORBIDDEN",
                "AUTO_WINNER_SELECTED_FALSE",
                "FACT_RECORDING_DOES_NOT_GRANT_ACTION_PERMISSION",
            ],
        },
        "conformance_cli": "emh protocol-conformance --vectors <path>",
        "standalone_spec_docs": [
            "protocol/v1/EMH_PROTOCOL_SPEC_V1.md",
            "protocol/v1/INTEGRATOR_QUICKSTART.md",
            "protocol/v1/conformance/vectors_v1.json",
        ],
    }
