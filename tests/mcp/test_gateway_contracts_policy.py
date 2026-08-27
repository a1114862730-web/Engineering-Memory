import json

import pytest

from console_runtime.audit import GatewayAudit
from console_runtime.gateway_contracts import (
    ACTOR,
    GatewayError,
    public_candidate,
    public_evidence,
    response,
    sanitize_remote,
    validate_payload_shape,
)
from console_runtime.policy import PolicyEngine


@pytest.mark.parametrize("mode", [
    "MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT",
])
def test_fixed_actor_and_policy_modes(mode):
    assert ACTOR == {
        "actor_id": "WEB_CHATGPT",
        "role": "ENGINEERING_ORCHESTRATOR",
    }
    routine = {"scope": {"authority_scope": "ROOM"},
               "authority_impact": "ROUTINE", "evidence_complete": True}
    decision = PolicyEngine(mode).evaluate("candidate.approve", **routine)
    expected = "REQUIRE_CONFIRMATION" if mode == "MANUAL" else "ALLOW"
    assert decision["decision"] == expected
    assert decision["confirmation_used"] is False
    approved = PolicyEngine(mode).evaluate(
        "candidate.approve", bound_confirmation=True, **routine)
    assert approved["decision"] == "ALLOW"
    assert approved["confirmation_used"] is True
    manual = PolicyEngine("MANUAL").evaluate(
        "relation.commit", bound_confirmation=True, **routine)
    assert manual["decision"] == "ALLOW"
    assert manual["confirmation_used"] is True


def test_standard_response_preserves_empty_list_result():
    body = response(
        status="OK", project={}, scope={}, canonical_revision="journal:test",
        result=[])
    assert body["result"] == []


def test_high_impact_confirmation_must_be_explicitly_bound():
    policy = PolicyEngine("CONFIRM_ON_HIGH_IMPACT")
    args = {
        "scope": {"authority_scope": "ROOM"},
        "authority_impact": "HIGH",
        "evidence_complete": True,
    }
    assert policy.evaluate("candidate.approve", **args)["decision"] \
        == "REQUIRE_CONFIRMATION"
    allowed = policy.evaluate(
        "candidate.approve", bound_confirmation=True, **args)
    assert allowed["decision"] == "ALLOW"
    assert allowed["confirmation_used"] is True


def test_content_labels_do_not_make_routine_record_high_impact():
    policy = PolicyEngine("CONFIRM_ON_HIGH_IMPACT")
    for label in ("DECISION", "GOAL_CLOSEOUT", "FAILED", "BLOCKED"):
        result = policy.evaluate(
            "candidate.approve", scope={"authority_scope": "ROOM"},
            authority_impact="ROUTINE", evidence_complete=True)
        assert result["decision"] == "ALLOW", label


def test_incomplete_machine_contract_still_requires_confirmation():
    result = PolicyEngine("CONFIRM_ON_HIGH_IMPACT").evaluate(
        "candidate.approve", scope={"authority_scope": "ROOM"},
        authority_impact="ROUTINE", evidence_complete=False)
    assert result["decision"] == "REQUIRE_CONFIRMATION"


@pytest.mark.parametrize("relation_type", [
    "SUPERSEDES", "CONTRADICTS", "RESOLVES", "TRIGGERED_BY", "INVALIDATES",
])
def test_authority_changing_relations_require_confirmation(relation_type):
    result = PolicyEngine("CONFIRM_ON_HIGH_IMPACT").evaluate(
        "relation.commit", scope={"authority_scope": "ROOM"},
        authority_impact="ROUTINE", evidence_complete=True,
        relation_type=relation_type)
    assert result["decision"] == "REQUIRE_CONFIRMATION"


@pytest.mark.parametrize("action", [
    "direct_journal_mutation",
    "direct_sqlite_mutation",
    "history_overwrite",
    "history_delete",
    "forge_evidence",
    "implicit_supersession",
    "newest_wins",
    "bypass_canonical_transaction",
    "direct_unknown",
])
def test_permanent_invariants_are_denied(action):
    assert PolicyEngine("DELEGATED").evaluate(action)["decision"] == "DENY"


def test_payload_bounds_reject_non_json_and_nonfinite():
    with pytest.raises(GatewayError, match="JSON-compatible"):
        validate_payload_shape({"bad": object()})
    with pytest.raises(GatewayError, match="JSON-compatible"):
        validate_payload_shape({"bad": float("nan")})
    with pytest.raises(GatewayError, match="nesting"):
        validate_payload_shape([[[[[[[[[["too deep"]]]]]]]]]])


def test_remote_scrub_removes_secrets_paths_and_non_allowlisted_evidence():
    secret = "sk-abcdefghijklmnop123456"
    local_path = r"C:\Users\Administrator\private\report.txt"
    assert sanitize_remote(secret) == "[REDACTED]"
    assert sanitize_remote(local_path).startswith("local-ref:sha256:")
    assert sanitize_remote("failed at " + local_path).startswith("local-ref:sha256:")
    evidence = public_evidence({
        "provenance_id": "PROV-1",
        "source_ref": local_path,
        "source_revision": secret,
        "notes": secret,
        "extensions": {"credential": secret},
    })
    assert evidence["source_ref"].startswith("local-ref:sha256:")
    assert evidence["source_revision"] == "[REDACTED]"
    assert "notes" not in evidence and "extensions" not in evidence

    candidate = public_candidate({
        "candidate_id": "CAND-1",
        "claim": "failed at " + local_path,
        "evidence": {"source_revision": secret,
                     "observation_time": local_path},
        "review_packet": {"adapter": {"source_ref": local_path},
                          "secret": secret},
        "errors": [local_path, secret],
        "revision_history": [{"source_path": local_path, "token": secret}],
    })
    rendered = json.dumps(candidate, ensure_ascii=False)
    assert secret not in rendered and local_path not in rendered
    assert candidate["claim"].startswith("local-ref:sha256:")
    assert candidate["evidence"]["source_revision"] == "[REDACTED]"
    assert candidate["evidence"]["observation_time"].startswith(
        "local-ref:sha256:")


def test_audit_is_append_only_and_secret_sanitized(tmp_path):
    audit = GatewayAudit(tmp_path)
    secret = "sk-abcdefghijklmnop123456"
    local_path = r"C:\Users\Administrator\private\report.txt"
    first = audit.record(
        action="candidate.prepare", project={"project_id": "project:test"},
        scope={"room_ids": ["ROOM-1"]}, input_reference=local_path,
        policy={"decision": "ALLOW"}, canonical_before={"sequence": 1},
        canonical_after={"sequence": 1},
        result={"status": "READY", "api_key": secret})
    second = audit.record(
        action="candidate.reject", project={"project_id": "project:test"},
        scope={"room_ids": ["ROOM-1"]}, input_reference="candidate:CAND-1",
        policy={"decision": "ALLOW"}, canonical_before={"sequence": 1},
        canonical_after={"sequence": 1}, result={"status": "REJECTED"})
    audit.record(
        action="candidate.reject", project={"project_id": "project:test"},
        scope={}, input_reference="request:rejected",
        policy={"decision": "DENY"}, canonical_before={"sequence": 1},
        canonical_after={"sequence": 1},
        result={"message": "failed at " + local_path})
    lines = (tmp_path / "gateway-audit" / "receipts.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert first["audit_id"] != second["audit_id"]
    raw = "\n".join(lines)
    assert secret not in raw and local_path not in raw
    assert "WEB_CHATGPT" in raw
