from console.console_runtime.goal_projection import GoalTreeProjection
from console.console_runtime.receipt_schema import normalize_receipt


PROJECT_ID = "project:engineering-memory"


class FakeLedger:
    def __init__(self, records):
        self.records = records
        self.sequence_by_revision = {
            (record.get("candidate") or {}).get("canonical_refs", {}).get(
                "canonical_revision"): index + 1
            for index, record in enumerate(records)
            if (record.get("candidate") or {}).get("canonical_refs", {}).get(
                "canonical_revision")
        }

    def projection_inputs(self, project_id=None):
        return [record for record in self.records
                if project_id is None
                or record["event"]["project_id"] == project_id]


def _goal_node(root, parent, role):
    return {
        "version": "EMH_GOAL_NODE_V1",
        "root_goal_id": root,
        "parent_goal_id": parent,
        "relation_type": role,
    }


def _receipt(goal_id, *, root=None, parent=None, role=None, result="PASS",
             resulting_state=None, receipt_type="CONSTRUCTION",
             next_actions=None):
    value = {
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "project_id": PROJECT_ID,
        "goal_id": goal_id,
        "task_id": goal_id + "-TASK",
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": receipt_type,
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {
            "result": result,
            "resulting_state": resulting_state or {},
        },
        "git": {"before": None, "after": None},
        "facts": [],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": list(next_actions or []),
        "constraints": [],
        "evidence": [],
    }
    if role is not None:
        value["extensions"] = {
            "goal_node": _goal_node(root, parent, role),
        }
    return normalize_receipt(value)[0]


def _record(receipt, *, candidate_status="REJECTED", index=0,
            candidate_type=None, source_revision=None):
    candidate_id = "CAND-FIXTURE-%03d" % index
    candidate = {
        "candidate_id": candidate_id,
        "candidate_type": candidate_type or (
            "TASK_CLOSEOUT"
            if receipt["receipt_type"] == "GOAL_CLOSEOUT"
            else "EXPLICIT_REMEMBER"),
        "project_id": PROJECT_ID,
        "status": candidate_status,
        "evidence": {
            "source_revision": (source_revision
                                if source_revision is not None
                                else receipt["receipt_id"]),
        },
    }
    if candidate_status == "APPROVED":
        candidate["canonical_refs"] = {
            "canonical_revision": "journal:" + ("%064x" % (index + 1)),
            "provenance_id": "PROV-FIXTURE-%03d" % index,
        }
    event = {
        "goal_id": receipt["goal_id"],
        "project_id": PROJECT_ID,
        "event_type": "CANDIDATE_READY",
        "timestamp": "2026-08-26T00:%02d:00.000Z" % index,
        "receipt_ref": "receipt:%s" % receipt["receipt_id"],
        "candidate_ref": "candidate:%s" % candidate_id,
    }
    if candidate_status == "APPROVED":
        event["canonical_revision"] = candidate["canonical_refs"][
            "canonical_revision"]
    return {"event": event, "candidate": candidate, "receipt": receipt}


def _projection(receipts, statuses=None):
    statuses = statuses or {}
    records = [_record(
        receipt,
        candidate_status=statuses.get(receipt["goal_id"], "REJECTED"),
        index=index)
        for index, receipt in enumerate(receipts)]
    return GoalTreeProjection(FakeLedger(records))


def test_root_audit_construction_closeout_tree_is_deterministic():
    root = "GOAL-TREE-ROOT"
    receipts = [
        _receipt(root, root=root, parent=None, role="ROOT"),
        _receipt("GOAL-TREE-AUDIT", root=root, parent=root, role="AUDIT"),
        _receipt("GOAL-TREE-CONSTRUCTION", root=root, parent=root,
                 role="CONSTRUCTION"),
        _receipt("GOAL-TREE-CLOSEOUT", root=root, parent=root,
                 role="CLOSEOUT"),
    ]
    projection = _projection(receipts)

    first = projection.goal_history(PROJECT_ID, root)
    second = projection.goal_history(PROJECT_ID, root)

    assert first == second
    assert first["status"] == "OK"
    assert first["tree"] == {
        "goal_id": root,
        "children": [
            {"goal_id": "GOAL-TREE-AUDIT", "children": []},
            {"goal_id": "GOAL-TREE-CLOSEOUT", "children": []},
            {"goal_id": "GOAL-TREE-CONSTRUCTION", "children": []},
        ],
    }
    assert first["root_lifecycle"] != "CLOSED"


def test_nested_fix_review_retest_chain_preserves_parent_and_root():
    root = "GOAL-FIX-ROOT"
    construction = "GOAL-FIX-CONSTRUCTION"
    fix = "GOAL-FIX-ONE"
    receipts = [
        _receipt(root, root=root, parent=None, role="ROOT"),
        _receipt(construction, root=root, parent=root, role="CONSTRUCTION"),
        _receipt(fix, root=root, parent=construction, role="FIX"),
        _receipt("GOAL-FIX-REVIEW", root=root, parent=fix, role="REVIEW"),
        _receipt("GOAL-FIX-RETEST", root=root, parent=fix, role="RETEST"),
    ]

    history = _projection(receipts).goal_history(PROJECT_ID, root)
    nodes = {node["goal_id"]: node for node in history["nodes"]}

    assert history["status"] == "OK"
    assert nodes[fix]["parent_goal_id"] == construction
    assert nodes["GOAL-FIX-REVIEW"]["root_goal_id"] == root
    assert nodes["GOAL-FIX-RETEST"]["parent_goal_id"] == fix


def test_blocker_projects_blocked_external_without_failed_or_closed():
    root = "GOAL-BLOCKED-ROOT"
    blocker = "GOAL-BLOCKED-HOST"
    receipts = [
        _receipt(root, root=root, parent=None, role="ROOT"),
        _receipt(
            blocker, root=root, parent=root, role="BLOCKER", result="BLOCKED",
            resulting_state={
                "blocker_class": "BLOCKED_EXTERNAL",
                "reason": "HOST_INTEGRATION_REQUIRED",
            },
            next_actions=[{"action": "WAIT_FOR_HOST_CAPABILITY"}],
        ),
    ]

    current = _projection(receipts).goal_current(PROJECT_ID)

    assert current["root_lifecycle"] == "BLOCKED"
    assert current["active_leaf"]["goal_id"] == blocker
    assert current["active_leaf"]["result_status"] == "BLOCKED"
    assert current["blocker"] == {
        "blocker_class": "BLOCKED_EXTERNAL",
        "reason": "HOST_INTEGRATION_REQUIRED",
    }
    assert current["next_action"] == {"action": "WAIT_FOR_HOST_CAPABILITY"}


def test_old_receipt_and_goal_name_do_not_create_parentage():
    receipt = _receipt("GOAL-X-1-A")
    projection = _projection([receipt])

    evidence = projection.goal_evidence(PROJECT_ID, "GOAL-X-1-A")
    history = projection.goal_history(PROJECT_ID, "GOAL-X-1")

    assert evidence["status"] == "OK"
    assert evidence["parentage"] == "NOT_RECORDED"
    assert evidence["evidence_gaps"] == ["PARENTAGE_NOT_RECORDED"]
    assert history["status"] == "NOT_FOUND"


def test_cross_root_parent_and_cycle_fail_closed():
    root_a = _receipt(
        "GOAL-ROOT-A", root="GOAL-ROOT-A", parent=None, role="ROOT")
    root_b = _receipt(
        "GOAL-ROOT-B", root="GOAL-ROOT-B", parent=None, role="ROOT")
    cross = _receipt(
        "GOAL-CROSS-CHILD", root="GOAL-ROOT-A", parent="GOAL-ROOT-B",
        role="FIX")
    cycle_a = _receipt(
        "GOAL-CYCLE-A", root="GOAL-ROOT-A", parent="GOAL-CYCLE-B",
        role="FIX")
    cycle_b = _receipt(
        "GOAL-CYCLE-B", root="GOAL-ROOT-A", parent="GOAL-CYCLE-A",
        role="REVIEW")

    history = _projection(
        [root_a, root_b, cross, cycle_a, cycle_b]).goal_history(
            PROJECT_ID, "GOAL-ROOT-A")

    assert history["status"] == "STRUCTURE_INVALID"
    assert any(error.startswith("CROSS_ROOT_PARENT:GOAL-CROSS-CHILD")
               for error in history["structure_errors"])
    assert any(error.startswith("CYCLE:GOAL-CYCLE-")
               for error in history["structure_errors"])


def test_root_closes_only_with_approved_structured_closeout_evidence():
    root = "GOAL-CLOSE-ROOT"
    closeout = "GOAL-CLOSE-NODE"
    receipts = [
        _receipt(root, root=root, parent=None, role="ROOT"),
        _receipt(closeout, root=root, parent=root, role="CLOSEOUT",
                 receipt_type="GOAL_CLOSEOUT"),
    ]

    not_closed = _projection(receipts).goal_history(PROJECT_ID, root)
    closed = _projection(
        receipts, statuses={closeout: "APPROVED"}).goal_history(
            PROJECT_ID, root)

    assert not_closed["root_lifecycle"] != "CLOSED"
    assert closed["root_lifecycle"] == "CLOSED"


def test_fix_role_closes_from_source_bound_approved_closeout():
    root = "GOAL-FIX-CLOSE-ROOT"
    fix = "GOAL-FIX-CLOSE-NODE"
    root_receipt = _receipt(root, root=root, parent=None, role="ROOT",
                            result="BLOCKED")
    construction = _receipt(fix, root=root, parent=root, role="FIX")
    closeout = _receipt(
        fix, root=root, parent=root, role="FIX", result="PARTIAL",
        resulting_state={"status": "CLOSED_WITH_EVIDENCE_GAP"},
        receipt_type="GOAL_CLOSEOUT")
    records = [
        _record(root_receipt, index=0),
        _record(construction, index=1),
        _record(closeout, candidate_status="APPROVED", index=2),
    ]

    history = GoalTreeProjection(FakeLedger(records)).goal_history(
        PROJECT_ID, root)
    nodes = {node["goal_id"]: node for node in history["nodes"]}

    assert nodes[fix]["relation_type"] == "FIX"
    assert nodes[fix]["lifecycle_status"] == "CLOSED"
    assert history["root_lifecycle"] == "BLOCKED"


def test_closeout_candidate_must_be_bound_to_exact_receipt():
    root = "GOAL-BOUND-CLOSE-ROOT"
    fix = "GOAL-BOUND-CLOSE-NODE"
    receipts = [
        _receipt(root, root=root, parent=None, role="ROOT"),
        _receipt(fix, root=root, parent=root, role="FIX",
                 receipt_type="GOAL_CLOSEOUT"),
    ]
    records = [
        _record(receipts[0], index=0),
        _record(receipts[1], candidate_status="APPROVED", index=1,
                source_revision="EFR-OTHER-RECEIPT"),
    ]

    history = GoalTreeProjection(FakeLedger(records)).goal_history(
        PROJECT_ID, root)
    nodes = {node["goal_id"]: node for node in history["nodes"]}

    assert nodes[fix]["lifecycle_status"] == "READY_FOR_CLOSEOUT"


def test_legacy_decision_closeout_remains_valid_when_exactly_bound():
    root = "GOAL-LEGACY-CLOSE-ROOT"
    fix = "GOAL-LEGACY-CLOSE-NODE"
    root_receipt = _receipt(root, root=root, parent=None, role="ROOT")
    closeout = _receipt(
        fix, root=root, parent=root, role="FIX", receipt_type="GOAL_CLOSEOUT")
    later = _receipt(fix, root=root, parent=root, role="FIX")
    records = [
        _record(root_receipt, index=0),
        _record(closeout, candidate_status="APPROVED", index=1,
                candidate_type="DECISION"),
        _record(later, index=2),
    ]

    history = GoalTreeProjection(FakeLedger(records)).goal_history(
        PROJECT_ID, root)
    nodes = {node["goal_id"]: node for node in history["nodes"]}

    assert nodes[fix]["lifecycle_status"] == "CLOSED"


def test_unknown_goal_and_root_return_explicit_not_found():
    projection = _projection([])

    assert projection.goal_history(
        PROJECT_ID, "GOAL-NOT-FOUND")["status"] == "NOT_FOUND"
    assert projection.goal_evidence(
        PROJECT_ID, "GOAL-NOT-FOUND")["status"] == "NOT_FOUND"


def test_history_scopes_parentage_gaps_to_requested_root():
    root = "GOAL-SCOPED-ROOT"
    structured = _receipt(root, root=root, parent=None, role="ROOT")
    unrelated_legacy = _receipt("GOAL-UNRELATED-LEGACY")

    history = _projection([structured, unrelated_legacy]).goal_history(
        PROJECT_ID, root)

    assert history["status"] == "OK"
    assert history["evidence_gaps"] == []


def test_receipt_event_identity_mismatch_fails_closed():
    root = "GOAL-IDENTITY-ROOT"
    receipt = _receipt(root, root=root, parent=None, role="ROOT")
    record = _record(receipt)
    record["event"]["event_id"] = "GLE-" + "A" * 32
    record["event"]["goal_id"] = "GOAL-IDENTITY-OTHER"
    projection = GoalTreeProjection(FakeLedger([record]))

    current = projection.goal_current(PROJECT_ID)

    assert current["status"] == "STRUCTURE_INVALID"
    assert current["root_goal_id"] is None
    assert current["structure_errors"][0].startswith(
        "SOURCE_IDENTITY_MISMATCH:GOAL-IDENTITY-OTHER:")
