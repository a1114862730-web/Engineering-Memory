import json

from conftest import journal_snapshot

from console_runtime.orchestrator import (
    EXACT_LOOKUP_MAX_SERIALIZED_CHARS, INSPECT_KINDS,
)


class StubGoalProjection:
    def goal_current(self, project_id):
        return {
            "status": "OK",
            "project_id": project_id,
            "root_goal_id": "GOAL-STUB-ROOT",
            "root_lifecycle": "ACTIVE",
            "active_leaf": None,
            "blocker": None,
            "next_action": None,
            "evidence_gaps": [],
            "structure_errors": [],
        }

    def goal_history(self, project_id, root_goal_id):
        if root_goal_id == "GOAL-NOT-FOUND":
            return {
                "status": "NOT_FOUND",
                "project_id": project_id,
                "root_goal_id": root_goal_id,
                "tree": None,
                "nodes": [],
                "evidence_gaps": ["ROOT_NOT_FOUND"],
            }
        return {
            "status": "OK",
            "project_id": project_id,
            "root_goal_id": root_goal_id,
            "tree": {"goal_id": root_goal_id, "children": []},
            "nodes": [],
            "evidence_gaps": [],
            "structure_errors": [],
        }

    def goal_evidence(self, project_id, goal_id):
        return {
            "status": "OK",
            "project_id": project_id,
            "goal_id": goal_id,
            "receipt_refs": ["receipt:EFR-" + "A" * 32],
            "candidate_refs": [],
            "canonical_revisions": [],
            "handoff_refs": [],
            "provenance_refs": [],
            "evidence_gaps": [],
        }


def test_goal_inspect_kinds_are_read_only_and_deterministic(gateway_world):
    gateway = gateway_world["gateway"]
    gateway.goal_projection = StubGoalProjection()
    before = journal_snapshot(gateway_world["canonical"])

    current = gateway.inspect(
        kind="goal_current", project_id="project:sandbox-alpha")
    history = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha",
        identifier="GOAL-STUB-ROOT")
    evidence = gateway.inspect(
        kind="goal_evidence", project_id="project:sandbox-alpha",
        identifier="GOAL-STUB-ROOT")

    assert current["status"] == "OK"
    assert current["result"]["root_goal_id"] == "GOAL-STUB-ROOT"
    assert history["result"]["tree"] == {
        "goal_id": "GOAL-STUB-ROOT", "children": []}
    assert evidence["result"]["receipt_refs"] == [
        "receipt:EFR-" + "A" * 32]
    assert journal_snapshot(gateway_world["canonical"]) == before


def test_goal_inspect_unknown_and_missing_identifier_fail_closed(gateway_world):
    gateway = gateway_world["gateway"]
    gateway.goal_projection = StubGoalProjection()

    unknown = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha",
        identifier="GOAL-NOT-FOUND")
    missing_history = gateway.inspect(
        kind="goal_history", project_id="project:sandbox-alpha")
    missing_evidence = gateway.inspect(
        kind="goal_evidence", project_id="project:sandbox-alpha")

    assert unknown["status"] == "NOT_FOUND"
    assert unknown["result"]["evidence_gaps"] == ["ROOT_NOT_FOUND"]
    assert missing_history["status"] == "INVALID_REQUEST"
    assert missing_history["result"]["error_code"] == "GOAL_ID_REQUIRED"
    assert missing_evidence["status"] == "INVALID_REQUEST"
    assert missing_evidence["result"]["error_code"] == "GOAL_ID_REQUIRED"


def test_exact_lookup_is_deterministic_bounded_and_has_no_fuzzy_fallback(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    receipt_id = "EFR-" + "A" * 32
    candidate_id = "CAND-EXACT-ONE"
    receipt = {
        "receipt_id": receipt_id,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-EXACT-ONE",
        "task_id": "TASK-EXACT-ONE",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "READY_FOR_REVIEW"},
        },
    }
    candidate = {
        "candidate_id": candidate_id,
        "project_id": "project:sandbox-alpha",
        "status": "APPROVED",
        "claim": "UNRELATED_BODY_MUST_NOT_EGRESS",
        "review_packet": {"body": "UNRELATED_REVIEW_PACKET"},
        "canonical_refs": {
            "canonical_revision": "journal:exact",
            "checkpoint_id": "CHK-EXACT",
        },
        "intake_source": {"fetch": {"report_id": receipt_id}},
    }
    second = dict(receipt, receipt_id="EFR-" + "B" * 32)
    second["task_id"] = "TASK-AMBIGUOUS"
    third = dict(receipt, receipt_id="EFR-" + "C" * 32)
    third["task_id"] = "TASK-AMBIGUOUS"
    records = [
        {"receipt": receipt, "candidate": candidate, "event": {}},
        {"receipt": second, "candidate": None, "event": {}},
        {"receipt": third, "candidate": None, "event": {}},
    ]
    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs", lambda _project_id: records)
    monkeypatch.setattr(
        gateway.write_loop.store, "get",
        lambda value: candidate if value == candidate_id else None)
    monkeypatch.setattr(
        gateway.write_loop.store, "by_receipt_id",
        lambda value: [candidate] if value == receipt_id else [])

    receipt_found = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=receipt_id)
    candidate_found = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=candidate_id)
    task_found = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="TASK-EXACT-ONE")
    ambiguous = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="TASK-AMBIGUOUS")
    unknown = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="TASK-EXACT")

    for body, identity_type in (
            (receipt_found, "RECEIPT"),
            (candidate_found, "CANDIDATE"),
            (task_found, "TASK")):
        result = body["result"]
        assert result["match_status"] == "FOUND"
        assert result["identity_type"] == identity_type
        assert result["target"]["outcome"]["resulting_state"] == {
            "status": "READY_FOR_REVIEW"}
        assert result["target"]["candidate_id"] == candidate_id
        assert result["target"]["canonical_refs"] == {
            "canonical_revision": "journal:exact",
            "checkpoint_id": "CHK-EXACT",
        }
        rendered = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        assert len(rendered) <= EXACT_LOOKUP_MAX_SERIALIZED_CHARS
        assert "UNRELATED_BODY_MUST_NOT_EGRESS" not in rendered
        assert "UNRELATED_REVIEW_PACKET" not in rendered
    assert ambiguous["result"]["match_status"] == "AMBIGUOUS"
    assert ambiguous["result"]["target"] is None
    assert unknown["result"]["match_status"] == "NOT_FOUND"
    assert unknown["result"]["target"] is None
    assert gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="EXACT-ONE")["result"]["match_status"] == "NOT_FOUND"


def test_exact_goal_lookup_reuses_goal_projection(gateway_world):
    gateway = gateway_world["gateway"]
    gateway.goal_projection = StubGoalProjection()
    body = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="GOAL-STUB-ROOT")

    assert body["result"]["match_status"] == "FOUND"
    assert body["result"]["identity_type"] == "GOAL"
    assert body["result"]["target"]["goal_projection"]["receipt_refs"] == [
        "receipt:EFR-" + "A" * 32]
    assert "exact_lookup" in INSPECT_KINDS


def test_exact_lookup_oversized_resulting_state_returns_valid_bounded_gap(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    receipt_id = "EFR-" + "D" * 32
    candidate_id = "CAND-OVERSIZED-STATE"
    receipt = {
        "receipt_id": receipt_id,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-OVERSIZED-STATE",
        "task_id": "TASK-OVERSIZED-STATE",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"detail": "x" * 40000},
        },
    }
    candidate = {
        "candidate_id": candidate_id,
        "project_id": "project:sandbox-alpha",
        "status": "APPROVED",
        "canonical_refs": {"canonical_revision": "journal:bounded"},
        "intake_source": {"fetch": {"report_id": receipt_id}},
    }
    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs",
        lambda _project_id: [{
            "receipt": receipt, "candidate": candidate, "event": {}}])
    monkeypatch.setattr(
        gateway.write_loop.store, "by_receipt_id",
        lambda value: [candidate] if value == receipt_id else [])

    body = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=receipt_id)
    rendered = json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    assert body["status"] == "EVIDENCE_GAP"
    assert body["result"]["match_status"] == "FOUND"
    assert body["result"]["target"]["receipt_id"] == receipt_id
    assert body["result"]["target"]["candidate_id"] == candidate_id
    assert body["result"]["target"]["canonical_refs"] == {
        "canonical_revision": "journal:bounded"}
    assert body["result"]["target"]["outcome"]["resulting_state"][
        "reason_code"] == "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED"
    assert len(rendered) <= EXACT_LOOKUP_MAX_SERIALIZED_CHARS
    assert json.loads(rendered)["result"]["identifier"] == receipt_id
