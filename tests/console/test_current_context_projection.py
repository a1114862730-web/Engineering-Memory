import pytest

from console.console_runtime.current_context_projection import (
    PROJECTION_VERSION, build_current_context_projection, empty_projection,
)
from console.console_runtime.contracts import receipt_semantic_profile


PROJECT = "project:engineering-memory"
REVISION = "journal:" + "a" * 64


def _receipt(**overrides):
    receipt = {
        "receipt_id": "EFR-" + "A" * 32,
        "project_id": PROJECT,
        "goal_id": "GOAL-APPROVED",
        "receipt_type": "CONSTRUCTION",
        "outcome": {"result": "PARTIAL", "resulting_state": {}},
        "decisions": [{"decision": "Repair projection"}],
        "next_actions": [{"action": "RUN_REVIEW"}],
        "unresolved": [{"type": "DATA_MISSING", "field": "current_phase"}],
    }
    receipt.update(overrides)
    return receipt


def _candidate(status="APPROVED", **overrides):
    candidate = {
        "candidate_id": "CAND-APPROVED",
        "candidate_type": "DECISION",
        "project_id": PROJECT,
        "status": status,
        "created_at": "2026-08-25T00:00:00Z",
        "prepared_at": "2026-08-25T00:01:00Z",
        "approved_at": "2026-08-25T00:02:00Z" if status == "APPROVED" else None,
        "rejected_at": "2026-08-25T00:02:00Z" if status == "REJECTED" else None,
        "intake_source": {"fetch": {
            "report_id": "EFR-" + "A" * 32,
            "ingestion_id": "ING-TEST",
        }},
        "canonical_refs": ({
            "checkpoint_id": "CHK-APPROVED",
            "canonical_revision": REVISION,
        } if status == "APPROVED" else {}),
    }
    candidate.update(overrides)
    return candidate


def _build(candidates, receipts, canonical_decision=None):
    sequences = {
        (candidate.get("canonical_refs") or {}).get("canonical_revision"):
            index + 1
        for index, candidate in enumerate(candidates)
        if (candidate.get("canonical_refs") or {}).get("canonical_revision")
    }
    return build_current_context_projection(
        recall={}, project_id=PROJECT, canonical_revision=REVISION,
        candidates=candidates, canonical_decision=canonical_decision,
        sequence_by_revision=sequences,
        receipt_loader=lambda _data_dir, candidate: receipts[
            candidate["candidate_id"]],
    )


def _chain_candidate(candidate_id, timestamp, marker, status="APPROVED"):
    timestamps = ({"approved_at": timestamp} if status == "APPROVED"
                  else {"prepared_at": timestamp})
    return _candidate(
        status=status,
        candidate_id=candidate_id,
        intake_source={"fetch": {
            "report_id": "EFR-" + marker * 32,
            "ingestion_id": "ING-" + candidate_id,
        }},
        **timestamps)


def test_empty_projection_is_complete_and_fail_closed():
    projection = empty_projection("READ_CHAIN_NOT_READY")
    assert projection["projection_version"] == PROJECTION_VERSION
    for field in ("active_goal", "current_phase", "latest_decision",
                  "next_action", "blockers"):
        assert projection[field] == {
            "value": None,
            "status": "EVIDENCE_GAP",
            "source": None,
            "reason": "READ_CHAIN_NOT_READY",
        }
    assert projection["parallel_lanes"] == []


def test_approved_checkpoint_receipt_preserves_current_action_and_blockers():
    candidate = _candidate()
    result = _build([candidate], {candidate["candidate_id"]: _receipt()})
    projection = result["projection"]

    assert projection["active_goal"]["value"] == "GOAL-APPROVED"
    assert projection["active_goal"]["source"]["priority"] == 2
    assert projection["active_goal"]["source"]["checkpoint_id"] == \
        "CHK-APPROVED"
    assert projection["latest_decision"]["value"] == {
        "decision": "Repair projection"}
    assert projection["next_action"]["value"] == {"action": "RUN_REVIEW"}
    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["next_action"]["reason"] is None
    assert projection["blockers"]["value"] == [
        {"type": "DATA_MISSING", "field": "current_phase"}]
    assert projection["blockers"]["status"] == "AVAILABLE"
    assert projection["blockers"]["reason"] is None
    assert projection["current_phase"]["status"] == "EVIDENCE_GAP"
    assert projection["current_phase"]["reason"] == "DATA_MISSING"
    assert "CURRENT_PHASE_DATA_MISSING" in result["evidence_gaps"]


def test_approved_exact_source_satisfies_human_review_action():
    candidate = _candidate()
    receipt = _receipt(next_actions=[{
        "action": "HUMAN_REVIEW_CANDIDATE",
        "authority": "HUMAN_REQUIRED",
    }])

    projection = _build(
        [candidate], {candidate["candidate_id"]: receipt})["projection"]

    assert projection["active_goal"]["value"] == "GOAL-APPROVED"
    assert projection["next_action"]["value"]["action"] == \
        "HUMAN_REVIEW_CANDIDATE"
    assert projection["next_action"]["status"] == "SUPERSEDED"
    assert projection["next_action"]["source"]["candidate_id"] == \
        candidate["candidate_id"]
    assert projection["next_action"]["reason"] == {
        "candidate_status": "APPROVED",
        "checkpoint_exists": True,
        "action": "HUMAN_REVIEW_CANDIDATE",
        "satisfied_by": "EXACT_SOURCE_CANDIDATE_APPROVED",
    }


def test_ready_exact_source_keeps_human_review_action_available():
    candidate = _candidate(
        status="READY_FOR_REVIEW", candidate_id="CAND-PENDING-REVIEW")
    receipt = _receipt(next_actions=[{
        "action": "HUMAN_REVIEW_CANDIDATE",
        "authority": "HUMAN_REQUIRED",
    }])

    projection = _build(
        [candidate], {candidate["candidate_id"]: receipt})["projection"]

    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["next_action"]["source"]["candidate_id"] == \
        candidate["candidate_id"]


def test_other_approved_candidate_cannot_satisfy_pending_source_review():
    pending = _candidate(
        status="READY_FOR_REVIEW", candidate_id="CAND-A",
        created_at="2026-08-25T00:03:00Z",
        prepared_at="2026-08-25T00:04:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "1" * 32,
            "ingestion_id": "ING-A",
        }})
    approved = _candidate(
        candidate_id="CAND-B",
        intake_source={"fetch": {
            "report_id": "EFR-" + "2" * 32,
            "ingestion_id": "ING-B",
        }})
    receipts = {
        "CAND-A": _receipt(
            receipt_id="EFR-" + "1" * 32,
            next_actions=[{"action": "HUMAN_REVIEW_CANDIDATE"}]),
        "CAND-B": _receipt(
            receipt_id="EFR-" + "2" * 32,
            next_actions=[]),
    }

    projection = _build([pending, approved], receipts)["projection"]

    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["next_action"]["source"]["candidate_id"] == "CAND-A"


def test_canonical_decision_has_priority_over_receipt_decision():
    candidate = _candidate()
    canonical = {
        "entity_id": "DEC-CANONICAL",
        "entity_type": "DECISION",
        "goal_id": "GOAL-APPROVED",
        "decision": "Canonical ruling",
    }
    result = _build(
        [candidate], {candidate["candidate_id"]: _receipt()},
        canonical_decision=canonical)
    selected = result["projection"]["latest_decision"]
    assert selected["value"] == canonical
    assert selected["source"] == {
        "priority": 1,
        "type": "CANONICAL_DECISION",
            "locator": "canonical:DEC-CANONICAL",
            "entity_id": "DEC-CANONICAL",
            "canonical_revision": REVISION,
            "goal_id": "GOAL-APPROVED",
        }


def test_newer_committed_successor_replaces_older_current_action():
    older = _candidate(
        candidate_id="CAND-OLDER",
        approved_at="2026-08-25T00:02:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "1" * 32,
            "ingestion_id": "ING-OLDER",
        }})
    newer = _candidate(
        candidate_id="CAND-NEWER",
        approved_at="2026-08-25T00:03:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "2" * 32,
            "ingestion_id": "ING-NEWER",
        }})
    receipts = {
        "CAND-OLDER": _receipt(
            receipt_id="EFR-" + "1" * 32,
            next_actions=[{"action": "OLD_ACTION"}]),
        "CAND-NEWER": _receipt(
            receipt_id="EFR-" + "2" * 32,
            next_actions=[{"action": "NEW_ACTION"}], unresolved=[]),
    }

    projection = _build([older, newer], receipts)["projection"]

    assert projection["next_action"]["value"] == {"action": "NEW_ACTION"}
    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["next_action"]["source"]["candidate_id"] == "CAND-NEWER"


def test_completed_matching_task_suppresses_stale_action_and_blockers():
    older = _candidate(
        candidate_id="CAND-OLD-CHECKPOINT",
        approved_at="2026-08-25T00:02:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "1" * 32,
            "ingestion_id": "ING-OLD-CHECKPOINT",
        }})
    completion = _candidate(
        candidate_id="CAND-TASK-COMPLETION",
        approved_at="2026-08-25T00:03:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "2" * 32,
            "ingestion_id": "ING-TASK-COMPLETION",
        }})
    receipts = {
        "CAND-OLD-CHECKPOINT": _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-X",
            task_id="BUILD_SUPPORT_PACKET",
            next_actions=[{"action": "REVIEW_SUPPORT_PACKET"}],
            unresolved=[{"item": "Support review remains pending."}]),
        "CAND-TASK-COMPLETION": _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-X",
            task_id="REVIEW_SUPPORT_PACKET",
            receipt_type="READ_ONLY_REVIEW",
            outcome={"result": "PASS", "resulting_state": {
                "support_packet_review": "PASS",
            }},
            next_actions=[],
            unresolved=[]),
    }

    projection = _build([older, completion], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-X"
    for field in ("next_action", "blockers"):
        assert projection[field] == {
            "value": None,
            "status": "EVIDENCE_GAP",
            "source": None,
            "reason": "SOURCE_NEXT_ACTION_COMPLETED",
        }


def test_only_exact_later_qualifying_task_completion_suppresses_action():
    cases = (
        ("TASK_COMPLETED", "PASS", "REVIEW_SUPPORT_PACKET", True),
        ("TASK_COMPLETED", "PASS", " review_support_packet ", True),
        ("VERIFICATION", "PASS", "REVIEW_SUPPORT_PACKET", True),
        ("TASK_COMPLETED", "FAILED", "REVIEW_SUPPORT_PACKET", False),
        ("TASK_COMPLETED", "BLOCKED", "REVIEW_SUPPORT_PACKET", False),
        ("TASK_COMPLETED", "NO_CHANGE", "REVIEW_SUPPORT_PACKET", False),
        ("CONSTRUCTION", "PASS", "REVIEW_SUPPORT_PACKET", False),
        ("TASK_COMPLETED", "PASS", "REVIEW_SUPPORT_PACKET_EXTRA", False),
    )
    for index, (receipt_type, result, task_id, suppressed) in enumerate(cases):
        old = _chain_candidate(
            "CAND-OLD-%d" % index, "2026-08-25T00:02:00Z", "1")
        later = _chain_candidate(
            "CAND-LATER-%d" % index, "2026-08-25T00:03:00Z", "2")
        receipts = {
            old["candidate_id"]: _receipt(
                receipt_id="EFR-" + "1" * 32,
                goal_id="GOAL-X",
                task_id="BUILD_SUPPORT_PACKET",
                next_actions=[{"action": "REVIEW_SUPPORT_PACKET"}],
                unresolved=[]),
            later["candidate_id"]: _receipt(
                receipt_id="EFR-" + "2" * 32,
                goal_id="GOAL-X",
                task_id=task_id,
                receipt_type=receipt_type,
                outcome={"result": result, "resulting_state": {}},
                next_actions=[],
                unresolved=[]),
        }

        selected = _build([old, later], receipts)["projection"]["next_action"]

        if suppressed:
            assert selected["value"] is None
            assert selected["status"] == "EVIDENCE_GAP"
            assert selected["reason"] == "SOURCE_NEXT_ACTION_COMPLETED"
        else:
            if receipt_type == "CONSTRUCTION":
                assert selected["value"] is None
                assert selected["status"] == "EVIDENCE_GAP"
            else:
                assert selected["value"] == {"action": "REVIEW_SUPPORT_PACKET"}
                assert selected["status"] == "AVAILABLE"


def test_matching_completion_requires_approved_checkpoint_evidence():
    old = _chain_candidate(
        "CAND-OLD-APPROVED", "2026-08-25T00:02:00Z", "1")
    pending = _chain_candidate(
        "CAND-COMPLETION-PENDING", "2026-08-25T00:03:00Z", "2",
        status="READY_FOR_REVIEW")
    receipts = {
        old["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-X",
            task_id="TASK-A",
            next_actions=[{"action": "TASK-B"}],
            unresolved=[]),
        pending["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-X",
            task_id="TASK-B",
            receipt_type="TASK_COMPLETED",
            outcome={"result": "PASS", "resulting_state": {}},
            next_actions=[],
            unresolved=[]),
    }

    selected = _build([old, pending], receipts)["projection"]["next_action"]

    assert selected["value"] == {"action": "TASK-B"}
    assert selected["status"] == "AVAILABLE"


def test_newer_structured_successor_wins_after_task_completion():
    old = _chain_candidate(
        "CAND-OLD-TASK-B", "2026-08-25T00:02:00Z", "1")
    completion = _chain_candidate(
        "CAND-COMPLETE-TASK-B", "2026-08-25T00:03:00Z", "2")
    successor = _chain_candidate(
        "CAND-STRUCTURED-TASK-C", "2026-08-25T00:04:00Z", "3")
    receipts = {
        old["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-X",
            task_id="TASK-A",
            next_actions=[{"action": "TASK-B"}],
            unresolved=[{"item": "TASK-B pending"}]),
        completion["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-X",
            task_id="TASK-B",
            receipt_type="TASK_COMPLETED",
            outcome={"result": "PASS", "resulting_state": {}},
            next_actions=[],
            unresolved=[]),
        successor["candidate_id"]: _receipt(
            receipt_id="EFR-" + "3" * 32,
            goal_id="GOAL-X",
            task_id="RECORD_SUCCESSOR",
            receipt_type="TASK_COMPLETED",
            outcome={"result": "PASS", "resulting_state": {
                "current_context": {
                    "next_action": {"action": "TASK-C"},
                    "blockers": [],
                },
            }},
            next_actions=[],
            unresolved=[]),
    }

    projection = _build(
        [old, completion, successor], receipts)["projection"]

    assert projection["next_action"]["value"] == {"action": "TASK-C"}
    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["blockers"]["value"] == []
    assert projection["blockers"]["status"] == "AVAILABLE"


def test_auth3_replay_fails_closed_without_dropping_active_parent_goal():
    tasks = (
        ("CAND-AUTH3-OLD", "1", "2026-08-31T18:02:00Z",
         "CONSTRUCTION", "BUILD_SUPPORT_PACKET", "PASS"),
        ("CAND-AUTH3-REVIEW", "2", "2026-08-31T18:15:00Z",
         "READ_ONLY_REVIEW", "SUPPORT_REVIEW", "PASS"),
        ("CAND-AUTH3-ESCALATE", "3", "2026-08-31T18:26:00Z",
         "TASK_COMPLETED", "SUPPORT_ESCALATION", "PASS"),
        ("CAND-AUTH3-EVIDENCE", "4", "2026-09-01T02:24:00Z",
         "TASK_COMPLETED", "SUPPORT_EVIDENCE_SUBMISSION", "PASS"),
        ("CAND-AUTH3-GIT", "5", "2026-09-01T02:33:00Z",
         "TASK_COMPLETED", "SUPPORT_PACKET_GIT_CLOSEOUT", "PASS"),
        ("CAND-AUTH3-FREEZE", "6", "2026-09-01T02:34:00Z",
         "TASK_COMPLETED", "AUTH3_FREEZE_AND_RETURN", "PASS"),
    )
    candidates = []
    receipts = {}
    for candidate_id, marker, timestamp, receipt_type, task_id, result in tasks:
        candidate = _chain_candidate(candidate_id, timestamp, marker)
        candidates.append(candidate)
        if candidate_id == "CAND-AUTH3-OLD":
            receipt = _receipt(
                receipt_id="EFR-" + marker * 32,
                goal_id="GOAL-CROSS-AI",
                task_id=task_id,
                receipt_type=receipt_type,
                outcome={"result": result, "resulting_state": {
                    "support_packet": "AWAITING_REVIEW",
                }},
                next_actions=[{"action": "SUPPORT_REVIEW"}],
                unresolved=[{"item": "Support review remains pending."}])
        else:
            receipt = _receipt(
                receipt_id="EFR-" + marker * 32,
                goal_id="GOAL-CROSS-AI",
                task_id=task_id,
                receipt_type=receipt_type,
                outcome={"result": result, "resulting_state": {
                    "status": task_id + "_COMPLETE",
                }},
                next_actions=[],
                unresolved=[])
        receipts[candidate_id] = receipt

    projection = _build(candidates, receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-CROSS-AI"
    assert projection["active_goal"]["status"] == "AVAILABLE"
    assert projection["next_action"]["value"] is None
    assert projection["next_action"]["status"] == "EVIDENCE_GAP"
    assert projection["blockers"]["value"] is None
    assert projection["blockers"]["status"] == "EVIDENCE_GAP"


def test_pending_structured_goal_state_precedes_receipt_derived_state():
    candidate = _candidate(
        status="READY_FOR_REVIEW", candidate_id="CAND-PENDING")
    receipt = _receipt(
        receipt_id="EFR-" + "B" * 32,
        goal_id="GOAL-RECEIPT",
        outcome={"result": "PARTIAL", "resulting_state": {
            "active_goal": "GOAL-STRUCTURED",
            "current_phase": "CONTROLLED_IMPLEMENTATION",
            "next_action": {"action": "RUN_TESTS"},
            "blockers": [],
        }})
    result = _build([candidate], {candidate["candidate_id"]: receipt})
    projection = result["projection"]

    assert projection["active_goal"]["value"] == "GOAL-STRUCTURED"
    assert projection["active_goal"]["source"]["priority"] == 3
    assert projection["current_phase"]["value"] == "CONTROLLED_IMPLEMENTATION"
    assert projection["next_action"]["value"] == {"action": "RUN_TESTS"}
    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["blockers"]["value"] == []
    assert projection["blockers"]["status"] == "AVAILABLE"


def test_receipt_derived_state_is_used_without_structured_goal_state():
    candidate = _candidate(
        status="READY_FOR_REVIEW", candidate_id="CAND-PENDING")
    receipt = _receipt(receipt_id="EFR-" + "C" * 32)
    result = _build([candidate], {candidate["candidate_id"]: receipt})
    projection = result["projection"]

    assert projection["active_goal"]["source"]["priority"] == 4
    assert projection["next_action"]["source"]["priority"] == 4
    assert projection["next_action"]["status"] == "AVAILABLE"
    assert projection["current_phase"]["status"] == "EVIDENCE_GAP"


def test_rejected_receipt_action_is_invalid_but_historical_value_is_preserved():
    candidate = _candidate(status="REJECTED", candidate_id="CAND-REJECTED")
    receipt = _receipt(receipt_id="EFR-" + "F" * 32)
    result = _build([candidate], {candidate["candidate_id"]: receipt})
    projection = result["projection"]

    assert projection["next_action"]["value"] == {"action": "RUN_REVIEW"}
    assert projection["next_action"]["status"] == "INVALID"
    assert projection["next_action"]["reason"] == {
        "candidate_status": "REJECTED",
        "checkpoint_exists": False,
    }
    assert projection["blockers"]["status"] == "INVALID"
    assert projection["active_goal"]["status"] == "EVIDENCE_GAP"
    assert projection["latest_decision"]["status"] == "EVIDENCE_GAP"


def test_no_state_source_fails_closed_without_guessing():
    result = _build([], {})

    for field in ("active_goal", "current_phase", "latest_decision",
                  "next_action", "blockers"):
        assert result["projection"][field] == {
            "value": None,
            "status": "EVIDENCE_GAP",
            "source": None,
            "reason": "DATA_MISSING",
        }


def test_same_priority_conflict_fails_closed_instead_of_using_candidate_id():
    first = _candidate(candidate_id="CAND-A")
    second = _candidate(candidate_id="CAND-B")
    receipts = {
        "CAND-A": _receipt(receipt_id="EFR-" + "D" * 32,
                           goal_id="GOAL-A"),
        "CAND-B": _receipt(receipt_id="EFR-" + "E" * 32,
                           goal_id="GOAL-B"),
    }
    result = _build([first, second], receipts)

    assert result["projection"]["active_goal"] == {
        "value": None,
        "status": "EVIDENCE_GAP",
        "source": None,
        "reason": "SOURCE_CONFLICT",
    }
    assert "ACTIVE_GOAL_SOURCE_CONFLICT" in result["evidence_gaps"]


def test_retrospective_receipts_are_never_current_context_sources():
    for index, receipt_type in enumerate((
            "INCIDENT_HISTORY", "RUNTIME_ACCEPTANCE", "READ_ONLY_REVIEW",
            "GOAL_CLOSEOUT", "UNMAPPED_FUTURE_TYPE"), 1):
        candidate = _candidate(candidate_id="CAND-HISTORY-%d" % index)
        receipt = _receipt(
            receipt_id="EFR-" + str(index) * 32,
            receipt_type=receipt_type,
            goal_id="GOAL-HISTORICAL",
            outcome={"result": "PASS", "resulting_state": {
                "status": "HISTORICAL_RECORD_COMPLETED",
            }},
            next_actions=[{"action": "DIAGNOSE_OLD_INCIDENT"}],
            unresolved=[{"type": "OLD_BLOCKER"}],
        )
        result = _build([candidate], {candidate["candidate_id"]: receipt})
        for field in ("active_goal", "current_phase", "latest_decision",
                      "next_action", "blockers"):
            assert result["projection"][field]["status"] == "EVIDENCE_GAP"


def test_closed_goal_suppresses_complete_same_goal_chain():
    goal_a = _candidate(
        candidate_id="CAND-GOAL-A",
        approved_at="2026-08-25T00:02:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "A" * 32,
            "ingestion_id": "ING-GOAL-A",
        }})
    goal_a_receipt = _receipt(
        receipt_id="EFR-" + "A" * 32,
        goal_id="GOAL-A",
        receipt_type="TASK_ADMISSION",
        next_actions=[{"action": "ACTION-X"}],
        unresolved=[])

    before_closeout = _build(
        [goal_a], {"CAND-GOAL-A": goal_a_receipt})["projection"]
    assert before_closeout["active_goal"]["value"] == "GOAL-A"
    assert before_closeout["next_action"]["value"] == {"action": "ACTION-X"}

    closeout = _candidate(
        candidate_id="CAND-GOAL-A-CLOSEOUT",
        candidate_type="TASK_CLOSEOUT",
        approved_at="2026-08-25T00:03:00Z",
        evidence={"source_revision": "EFR-" + "C" * 32},
        intake_source={"fetch": {
            "report_id": "EFR-" + "C" * 32,
            "ingestion_id": "ING-GOAL-A-CLOSEOUT",
        }})
    closeout_receipt = _receipt(
        receipt_id="EFR-" + "C" * 32,
        goal_id="GOAL-A",
        receipt_type="GOAL_CLOSEOUT",
        outcome={"result": "PASS", "resulting_state": {"status": "CLOSED"}},
        next_actions=[{"action": "CLOSEOUT_MUST_NOT_BECOME_CURRENT"}],
        unresolved=[])
    receipts = {
        "CAND-GOAL-A": goal_a_receipt,
        "CAND-GOAL-A-CLOSEOUT": closeout_receipt,
    }

    after_closeout = _build([goal_a, closeout], receipts)["projection"]
    assert after_closeout["active_goal"]["value"] is None
    assert after_closeout["next_action"]["value"] is None

    profile, known = receipt_semantic_profile("GOAL_CLOSEOUT")
    assert known is True
    assert profile.current_context_eligibility == "INELIGIBLE"

    later_goal_a = _candidate(
        candidate_id="CAND-GOAL-A-LATER",
        approved_at="2026-08-25T00:04:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "D" * 32,
            "ingestion_id": "ING-GOAL-A-LATER",
        }})
    receipts["CAND-GOAL-A-LATER"] = _receipt(
        receipt_id="EFR-" + "D" * 32,
        goal_id="GOAL-A",
        receipt_type="TASK_ADMISSION",
        next_actions=[{"action": "MUST_NOT_REOPEN"}],
        unresolved=[])

    after_later_goal_a = _build(
        [goal_a, closeout, later_goal_a], receipts)["projection"]
    assert after_later_goal_a["active_goal"]["value"] is None
    assert after_later_goal_a["next_action"]["value"] is None

    goal_b = _candidate(
        candidate_id="CAND-GOAL-B",
        approved_at="2026-08-25T00:05:00Z",
        intake_source={"fetch": {
            "report_id": "EFR-" + "B" * 32,
            "ingestion_id": "ING-GOAL-B",
        }})
    receipts["CAND-GOAL-B"] = _receipt(
        receipt_id="EFR-" + "B" * 32,
        goal_id="GOAL-B",
        receipt_type="TASK_ADMISSION",
        next_actions=[{"action": "ACTION-Y"}],
        unresolved=[])

    after_goal_b = _build(
        [goal_a, closeout, later_goal_a, goal_b], receipts)["projection"]
    assert after_goal_b["active_goal"]["value"] == "GOAL-B"
    assert after_goal_b["next_action"]["value"] == {"action": "ACTION-Y"}
    assert after_goal_b["active_goal"]["source"]["candidate_id"] == \
        "CAND-GOAL-B"


def test_partial_closed_with_evidence_gap_suppresses_current_state():
    current = _candidate(candidate_id="CAND-CURRENT")
    closeout = _candidate(
        candidate_id="CAND-PARTIAL-CLOSEOUT",
        candidate_type="TASK_CLOSEOUT",
        approved_at="2026-08-25T00:03:00Z",
        evidence={"source_revision": "EFR-" + "F" * 32})
    receipts = {
        "CAND-CURRENT": _receipt(
            goal_id="GOAL-A", next_actions=[{"action": "KEEP-CURRENT"}]),
        "CAND-PARTIAL-CLOSEOUT": _receipt(
            receipt_id="EFR-" + "F" * 32,
            goal_id="GOAL-A",
            receipt_type="GOAL_CLOSEOUT",
            outcome={"result": "PARTIAL", "resulting_state": {
                "status": "CLOSED_WITH_EVIDENCE_GAP",
            }}),
    }

    projection = _build([current, closeout], receipts)["projection"]

    assert projection["active_goal"]["value"] is None
    assert projection["next_action"]["value"] is None


def test_unbound_closeout_cannot_suppress_current_state():
    current = _candidate(candidate_id="CAND-CURRENT")
    closeout = _candidate(
        candidate_id="CAND-UNBOUND-CLOSEOUT",
        candidate_type="TASK_CLOSEOUT",
        approved_at="2026-08-25T00:03:00Z",
        evidence={"source_revision": "EFR-OTHER"})
    receipts = {
        "CAND-CURRENT": _receipt(
            goal_id="GOAL-A", next_actions=[{"action": "KEEP-CURRENT"}]),
        "CAND-UNBOUND-CLOSEOUT": _receipt(
            receipt_id="EFR-" + "F" * 32,
            goal_id="GOAL-A",
            receipt_type="GOAL_CLOSEOUT",
            outcome={"result": "PARTIAL", "resulting_state": {
                "status": "CLOSED_WITH_EVIDENCE_GAP",
            }}),
    }

    projection = _build([current, closeout], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-A"
    assert projection["next_action"]["value"] == {"action": "KEEP-CURRENT"}


def test_fix_receipt_keeps_existing_projection_compatibility():
    candidate = _candidate(candidate_id="CAND-FIX")
    receipt = _receipt(
        receipt_id="EFR-" + "9" * 32,
        receipt_type="FIX",
        goal_id="GOAL-FIX-A",
        outcome={"result": "PASS", "resulting_state": {
            "current_phase": "FIX_VERIFIED",
        }},
        next_actions=[{"action": "INDEPENDENT_REVIEW"}],
        unresolved=[],
    )

    projection = _build(
        [candidate], {candidate["candidate_id"]: receipt})["projection"]

    assert projection["active_goal"]["value"] == "GOAL-FIX-A"
    assert projection["current_phase"]["value"] == "FIX_VERIFIED"
    assert projection["next_action"]["value"] == {
        "action": "INDEPENDENT_REVIEW"}


def test_retrospective_explicit_current_blocker_remains_conditionally_eligible():
    candidate = _candidate(candidate_id="CAND-CURRENT-BLOCKER")
    receipt = _receipt(
        receipt_id="EFR-" + "8" * 32,
        receipt_type="INCIDENT_HISTORY",
        goal_id="GOAL-OLD-INCIDENT",
        outcome={"result": "PARTIAL", "resulting_state": {
            "current_context": {
                "blockers": [{
                    "type": "UNRESOLVED_PROTOCOL_GAP",
                    "status": "CURRENT",
                }],
            },
        }},
        next_actions=[{"action": "HISTORICAL_ACTION_MUST_NOT_LEAK"}],
    )

    projection = _build(
        [candidate], {candidate["candidate_id"]: receipt})["projection"]

    assert projection["blockers"]["status"] == "AVAILABLE"
    assert projection["blockers"]["value"] == [{
        "type": "UNRESOLVED_PROTOCOL_GAP", "status": "CURRENT"}]
    assert projection["blockers"]["source"]["priority"] == 2
    assert projection["active_goal"]["value"] is None
    assert projection["next_action"]["value"] is None


def test_newer_standing_policy_cannot_hijack_current_execution_anchor():
    active = _chain_candidate(
        "CAND-ACTIVE-BURNDOWN", "2026-09-02T06:43:00Z", "1")
    policy = _chain_candidate(
        "CAND-NEWER-STANDING-POLICY", "2026-09-02T06:49:00Z", "2")
    receipts = {
        active["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-CROSS-AI",
            task_id="FRICTION-BURNDOWN",
            receipt_type="POLICY_RECONCILIATION",
            outcome={"result": "PASS", "resulting_state": {
                "git_closeout_deferred": True,
                "current_phase": "FRICTION_BURNDOWN_SUPERPACKAGE",
                "next_action": {"action": "RUN_TERMINAL_TESTS"},
                "blockers": [],
            }},
            decisions=[{"decision": "Burn down current Goal friction."}],
            next_actions=[], unresolved=[]),
        policy["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-LONG-TERM-POLICY",
            task_id="STANDING-FEEDBACK-POLICY",
            receipt_type="POLICY_RECONCILIATION",
            outcome={"result": "PASS", "resulting_state": {
                "status": "STANDING_POLICY_ESTABLISHED",
            }},
            decisions=[{"decision": "Standing policy must not become current."}],
            next_actions=[{"action": "PERSIST_POLICY"}], unresolved=[]),
    }

    projection = _build([active, policy], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-CROSS-AI"
    assert projection["current_phase"]["value"] == \
        "FRICTION_BURNDOWN_SUPERPACKAGE"
    assert projection["next_action"]["value"] == {
        "action": "RUN_TERMINAL_TESTS"}
    assert projection["latest_decision"]["value"] == {
        "decision": "Burn down current Goal friction."}
    for field in ("current_phase", "next_action", "latest_decision"):
        assert projection[field]["source"]["goal_id"] == "GOAL-CROSS-AI"


def _phase_transition_chain(*, blockers_marker="omitted", unresolved=None):
    older = _chain_candidate(
        "CAND-OLDER-PHASE9", "2026-09-02T10:00:00Z", "1")
    newer = _chain_candidate(
        "CAND-NEWER-PHASE10", "2026-09-02T11:00:00Z", "2")
    newer_state = {
        "current_phase": "PHASE_10_WEB_CHATGPT_HOSTED_CLIENT_ACCEPTANCE",
        "latest_decision": {
            "answer": "YES", "meaning": "DeepSeek review passed"},
        "next_action": {"action": (
            "WEB_CHATGPT_PHASE_10_HOSTED_CLIENT_ACCEPTANCE_"
            "UNDER_SAME_MASTER_CARD")},
    }
    if blockers_marker != "omitted":
        newer_state["blockers"] = blockers_marker
    receipts = {
        older["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-CROSS-AI",
            task_id="PHASE-9",
            receipt_type="CONSTRUCTION",
            outcome={"result": "PASS", "resulting_state": {
                "current_phase": "PHASE_9_REMEDIATION",
                "latest_decision": {"answer": "PENDING"},
                "next_action": {"action": "DEEPSEEK_TERMINAL_REVIEW"},
                "blockers": [{
                    "item": "DeepSeek terminal review is pending"}],
            }},
            next_actions=[], unresolved=[]),
        newer["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-CROSS-AI",
            task_id="PHASE-10-TRANSITION",
            receipt_type="READ_ONLY_REVIEW",
            outcome={"result": "PASS", "resulting_state": newer_state},
            next_actions=[], unresolved=(unresolved if unresolved is not None
                                         else [])),
    }
    return older, newer, receipts


def test_c5928_style_phase_transition_uses_same_receipt_unresolved_fallback():
    newer_unresolved = [
        {"item": "Phase 10 remains pending"},
        {"item": "Git closeout remains pending"},
    ]
    older, newer, receipts = _phase_transition_chain(
        unresolved=newer_unresolved)

    projection = _build([older, newer], receipts)["projection"]

    for field in ("current_phase", "latest_decision", "next_action"):
        assert projection[field]["source"]["receipt_id"] == \
            "EFR-" + "2" * 32
    assert projection["blockers"]["value"] == newer_unresolved
    assert projection["blockers"]["source"]["receipt_id"] == \
        "EFR-" + "2" * 32
    assert projection["blockers"]["source"]["type"] == \
        "SAME_RECEIPT_UNRESOLVED_FALLBACK"


def test_phase_transition_explicit_blockers_win_over_unresolved_fallback():
    explicit = [{"item": "Hosted acceptance pending"}]
    older, newer, receipts = _phase_transition_chain(
        blockers_marker=explicit,
        unresolved=[{"item": "Engineering note only"}])

    blockers = _build([older, newer], receipts)["projection"]["blockers"]

    assert blockers["value"] == explicit
    assert blockers["source"]["receipt_id"] == "EFR-" + "2" * 32
    assert blockers["source"]["locator"].endswith(
        "/outcome/resulting_state/blockers")


def test_phase_transition_explicit_empty_blockers_clear_current_blockers():
    older, newer, receipts = _phase_transition_chain(
        blockers_marker=[],
        unresolved=[{"item": "Must not override explicit clear"}])

    blockers = _build([older, newer], receipts)["projection"]["blockers"]

    assert blockers["value"] == []
    assert blockers["status"] == "AVAILABLE"
    assert blockers["source"]["receipt_id"] == "EFR-" + "2" * 32


def test_phase_transition_omitted_blockers_without_fallback_fail_closed():
    older, newer, receipts = _phase_transition_chain(unresolved=[])

    result = _build([older, newer], receipts)
    blockers = result["projection"]["blockers"]

    assert blockers["value"] is None
    assert blockers["status"] == "EVIDENCE_GAP"
    assert blockers["reason"] == "NAVIGATION_CHECKPOINT_FIELD_MISSING"
    assert "BLOCKERS_NAVIGATION_CHECKPOINT_OMITTED" in \
        result["evidence_gaps"]


def test_newer_receipt_without_navigation_fields_does_not_hijack_bundle():
    older, newer, receipts = _phase_transition_chain(
        blockers_marker=[{"item": "Current blocker"}])
    receipts[newer["candidate_id"]]["outcome"]["resulting_state"] = {
        "status": "NON_NAVIGATION_EVIDENCE_ONLY"}
    receipts[newer["candidate_id"]]["unresolved"] = []

    projection = _build([older, newer], receipts)["projection"]

    assert projection["current_phase"]["value"] == "PHASE_9_REMEDIATION"
    assert projection["next_action"]["value"] == {
        "action": "DEEPSEEK_TERMINAL_REVIEW"}
    assert projection["blockers"]["value"] == [{
        "item": "DeepSeek terminal review is pending"}]


def test_observation_time_prevents_late_ingest_of_old_state_from_hijacking():
    actually_newer = _chain_candidate(
        "CAND-OBSERVED-NEWER", "2026-09-02T07:00:00Z", "1")
    ingested_later_but_observed_older = _chain_candidate(
        "CAND-INGESTED-LATER", "2026-09-02T08:00:00Z", "2")
    receipts = {
        actually_newer["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-OBSERVED-NEW",
            extensions={"observation": {
                "observed_at": "2026-09-02T06:30:00Z",
                "target": "runtime", "target_revision": "new",
            }},
            outcome={"result": "PASS", "resulting_state": {
                "current_phase": "NEW_STATE"}},
            next_actions=[], unresolved=[]),
        ingested_later_but_observed_older["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-OBSERVED-OLD",
            extensions={"observation": {
                "observed_at": "2026-09-02T05:30:00Z",
                "target": "runtime", "target_revision": "old",
            }},
            outcome={"result": "PASS", "resulting_state": {
                "current_phase": "OLD_STATE"}},
            next_actions=[], unresolved=[]),
    }

    projection = _build(
        [actually_newer, ingested_later_but_observed_older],
        receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-OBSERVED-NEW"
    assert projection["current_phase"]["value"] == "NEW_STATE"


def test_scope_resume_phase_and_offset_timestamps_form_one_execution_anchor():
    older_runtime = _chain_candidate(
        "CAND-OLDER-RUNTIME", "2026-09-02T05:36:00Z", "1")
    newer_scope = _chain_candidate(
        "CAND-NEWER-SCOPE", "2026-09-02T08:18:00Z", "2")
    receipts = {
        older_runtime["candidate_id"]: _receipt(
            receipt_id="EFR-" + "1" * 32,
            goal_id="GOAL-CROSS-AI",
            task_id="OLD-RUNTIME-ACCEPTANCE",
            receipt_type="RUNTIME_ACCEPTANCE",
            extensions={"observation": {
                "observed_at": "2026-09-02T13:34:00+08:00",
                "target": "runtime", "target_revision": "old",
            }},
            outcome={"result": "PASS", "resulting_state": {
                "next_action": "OLD_DEEPSEEK_REPLAY"}},
            next_actions=[], unresolved=[]),
        newer_scope["candidate_id"]: _receipt(
            receipt_id="EFR-" + "2" * 32,
            goal_id="GOAL-CROSS-AI",
            task_id="FRICTION-BURNDOWN-SUPERPACKAGE",
            receipt_type="TASK_ADMISSION",
            extensions={"observation": {
                "observed_at": "2026-09-02T08:17:11.240Z",
                "target": "task", "target_revision": "scope-amendment",
            }},
            outcome={"result": "PASS", "resulting_state": {
                "resume_phase": 6,
                "status": "SAME_TASK_PHASE_6_SCOPE_AMENDMENT_AUTHORIZED",
            }},
            decisions=[],
            next_actions=[{"action": "RESUME_SAME_PACKAGE_PHASE_6"}],
            unresolved=[]),
    }

    projection = _build(
        [older_runtime, newer_scope], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-CROSS-AI"
    assert projection["current_phase"]["value"] == 6
    assert projection["current_phase"]["source"]["locator"].endswith(
        "/outcome/resulting_state/resume_phase")
    assert projection["next_action"]["value"] == {
        "action": "RESUME_SAME_PACKAGE_PHASE_6"}
    assert projection["next_action"]["source"]["task_id"] == \
        "FRICTION-BURNDOWN-SUPERPACKAGE"


def _lane_state(*, active_goal=None, lane_state="ACTIONABLE",
                phase="PHASE-4", decision="CONTINUE", action="BUILD",
                blockers=None):
    state = {
        "lane_state": lane_state,
        "current_phase": phase,
        "latest_decision": decision,
        "next_action": action,
        "blockers": [] if blockers is None else blockers,
    }
    if active_goal is not None:
        state["active_goal"] = active_goal
    return state


def _lane_case_receipt(marker, goal_id, receipt_type, state):
    return _receipt(
        receipt_id="EFR-" + marker * 32,
        goal_id=goal_id,
        receipt_type=receipt_type,
        outcome={"result": "PASS", "resulting_state": state},
        decisions=[], next_actions=[], unresolved=[])


def test_explicit_mainline_and_external_wait_parallel_lane():
    main = _chain_candidate("CAND-MAINLINE", "2026-09-03T01:00:00Z", "1")
    wait = _chain_candidate("CAND-AUTH3-WAIT", "2026-09-03T02:00:00Z", "2")
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "1", "GOAL-PHASE4", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-PHASE4")),
        wait["candidate_id"]: _lane_case_receipt(
            "2", "GOAL-AUTH3", "TASK_COMPLETED",
            _lane_state(
                lane_state="EXTERNAL_WAIT", phase="AUTH_3_WAITING",
                decision="WAIT_FOR_OPENAI", action="WAIT_FOR_OPENAI",
                blockers=["OpenAI review pending"])),
    }

    projection = _build([main, wait], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-PHASE4"
    assert projection["active_goal"]["source"]["type"] == \
        "EXPLICIT_MAINLINE_NAVIGATION"
    assert projection["parallel_lanes"] == [{
        "goal_id": "GOAL-AUTH3",
        "lane_state": "EXTERNAL_WAIT",
        "current_phase": "AUTH_3_WAITING",
        "next_action": "WAIT_FOR_OPENAI",
        "blockers": ["OpenAI review pending"],
        "source_ref": (
            "receipt:EFR-" + "2" * 32
            + "#/outcome/resulting_state/lane_state"),
    }]


def test_lane_only_external_wait_does_not_promote_itself_without_anchor():
    wait = _chain_candidate("CAND-LANE-ONLY", "2026-09-03T02:00:00Z", "3")
    receipt = _lane_case_receipt(
        "3", "GOAL-AUTH3", "CONSTRUCTION",
        _lane_state(lane_state="EXTERNAL_WAIT"))

    projection = _build(
        [wait], {wait["candidate_id"]: receipt})["projection"]

    assert projection["active_goal"]["status"] == "EVIDENCE_GAP"
    assert projection["parallel_lanes"][0]["goal_id"] == "GOAL-AUTH3"


def test_legacy_direct_goal_fallback_is_unchanged_without_new_lane_state():
    legacy = _chain_candidate("CAND-LEGACY", "2026-09-03T02:00:00Z", "4")
    receipt = _receipt(
        receipt_id="EFR-" + "4" * 32,
        goal_id="GOAL-LEGACY", receipt_type="CONSTRUCTION")

    projection = _build(
        [legacy], {legacy["candidate_id"]: receipt})["projection"]

    assert projection["active_goal"]["value"] == "GOAL-LEGACY"
    assert projection["parallel_lanes"] == []


def test_later_ordinary_direct_receipt_cannot_hijack_explicit_mainline():
    main = _chain_candidate("CAND-MAIN", "2026-09-03T01:00:00Z", "5")
    later = _chain_candidate("CAND-LATER-FIX", "2026-09-03T03:00:00Z", "6")
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "5", "GOAL-PHASE4", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-PHASE4")),
        later["candidate_id"]: _receipt(
            receipt_id="EFR-" + "6" * 32,
            goal_id="GOAL-AUTH3", receipt_type="FIX",
            outcome={"result": "PASS", "resulting_state": {
                "current_phase": "AUTH3-REPLIED",
            }}),
    }

    projection = _build([later, main], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-PHASE4"


def test_parallel_lane_becomes_actionable_without_becoming_primary():
    main = _chain_candidate("CAND-MAIN-STABLE", "2026-09-03T01:00:00Z", "7")
    waiting = _chain_candidate("CAND-WAITING", "2026-09-03T02:00:00Z", "8")
    actionable = _chain_candidate(
        "CAND-ACTIONABLE", "2026-09-03T03:00:00Z", "9")
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "7", "GOAL-PHASE4", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-PHASE4")),
        waiting["candidate_id"]: _lane_case_receipt(
            "8", "GOAL-AUTH3", "TASK_COMPLETED",
            _lane_state(lane_state="EXTERNAL_WAIT")),
        actionable["candidate_id"]: _lane_case_receipt(
            "9", "GOAL-AUTH3", "TASK_COMPLETED",
            _lane_state(
                lane_state="ACTIONABLE", phase="AUTH3-REPLIED",
                action="REVIEW_OPENAI_REPLY")),
    }

    projection = _build(
        [actionable, main, waiting], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-PHASE4"
    assert projection["parallel_lanes"][0]["lane_state"] == "ACTIONABLE"
    assert projection["parallel_lanes"][0]["current_phase"] == "AUTH3-REPLIED"


def test_closed_goal_is_suppressed_before_parallel_lane_derivation():
    main = _chain_candidate("CAND-MAIN-OPEN", "2026-09-03T01:00:00Z", "A")
    lane = _chain_candidate("CAND-LANE-CLOSED", "2026-09-03T02:00:00Z", "B")
    closeout = _chain_candidate(
        "CAND-CLOSEOUT", "2026-09-03T03:00:00Z", "C")
    closeout.update({
        "candidate_type": "TASK_CLOSEOUT",
        "evidence": {"source_revision": "EFR-" + "C" * 32},
    })
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "A", "GOAL-PHASE4", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-PHASE4")),
        lane["candidate_id"]: _lane_case_receipt(
            "B", "GOAL-CLOSED", "TASK_COMPLETED",
            _lane_state(lane_state="EXTERNAL_WAIT")),
        closeout["candidate_id"]: _receipt(
            receipt_id="EFR-" + "C" * 32,
            goal_id="GOAL-CLOSED", receipt_type="GOAL_CLOSEOUT",
            outcome={"result": "PASS", "resulting_state": {
                "status": "CLOSED"}}),
    }

    projection = _build([lane, closeout, main], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-PHASE4"
    assert projection["parallel_lanes"] == []


def test_equal_timestamp_mainline_conflict_fails_closed_independent_of_order():
    first = _chain_candidate("CAND-ANCHOR-A", "2026-09-03T04:00:00Z", "D")
    second = _chain_candidate("CAND-ANCHOR-B", "2026-09-03T04:00:00Z", "E")
    receipts = {
        first["candidate_id"]: _lane_case_receipt(
            "D", "GOAL-A", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-A")),
        second["candidate_id"]: _lane_case_receipt(
            "E", "GOAL-B", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-B")),
    }

    for candidates in ([first, second], [second, first]):
        result = _build(candidates, receipts)
        assert result["projection"]["active_goal"] == {
            "value": None,
            "status": "EVIDENCE_GAP",
            "source": None,
            "reason": "SOURCE_CONFLICT",
        }
        assert "ACTIVE_GOAL_SOURCE_CONFLICT" in result["evidence_gaps"]


def test_internal_blocked_primary_is_preserved_until_new_mainline_anchor():
    main = _chain_candidate("CAND-PRIMARY", "2026-09-03T01:00:00Z", "F")
    blocked = _chain_candidate("CAND-BLOCKED", "2026-09-03T02:00:00Z", "0")
    other = _chain_candidate("CAND-OTHER", "2026-09-03T03:00:00Z", "1")
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "F", "GOAL-PHASE4", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-PHASE4")),
        blocked["candidate_id"]: _lane_case_receipt(
            "0", "GOAL-PHASE4", "CONSTRUCTION",
            _lane_state(
                lane_state="INTERNAL_BLOCKED", phase="PHASE4-BLOCKED",
                action="RESOLVE_INTERNAL_BLOCKER",
                blockers=["Internal blocker"])),
        other["candidate_id"]: _lane_case_receipt(
            "1", "GOAL-OTHER", "CONSTRUCTION",
            _lane_state(lane_state="ACTIONABLE", phase="OTHER")),
    }

    projection = _build([other, blocked, main], receipts)["projection"]

    assert projection["active_goal"]["value"] == "GOAL-PHASE4"
    assert projection["current_phase"]["value"] == "PHASE4-BLOCKED"
    assert projection["blockers"]["value"] == ["Internal blocker"]
    assert projection["parallel_lanes"][0]["goal_id"] == "GOAL-OTHER"


def test_lane_state_is_not_inferred_from_blocker_text_or_owner():
    candidate = _chain_candidate(
        "CAND-NO-LANE-INFERENCE", "2026-09-03T02:00:00Z", "2")
    receipt = _receipt(
        receipt_id="EFR-" + "2" * 32,
        goal_id="GOAL-HOST", receipt_type="CONSTRUCTION",
        outcome={"result": "PASS", "resulting_state": {
            "current_phase": "WAITING",
            "blockers": [{"owner": "HOST_CLIENT_EXTERNAL"}],
        }})

    projection = _build(
        [candidate], {candidate["candidate_id"]: receipt})["projection"]

    assert projection["parallel_lanes"] == []


def test_parallel_lanes_are_bounded_navigation_only_and_linear_per_lane():
    main = _chain_candidate("CAND-BOUND-MAIN", "2026-09-03T01:00:00Z", "3")
    candidates = [main]
    receipts = {
        main["candidate_id"]: _lane_case_receipt(
            "3", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN")),
    }
    for index, marker in enumerate("456", 1):
        candidate = _chain_candidate(
            "CAND-LANE-%d" % index,
            "2026-09-03T0%d:00:00Z" % (index + 1), marker)
        candidates.append(candidate)
        receipt = _lane_case_receipt(
            marker, "GOAL-LANE-%d" % index, "TASK_COMPLETED",
            _lane_state(lane_state="EXTERNAL_WAIT", phase="WAIT-%d" % index))
        receipt["facts"] = [{"large": "x" * 10000}]
        receipt["history"] = ["must never be projected"]
        receipts[candidate["candidate_id"]] = receipt

    lanes = _build(candidates, receipts)["projection"]["parallel_lanes"]

    assert len(lanes) == 3
    assert all(set(lane) == {
        "goal_id", "lane_state", "current_phase", "next_action", "blockers",
        "source_ref",
    } for lane in lanes)
    assert "large" not in repr(lanes)
    assert "history" not in repr(lanes)


@pytest.mark.parametrize("missing_field", (
    "active_goal", "current_phase", "latest_decision", "next_action",
    "blockers",
))
def test_mainline_anchor_required_fields_cannot_come_from_legacy_fallbacks(
        missing_field):
    older = _chain_candidate("CAND-VALID-ANCHOR", "2026-09-08T01:00:00Z", "1")
    newer = _chain_candidate("CAND-INCOMPLETE-ANCHOR", "2026-09-08T02:00:00Z", "2")
    state = _lane_state(
        active_goal="GOAL-UNAUTHORIZED-REPLACEMENT", phase="NEW-PHASE",
        decision="NEW-DECISION", action="NEW-ACTION")
    state.pop(missing_field)
    state["resume_phase"] = "NEW-PHASE"
    incomplete = _lane_case_receipt(
        "2", "GOAL-UNAUTHORIZED-REPLACEMENT", "MAINLINE_NAVIGATION", state)
    incomplete.update({
        "decisions": ["NEW-DECISION"],
        "next_actions": ["NEW-ACTION"],
        "unresolved": [],
    })
    receipts = {
        older["candidate_id"]: _lane_case_receipt(
            "1", "GOAL-VALID", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-VALID", action="KEEP-VALID-ACTION")),
        newer["candidate_id"]: incomplete,
    }

    for candidates in ([older, newer], [newer, older]):
        projection = _build(candidates, receipts)["projection"]
        assert projection["active_goal"]["value"] == "GOAL-VALID"
        assert projection["next_action"]["value"] == "KEEP-VALID-ACTION"
        assert projection["parallel_lanes"] == []


def test_newer_five_field_navigation_without_lane_state_keeps_valid_anchor():
    older = _chain_candidate("CAND-OLDER-SIX-FIELDS", "2026-09-08T01:00:00Z", "3")
    newer = _chain_candidate("CAND-NEWER-FIVE-FIELDS", "2026-09-08T02:00:00Z", "4")
    state = _lane_state(active_goal="GOAL-MAIN", action="NEW-PHASE-B-ACTION")
    state.pop("lane_state")
    receipts = {
        older["candidate_id"]: _lane_case_receipt(
            "3", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", action="CONTINUE-OBSERVATION")),
        newer["candidate_id"]: _lane_case_receipt(
            "4", "GOAL-MAIN", "MAINLINE_NAVIGATION", state),
    }

    for candidates in ([older, newer], [newer, older]):
        projection = _build(candidates, receipts)["projection"]
        assert projection["next_action"]["value"] == "CONTINUE-OBSERVATION"
        assert projection["next_action"]["source"]["receipt_id"] == "EFR-" + "3" * 32


@pytest.mark.parametrize("later_observed_at, expected_marker", (
    ("2026-09-08T02:00:00Z", "6"),
    ("2026-09-08T00:30:00Z", "5"),
    ("2026-09-08T08:30:00+08:00", "5"),
))
def test_two_committed_navigation_receipts_follow_observation_time(
        later_observed_at, expected_marker):
    older = _chain_candidate("CAND-OLDER-COMMIT", "2026-09-08T03:00:00Z", "5")
    newer = _chain_candidate("CAND-LATER-COMMIT", "2026-09-08T04:00:00Z", "6")
    older["canonical_refs"] = {
        "checkpoint_id": "CHK-OLD", "canonical_revision": "journal:" + "5" * 64,
    }
    newer["canonical_refs"] = {
        "checkpoint_id": "CHK-NEW", "canonical_revision": "journal:" + "6" * 64,
    }
    receipts = {}
    for candidate, marker, observed_at in (
            (older, "5", "2026-09-08T01:00:00Z"),
            (newer, "6", later_observed_at)):
        receipt = _lane_case_receipt(
            marker, "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", phase="PHASE-" + marker,
                        action="ACTION-" + marker))
        receipt["extensions"] = {"observation": {"observed_at": observed_at}}
        receipts[candidate["candidate_id"]] = receipt

    for candidates in ([older, newer], [newer, older]):
        projection = _build(candidates, receipts)["projection"]
        assert projection["next_action"]["value"] == "ACTION-" + expected_marker
        assert projection["current_phase"]["value"] == "PHASE-" + expected_marker
        assert projection["next_action"]["source"]["receipt_id"] == (
            "EFR-" + expected_marker * 32)


@pytest.mark.parametrize("receipt_type", ("MAINLINE_NAVIGATION", "CONSTRUCTION"))
@pytest.mark.parametrize("lane_state", ([], {}, "UNKNOWN"))
def test_invalid_lane_state_is_ineligible_without_breaking_fresh_projection(
        receipt_type, lane_state):
    older = _chain_candidate("CAND-VALID-LANE", "2026-09-08T01:00:00Z", "7")
    newer = _chain_candidate("CAND-INVALID-LANE", "2026-09-08T02:00:00Z", "8")
    state = _lane_state(lane_state=lane_state)
    if receipt_type == "MAINLINE_NAVIGATION":
        state["active_goal"] = "GOAL-INVALID-LANE"
    receipts = {
        older["candidate_id"]: _lane_case_receipt(
            "7", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", action="KEEP-MAIN")),
        newer["candidate_id"]: _lane_case_receipt(
            "8", "GOAL-INVALID-LANE", receipt_type, state),
    }

    projection = _build([older, newer], receipts)["projection"]
    assert projection["active_goal"]["value"] == "GOAL-MAIN"
    assert projection["next_action"]["value"] == "KEEP-MAIN"
    assert projection["parallel_lanes"] == []


@pytest.mark.parametrize("candidate_change", (
    {"status": "READY_FOR_REVIEW"},
    {"canonical_refs": {}},
    {"approved_at": "NOT-A-TIMESTAMP"},
))
def test_complete_navigation_still_requires_approved_bound_orderable_candidate(
        candidate_change):
    older = _chain_candidate("CAND-VALID-GATES", "2026-09-08T01:00:00Z", "9")
    newer = _chain_candidate("CAND-INVALID-GATES", "2026-09-08T02:00:00Z", "A")
    newer.update(candidate_change)
    receipts = {
        older["candidate_id"]: _lane_case_receipt(
            "9", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", action="KEEP-MAIN")),
        newer["candidate_id"]: _lane_case_receipt(
            "A", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", action="INELIGIBLE-ACTION")),
    }

    projection = _build([older, newer], receipts)["projection"]
    assert projection["next_action"]["value"] == "KEEP-MAIN"


@pytest.mark.parametrize("active_goal", ([], {}, "", "   "))
def test_invalid_mainline_goal_identity_cannot_break_or_replace_valid_anchor(
        active_goal):
    older = _chain_candidate("CAND-GOAL-VALID", "2026-09-08T01:00:00Z", "B")
    newer = _chain_candidate("CAND-GOAL-INVALID", "2026-09-08T02:00:00Z", "C")
    receipts = {
        older["candidate_id"]: _lane_case_receipt(
            "B", "GOAL-MAIN", "MAINLINE_NAVIGATION",
            _lane_state(active_goal="GOAL-MAIN", action="KEEP-MAIN")),
        newer["candidate_id"]: _lane_case_receipt(
            "C", "GOAL-OTHER", "MAINLINE_NAVIGATION",
            _lane_state(active_goal=active_goal, action="INVALID-GOAL-ACTION")),
    }

    projection = _build([older, newer], receipts)["projection"]
    assert projection["active_goal"]["value"] == "GOAL-MAIN"
    assert projection["next_action"]["value"] == "KEEP-MAIN"
