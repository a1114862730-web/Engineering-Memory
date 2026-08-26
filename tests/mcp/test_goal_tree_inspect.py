from conftest import journal_snapshot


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
