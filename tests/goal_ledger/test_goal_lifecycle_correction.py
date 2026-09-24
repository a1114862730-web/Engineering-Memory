"""GLC-1..14: exact canonical lifecycle authority and projection convergence."""
import copy

import pytest

from console.console_runtime.current_context_projection import (
    build_current_context_projection,
)
from console.console_runtime.goal_projection import (
    CorrectionTargetError, effective_goal_lifecycle_state,
    validate_correction_target,
)
from console.console_runtime.goal_projection import GoalTreeProjection
from console.console_runtime.receipt_schema import (
    ReceiptValidationError, normalize_receipt,
)


PROJECT = "project:engineering-memory"
GOAL = "GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1"
P6_CLOSEOUT = "EFR-BD750A874341C9C1F72916870D9A9B64"


def _fact(kind, marker, goal=GOAL, project=PROJECT, *, target=None,
          high=True, approved=True):
    receipt_id = (P6_CLOSEOUT if marker == "A" else "EFR-" + marker * 32)
    candidate_id = "CAND-" + marker * 8
    revision = "journal:" + marker.lower() * 64
    receipt = {
        "receipt_id": receipt_id, "project_id": project, "goal_id": goal,
        "receipt_type": kind,
        "outcome": {"result": "PASS", "resulting_state": {}},
        "decisions": [], "next_actions": [], "unresolved": [],
        "extensions": {},
    }
    if target is not None:
        receipt["extensions"]["goal_lifecycle_correction"] = {
            "schema": "EMH_GOAL_LIFECYCLE_CORRECTION_V1",
            "action": "INVALIDATE_ERRONEOUS_CLOSEOUT",
            "target": target,
            "expected_state_before": "CLOSED",
            "resulting_state": "ACTIVE",
        }
    candidate = {
        "candidate_id": candidate_id, "project_id": project,
        "candidate_type": "TASK_CLOSEOUT" if kind == "GOAL_CLOSEOUT"
            else "DECISION",
        "status": "APPROVED" if approved else "READY_FOR_REVIEW",
        "evidence": {"source_revision": receipt_id},
        "canonical_refs": ({"canonical_revision": revision,
                            "checkpoint_id": "CHK-" + marker}
                           if approved else {}),
        "normalize_params": {"authority_level": (
            "AUTHORITATIVE_RULING" if high else None)},
        "commit_report": {"approval": {
            "status": "APPROVED", "approved_by": "LOCAL_HUMAN"}},
        "intake_source": {"fetch": {
            "report_id": receipt_id, "ingestion_id": "ING-" + marker}},
        "approved_at": "2026-09-24T00:00:00Z",
        "created_at": "2026-09-24T00:00:00Z",
    }
    return receipt, candidate


def _target(fact):
    receipt, candidate = fact
    return {"receipt_id": receipt["receipt_id"],
            "candidate_id": candidate["candidate_id"],
            "canonical_revision": candidate["canonical_refs"]["canonical_revision"]}


def _state(facts):
    return effective_goal_lifecycle_state(
        PROJECT, GOAL, facts,
        {candidate["canonical_refs"]["canonical_revision"]: index + 1
         for index, (_receipt, candidate) in enumerate(facts)
         if candidate["canonical_refs"].get("canonical_revision")})


def test_glc_01_02_03_14_correct_closed_goal_ignores_ordinary_facts():
    closeout = _fact("GOAL_CLOSEOUT", "A")
    assert _state([closeout])["state"] == "CLOSED"
    for kind in ("TASK_COMPLETED", "TASK_EXECUTION_RECEIPT",
                 "MAINLINE_NAVIGATION", "FRICTION", "VERIFICATION",
                 "POLICY_RECONCILIATION"):
        unrelated = _fact(kind, "D")
        unrelated[0]["decisions"] = [{"text": "erroneous closeout; remain ACTIVE"}]
        assert _state([closeout, unrelated])["state"] == "CLOSED"
    # Relation facts have no Receipt lifecycle authority.
    assert _state([closeout])["state"] == "CLOSED"


def test_glc_04_05_06_07_exact_target_identity_and_admission():
    closeout = _fact("GOAL_CLOSEOUT", "A")
    correction = _fact("POLICY_RECONCILIATION", "C",
                       target=_target(closeout))
    sequences = {closeout[1]["canonical_refs"]["canonical_revision"]: 1}
    validate_correction_target(correction[0], [closeout], sequences)
    for field, wrong in (("receipt_id", "EFR-" + "E" * 32),
                         ("candidate_id", "CAND-WRONG"),
                         ("canonical_revision", "journal:" + "e" * 64)):
        tampered = copy.deepcopy(correction[0])
        tampered["extensions"]["goal_lifecycle_correction"]["target"][field] = wrong
        with pytest.raises(CorrectionTargetError):
            validate_correction_target(tampered, [closeout], sequences)
    for key in ("goal_id", "project_id"):
        tampered = copy.deepcopy(correction[0])
        tampered[key] = "GOAL-WRONG" if key == "goal_id" else "project:wrong"
        with pytest.raises(CorrectionTargetError):
            validate_correction_target(tampered, [closeout], sequences)
    for mutation in (lambda c: c.update(status="READY_FOR_REVIEW"),
                     lambda c: c.update(canonical_refs={}),
                     lambda c: c.update(candidate_type="EXPLICIT_REMEMBER")):
        bad = copy.deepcopy(closeout)
        mutation(bad[1])
        with pytest.raises(CorrectionTargetError):
            validate_correction_target(correction[0], [bad], sequences)


def test_glc_08_09_10_11_correction_reclose_and_stale_duplicate():
    a = _fact("GOAL_CLOSEOUT", "A")
    correction = _fact("POLICY_RECONCILIATION", "C", target=_target(a))
    b = _fact("GOAL_CLOSEOUT", "B")
    assert _state([a, correction])["state"] == "ACTIVE"
    assert _state([a, correction])["corrected"] is True
    assert _state([a, correction, b])["state"] == "CLOSED"
    assert _state([a, correction, b])["effective_closeout"]["receipt_id"] == b[0]["receipt_id"]
    assert _state([a, b])["effective_closeout"]["receipt_id"] == b[0]["receipt_id"]
    stale = _fact("POLICY_RECONCILIATION", "D", target=_target(a))
    assert _state([a, correction, b, stale])["state"] == "CLOSED"
    with pytest.raises(CorrectionTargetError) as exc:
        validate_correction_target(
            stale[0], [a, correction, b],
            {fact[1]["canonical_refs"]["canonical_revision"]: i + 1
             for i, fact in enumerate([a, correction, b])})
    assert exc.value.code == "TARGET_NOT_CURRENT_EFFECTIVE_CLOSEOUT"
    with pytest.raises(CorrectionTargetError):
        validate_correction_target(correction[0], [a, correction],
                                   {a[1]["canonical_refs"]["canonical_revision"]: 1,
                                    correction[1]["canonical_refs"]["canonical_revision"]: 2})


def test_glc_12_13_both_projections_and_inert_navigation():
    a = _fact("GOAL_CLOSEOUT", "A")
    correction = _fact("POLICY_RECONCILIATION", "C", target=_target(a))
    nav = _fact("MAINLINE_NAVIGATION", "N")
    nav[0]["outcome"]["resulting_state"] = {
        "active_goal": GOAL, "lane_state": "ACTIONABLE",
        "current_phase": "P6-B1", "latest_decision": "test",
        "next_action": "review", "blockers": [],
    }
    facts = [nav, a]
    sequences = {fact[1]["canonical_refs"]["canonical_revision"]: i + 1
                 for i, fact in enumerate(facts)}
    candidates = [candidate for _receipt, candidate in facts]
    receipts = {candidate["candidate_id"]: receipt for receipt, candidate in facts}
    current = build_current_context_projection(
        recall={}, project_id=PROJECT, canonical_revision="journal:test",
        candidates=candidates, sequence_by_revision=sequences,
        receipt_loader=lambda _data, candidate: receipts[candidate["candidate_id"]])
    assert current["projection"]["inert_navigation"] == [{
        "receipt_id": nav[0]["receipt_id"], "navigation_effective": False,
        "reason_code": "NAVIGATION_INERT:GOAL_EFFECTIVELY_CLOSED"}]
    assert current["projection"]["active_goal"]["value"] is None

    class Ledger:
        sequence_by_revision = sequences

        def projection_inputs(self, _project_id):
            return [{"event": {"goal_id": GOAL, "project_id": PROJECT,
                               "timestamp": "2026-09-24T00:00:00Z"},
                     "candidate": candidate, "receipt": receipt}
                    for receipt, candidate in facts]

    tree = GoalTreeProjection(Ledger())
    assert tree._forest(PROJECT)["nodes"][GOAL]["lifecycle_status"] == "CLOSED"
    facts.append(correction)
    sequences[correction[1]["canonical_refs"]["canonical_revision"]] = 3
    receipts[correction[1]["candidate_id"]] = correction[0]
    candidates.append(correction[1])
    assert tree._forest(PROJECT)["nodes"][GOAL]["lifecycle_status"] == "ACTIVE"
    reopened = build_current_context_projection(
        recall={}, project_id=PROJECT, canonical_revision="journal:test",
        candidates=candidates, sequence_by_revision=sequences,
        receipt_loader=lambda _data, candidate: receipts[candidate["candidate_id"]])
    assert reopened["projection"]["inert_navigation"] == []
    assert reopened["projection"]["active_goal"]["value"] == GOAL


def test_glc_token_schema_is_closed_and_versioned():
    receipt = {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": PROJECT, "goal_id": GOAL, "task_id": "GLC-TEST",
        "actor": "CODEX", "actor_role": "CONSTRUCTOR",
        "receipt_type": "POLICY_RECONCILIATION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {"result": "PASS", "resulting_state": {}},
        "git": {"before": None, "after": None},
        "facts": [], "decisions": [], "friction": [], "verification": [],
        "unresolved": [], "next_actions": [], "constraints": [], "evidence": [],
        "extensions": {"goal_lifecycle_correction": {
            "schema": "EMH_GOAL_LIFECYCLE_CORRECTION_V1",
            "action": "INVALIDATE_ERRONEOUS_CLOSEOUT",
            "target": _target(_fact("GOAL_CLOSEOUT", "A")),
            "expected_state_before": "CLOSED", "resulting_state": "ACTIVE"}},
    }
    normalize_receipt(receipt)
    for path, value in (("schema", "V2"), ("action", "REOPEN"),
                        ("extra", True)):
        bad = copy.deepcopy(receipt)
        bad["extensions"]["goal_lifecycle_correction"][path] = value
        with pytest.raises(ReceiptValidationError):
            normalize_receipt(bad)
    null_token = copy.deepcopy(receipt)
    null_token["extensions"]["goal_lifecycle_correction"] = None
    with pytest.raises(ReceiptValidationError):
        normalize_receipt(null_token)
