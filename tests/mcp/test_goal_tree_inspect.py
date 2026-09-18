import json
import random

from conftest import journal_snapshot

from console_runtime.orchestrator import (
    EXACT_LOOKUP_MAX_SERIALIZED_CHARS, INSPECT_KINDS,
)
import console_runtime.orchestrator as orchestrator_module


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


def _goal_records(goal_id, count):
    records = []
    for index in range(count):
        receipt_id = "EFR-%032X" % (index + 1)
        candidate_id = "CAND-LONG-GOAL-%04d" % index
        receipt_ref = "receipt:%s" % receipt_id
        candidate_ref = "candidate:%s" % candidate_id
        revision = "journal:%064x" % (index + 1)
        receipt = {
            "receipt_id": receipt_id,
            "project_id": "project:sandbox-alpha",
            "goal_id": goal_id,
            "task_id": "TASK-LONG-GOAL-%04d" % index,
            "outcome": {"result": "PASS", "resulting_state": {}},
        }
        candidate = {
            "candidate_id": candidate_id,
            "project_id": "project:sandbox-alpha",
            "status": "APPROVED",
            "canonical_refs": {"canonical_revision": revision},
            "intake_source": {"fetch": {"report_id": receipt_id}},
        }
        records.append({
            "event": {
                "event_id": "GLE-LONG-GOAL-%04d" % index,
                "goal_id": goal_id,
                "project_id": "project:sandbox-alpha",
                "event_type": "CANDIDATE_APPROVED",
                "timestamp": "2026-09-03T00:00:00.000Z",
                "receipt_ref": receipt_ref,
                "candidate_ref": candidate_ref,
                "canonical_revision": revision,
            },
            "receipt": receipt,
            "candidate": candidate,
        })
    return records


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
        gateway.goal_ledger, "receipt_inputs", lambda _project_id: records)
    read_store = gateway.read_candidate_store()
    monkeypatch.setattr(gateway, "read_candidate_store", lambda: read_store)
    monkeypatch.setattr(
        read_store, "get",
        lambda value: candidate if value == candidate_id else None)
    monkeypatch.setattr(
        read_store, "by_receipt_id",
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


def test_exact_goal_lookup_preserves_short_shape_and_materializes_once(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    records = _goal_records("GOAL-STUB-ROOT", 1)
    materializations = 0

    def projection_inputs(_project_id):
        nonlocal materializations
        materializations += 1
        return records

    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs", projection_inputs)
    body = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier="GOAL-STUB-ROOT")

    assert materializations == 1
    assert body["status"] == "OK"
    assert body["result"]["match_status"] == "FOUND"
    assert body["result"]["identity_type"] == "GOAL"
    assert body["result"]["target"]["goal_projection"]["receipt_refs"] == [
        "receipt:EFR-" + "0" * 31 + "1"]
    assert "bounded" not in body["result"]
    assert "history_summary" not in body["result"]["target"]
    assert "exact_lookup" in INSPECT_KINDS


def test_long_goal_exact_lookup_is_bounded_balanced_and_deterministic(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    goal_id = "GOAL-HIGH-FIDELITY-LONG-LIFECYCLE"
    records = _goal_records(goal_id, 120)
    materializations = 0

    def projection_inputs(_project_id):
        nonlocal materializations
        materializations += 1
        return records

    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs", projection_inputs)
    limit_5 = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=goal_id, limit=5)
    assert materializations == 1
    limit_10 = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=goal_id, limit=10)
    assert materializations == 2
    limit_200 = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=goal_id, limit=200)
    assert materializations == 3

    for body in (limit_5, limit_10, limit_200):
        result = body["result"]
        target = result["target"]
        projection = target["goal_projection"]
        assert body["status"] == "OK"
        assert result["match_status"] == "FOUND"
        assert result["identity_type"] == "GOAL"
        assert result["bounded"] is True
        assert result["reason_code"] == "EXACT_LOOKUP_RESPONSE_BOUNDED"
        assert target["history_summary"] == {
            "receipt_count": 120,
            "candidate_count": 120,
            "canonical_revision_count": 120,
        }
        for container, field, total in (
                (target, "canonical_refs", 120),
                (projection, "receipt_refs", 120),
                (projection, "candidate_refs", 120),
                (projection, "canonical_revisions", 120),
                (projection, "evidence_gaps", 1)):
            assert (len(container[field])
                    + container["%s_omitted_count" % field]) == total
        assert (len(result["related_locators"])
                + result["omitted_related_count"]) == 240

    projection_5 = limit_5["result"]["target"]["goal_projection"]
    projection_10 = limit_10["result"]["target"]["goal_projection"]
    for field in ("receipt_refs", "candidate_refs", "canonical_revisions"):
        assert len(projection_5[field]) <= 5
        assert len(projection_10[field]) <= 10
        assert projection_10[field][:len(projection_5[field])] == \
            projection_5[field]
    related_5 = limit_5["result"]["related_locators"]
    assert len(related_5) == 5
    assert any(item.startswith("receipt:") for item in related_5)
    assert any(item.startswith("candidate:") for item in related_5)
    assert limit_10["result"]["related_locators"][:5] == related_5
    assert len(limit_200["result"]["related_locators"]) <= 200

    shuffled = list(records)
    random.Random(20260903).shuffle(shuffled)
    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs", lambda _project_id: shuffled)
    shuffled_5 = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=goal_id, limit=5)
    assert shuffled_5 == limit_5


def test_goal_exact_lookup_bounds_large_evidence_gap_collection(
        gateway_world, monkeypatch):
    gateway = gateway_world["gateway"]
    goal_id = "GOAL-MANY-EVIDENCE-GAPS"
    records = _goal_records(goal_id, 1)
    materializations = 0
    original = orchestrator_module.GoalTreeProjection.goal_evidence

    def projection_inputs(_project_id):
        nonlocal materializations
        materializations += 1
        return records

    def goal_evidence(self, project_id, identifier):
        evidence = original(self, project_id, identifier)
        evidence["evidence_gaps"] = [
            "SYNTHETIC_GAP_%04d" % index for index in range(120)]
        return evidence

    monkeypatch.setattr(
        gateway.goal_ledger, "projection_inputs", projection_inputs)
    monkeypatch.setattr(
        orchestrator_module.GoalTreeProjection, "goal_evidence", goal_evidence)
    body = gateway.inspect(
        kind="exact_lookup", project_id="project:sandbox-alpha",
        identifier=goal_id, limit=5)

    projection = body["result"]["target"]["goal_projection"]
    assert materializations == 1
    assert len(projection["evidence_gaps"]) == 5
    assert projection["evidence_gaps_omitted_count"] == 115
    assert (len(projection["evidence_gaps"])
            + projection["evidence_gaps_omitted_count"]) == 120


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
        gateway.goal_ledger, "receipt_inputs",
        lambda _project_id: [{
            "receipt": receipt, "candidate": candidate, "event": {}}])
    read_store = gateway.read_candidate_store()
    monkeypatch.setattr(gateway, "read_candidate_store", lambda: read_store)
    monkeypatch.setattr(
        read_store, "by_receipt_id",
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
