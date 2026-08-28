"""Read-only Goal family projection derived from Goal Ledger locators."""
from copy import deepcopy


_PENDING_CANDIDATE_STATUSES = frozenset({
    "DETECTED", "PREPARED", "READY_FOR_REVIEW",
})
_READY_RESULTS = frozenset({"PASS", "PARTIAL", "NO_CHANGE"})
_CLOSEOUT_CANDIDATE_TYPES = frozenset({
    "TASK_CLOSEOUT",
    # Compatibility for Receipt Gateway records created before GOAL_CLOSEOUT
    # took precedence over a non-empty decisions section.  Exact Receipt
    # source binding remains mandatory below.
    "DECISION",
})


def approved_closeout_candidate(receipt, candidates):
    """Match the exact Canonical-bound closeout evidence used by Goal Tree."""
    if receipt.get("receipt_type") != "GOAL_CLOSEOUT":
        return False
    receipt_id = receipt.get("receipt_id")
    if not receipt_id:
        return False
    return any(
        candidate.get("candidate_type") in _CLOSEOUT_CANDIDATE_TYPES
        and candidate.get("status") == "APPROVED"
        and (candidate.get("canonical_refs") or {}).get(
            "canonical_revision")
        and (candidate.get("evidence") or {}).get("source_revision")
            == receipt_id
        for candidate in candidates
    )


def _empty_node(goal_id, project_id):
    return {
        "goal_id": goal_id,
        "project_id": project_id,
        "root_goal_id": None,
        "parent_goal_id": None,
        "relation_type": None,
        "parentage": "NOT_RECORDED",
        "lifecycle_status": "UNKNOWN",
        "result_status": "UNKNOWN",
        "receipt_refs": set(),
        "candidate_refs": set(),
        "canonical_revisions": set(),
        "handoff_refs": set(),
        "provenance_refs": set(),
        "_receipts": {},
        "_candidates": {},
        "_structure": None,
        "_latest_at": "",
    }


def _public_node(node):
    return {
        "goal_id": node["goal_id"],
        "root_goal_id": node["root_goal_id"],
        "parent_goal_id": node["parent_goal_id"],
        "relation_type": node["relation_type"],
        "parentage": node["parentage"],
        "lifecycle_status": node["lifecycle_status"],
        "result_status": node["result_status"],
        "receipt_refs": sorted(node["receipt_refs"]),
        "candidate_refs": sorted(node["candidate_refs"]),
        "canonical_revisions": sorted(node["canonical_revisions"]),
        "handoff_refs": sorted(node["handoff_refs"]),
        "provenance_refs": sorted(node["provenance_refs"]),
    }


def _structured_blocker(receipt):
    if (receipt.get("outcome") or {}).get("result") != "BLOCKED":
        return None
    state = (receipt.get("outcome") or {}).get("resulting_state")
    if not isinstance(state, dict):
        return None
    blocker = state.get("blocker")
    if isinstance(blocker, dict):
        return deepcopy(blocker)
    if "blocker_class" in state or "reason" in state:
        return {
            key: deepcopy(state[key])
            for key in ("blocker_class", "reason") if key in state
        }
    return None


def _next_action(receipt):
    actions = receipt.get("next_actions") or []
    return deepcopy(actions[0]) if actions else None


class GoalTreeProjection:
    """Project forest reader; structural authority remains Receipt evidence."""

    def __init__(self, goal_ledger):
        self.goal_ledger = goal_ledger

    def goal_current(self, project_id):
        forest = self._forest(project_id)
        roots = [node for node in forest["nodes"].values()
                 if node["relation_type"] == "ROOT"]
        live = [node for node in roots
                if self._root_lifecycle(node, forest["nodes"])
                in ("ACTIVE", "WAITING_REVIEW", "READY_FOR_CLOSEOUT", "BLOCKED")]
        candidates = live if live else roots
        if not candidates:
            return {
                "status": ("STRUCTURE_INVALID" if forest["errors"]
                           else "NOT_FOUND"),
                "project_id": project_id,
                "root_goal_id": None,
                "root_lifecycle": "UNKNOWN",
                "active_leaf": None,
                "blocker": None,
                "next_action": None,
                "evidence_gaps": sorted(set(
                    forest["evidence_gaps"] + ["NO_STRUCTURED_ROOT"])),
                "structure_errors": list(forest["errors"]),
            }
        if len(candidates) != 1:
            return {
                "status": "EVIDENCE_GAP",
                "project_id": project_id,
                "root_goal_id": None,
                "root_lifecycle": "UNKNOWN",
                "active_leaf": None,
                "blocker": None,
                "next_action": None,
                "evidence_gaps": sorted(set(
                    forest["evidence_gaps"] + ["MULTIPLE_CURRENT_ROOTS"])),
            }
        root = candidates[0]
        root_id = root["goal_id"]
        scoped = [node for node in forest["nodes"].values()
                  if node["root_goal_id"] == root_id]
        leaf_ids = self._leaf_ids(scoped)
        live_leaves = [node for node in scoped
                       if node["goal_id"] in leaf_ids
                       and node["lifecycle_status"] in (
                           "ACTIVE", "WAITING_REVIEW", "BLOCKED")]
        gaps = list(forest["evidence_gaps"])
        active_leaf = None
        if len(live_leaves) == 1:
            active_leaf = _public_node(live_leaves[0])
        elif len(live_leaves) > 1:
            gaps.append("AMBIGUOUS_ACTIVE_LEAF")
        blocked = [node for node in live_leaves
                   if node["lifecycle_status"] == "BLOCKED"]
        blocker = None
        next_action = None
        if len(blocked) == 1:
            receipt = self._latest_receipt(blocked[0])
            blocker = _structured_blocker(receipt) if receipt else None
            if blocker is None:
                gaps.append("BLOCKER_DETAILS_NOT_RECORDED")
        if active_leaf is not None:
            node = forest["nodes"][active_leaf["goal_id"]]
            receipt = self._latest_receipt(node)
            next_action = _next_action(receipt) if receipt else None
        return {
            "status": "OK" if not forest["errors"] else "STRUCTURE_INVALID",
            "project_id": project_id,
            "root_goal_id": root_id,
            "root_lifecycle": self._root_lifecycle(root, forest["nodes"]),
            "active_leaf": active_leaf,
            "blocker": blocker,
            "next_action": next_action,
            "evidence_gaps": sorted(set(gaps)),
            "structure_errors": list(forest["errors"]),
        }

    def goal_history(self, project_id, root_goal_id):
        forest = self._forest(project_id)
        root = forest["nodes"].get(root_goal_id)
        scoped = [node for node in forest["nodes"].values()
                   if node["root_goal_id"] == root_goal_id]
        if root is None or root["relation_type"] != "ROOT":
            relevant_errors = [
                error for error in forest["errors"]
                if root_goal_id in error.split(":")[1:]
            ]
            return {
                "status": ("STRUCTURE_INVALID" if relevant_errors
                           else "NOT_FOUND"),
                "project_id": project_id,
                "root_goal_id": root_goal_id,
                "tree": None,
                "nodes": [],
                "evidence_gaps": sorted(set(
                    forest["evidence_gaps"] + ["ROOT_NOT_FOUND"])),
                "structure_errors": relevant_errors,
            }
        nodes = sorted((_public_node(node) for node in scoped),
                       key=lambda item: item["goal_id"])
        scoped_ids = {node["goal_id"] for node in scoped}
        relevant_gaps = [
            gap for gap in forest["evidence_gaps"]
            if not gap.startswith("PARENTAGE_NOT_RECORDED:")
            or gap.split(":", 1)[1] in scoped_ids
        ]
        relevant_errors = [
            error for error in forest["errors"]
            if scoped_ids.intersection(error.split(":")[1:])
        ]
        return {
            "status": "OK" if not relevant_errors else "STRUCTURE_INVALID",
            "project_id": project_id,
            "root_goal_id": root_goal_id,
            "root_lifecycle": self._root_lifecycle(root, forest["nodes"]),
            "tree": self._tree(root_goal_id, scoped),
            "nodes": nodes,
            "evidence_gaps": sorted(set(relevant_gaps)),
            "structure_errors": relevant_errors,
        }

    def goal_evidence(self, project_id, goal_id):
        forest = self._forest(project_id)
        node = forest["nodes"].get(goal_id)
        if node is None:
            return {
                "status": "NOT_FOUND",
                "project_id": project_id,
                "goal_id": goal_id,
                "evidence_gaps": ["GOAL_NOT_FOUND"],
            }
        public = _public_node(node)
        relevant_errors = [
            error for error in forest["errors"]
            if goal_id in error.split(":")[1:]
        ]
        return {
            "status": "OK" if not relevant_errors else "STRUCTURE_INVALID",
            "project_id": project_id,
            "goal_id": goal_id,
            "parentage": public["parentage"],
            "receipt_refs": public["receipt_refs"],
            "candidate_refs": public["candidate_refs"],
            "canonical_revisions": public["canonical_revisions"],
            "handoff_refs": public["handoff_refs"],
            "provenance_refs": public["provenance_refs"],
            "evidence_gaps": (["PARENTAGE_NOT_RECORDED"]
                              if public["parentage"] == "NOT_RECORDED" else []),
            "structure_errors": relevant_errors,
        }

    def _forest(self, project_id):
        records = self.goal_ledger.projection_inputs(project_id)
        nodes = {}
        gaps = []
        errors = []
        for record in records:
            event = record["event"]
            goal_id = event["goal_id"]
            node = nodes.setdefault(
                goal_id, _empty_node(goal_id, event["project_id"]))
            node["_latest_at"] = max(node["_latest_at"], event["timestamp"])
            for field, target in (
                    ("receipt_ref", "receipt_refs"),
                    ("candidate_ref", "candidate_refs"),
                    ("canonical_revision", "canonical_revisions"),
                    ("handoff_ref", "handoff_refs")):
                if event.get(field):
                    node[target].add(event[field])
            candidate = record.get("candidate")
            if candidate is not None:
                if candidate.get("project_id") != event["project_id"]:
                    errors.append(
                        "SOURCE_IDENTITY_MISMATCH:%s:%s"
                        % (event["goal_id"], event["event_id"]))
                    candidate = None
            if candidate is not None:
                candidate_id = candidate.get("candidate_id")
                if candidate_id:
                    node["_candidates"][candidate_id] = candidate
                    node["candidate_refs"].add("candidate:%s" % candidate_id)
                refs = candidate.get("canonical_refs") or {}
                provenance_ids = list(refs.get("provenance_ids") or [])
                if refs.get("provenance_id"):
                    provenance_ids.append(refs["provenance_id"])
                node["provenance_refs"].update(provenance_ids)
            receipt = record.get("receipt")
            if receipt is None:
                if event.get("receipt_ref"):
                    gaps.append("UNRESOLVED_RECEIPT:%s" % event["receipt_ref"])
                continue
            if (receipt.get("project_id") != event["project_id"]
                    or receipt.get("goal_id") != event["goal_id"]):
                errors.append(
                    "SOURCE_IDENTITY_MISMATCH:%s:%s"
                    % (event["goal_id"], event["event_id"]))
                continue
            receipt_ref = "receipt:%s" % receipt["receipt_id"]
            node["receipt_refs"].add(receipt_ref)
            current = node["_receipts"].get(receipt_ref)
            if current is None or event["timestamp"] < current[0]:
                node["_receipts"][receipt_ref] = (event["timestamp"], receipt)
            goal_node = (receipt.get("extensions") or {}).get("goal_node")
            if goal_node is None:
                continue
            structure = (
                goal_node["root_goal_id"], goal_node["parent_goal_id"],
                goal_node["relation_type"],
            )
            if node["_structure"] is not None and node["_structure"] != structure:
                errors.append("STRUCTURE_CONFLICT:%s" % goal_id)
                continue
            node["_structure"] = structure
            node["root_goal_id"], node["parent_goal_id"], \
                node["relation_type"] = structure
            node["parentage"] = "RECORDED"

        for node in nodes.values():
            if node["parentage"] == "NOT_RECORDED":
                gaps.append("PARENTAGE_NOT_RECORDED:%s" % node["goal_id"])
            receipt = self._latest_receipt(node)
            if receipt is not None:
                node["result_status"] = (receipt.get("outcome") or {}).get(
                    "result") or "UNKNOWN"
            node["lifecycle_status"] = self._node_lifecycle(node)

        self._validate_structure(nodes, errors)
        return {"nodes": nodes, "evidence_gaps": gaps, "errors": errors}

    @staticmethod
    def _latest_receipt(node):
        if not node["_receipts"]:
            return None
        return sorted(
            node["_receipts"].values(),
            key=lambda item: (item[0], item[1]["receipt_id"]))[-1][1]

    def _node_lifecycle(self, node):
        receipt = self._latest_receipt(node)
        result = ((receipt.get("outcome") or {}).get("result")
                  if receipt is not None else None)
        candidates = list(node["_candidates"].values())
        closeout_approved = any(
            approved_closeout_candidate(closeout, candidates)
            for _timestamp, closeout in node["_receipts"].values()
        )
        if closeout_approved:
            return "CLOSED"
        if result == "BLOCKED":
            return "BLOCKED"
        if any(candidate.get("status") in _PENDING_CANDIDATE_STATUSES
               for candidate in candidates):
            return "WAITING_REVIEW"
        if result in _READY_RESULTS:
            return "READY_FOR_CLOSEOUT"
        return "ACTIVE" if node["receipt_refs"] or node["candidate_refs"] \
            else "UNKNOWN"

    @staticmethod
    def _root_lifecycle(root, nodes):
        scoped = [node for node in nodes.values()
                  if node["root_goal_id"] == root["goal_id"]]
        if any(node["relation_type"] == "CLOSEOUT"
               and node["lifecycle_status"] == "CLOSED" for node in scoped):
            return "CLOSED"
        if any(node["lifecycle_status"] == "BLOCKED" for node in scoped):
            return "BLOCKED"
        if any(node["lifecycle_status"] == "WAITING_REVIEW" for node in scoped):
            return "WAITING_REVIEW"
        return root["lifecycle_status"]

    @staticmethod
    def _leaf_ids(nodes):
        parents = {node["parent_goal_id"] for node in nodes
                   if node["parent_goal_id"] is not None}
        return {node["goal_id"] for node in nodes
                if node["goal_id"] not in parents}

    @staticmethod
    def _tree(root_goal_id, nodes):
        by_parent = {}
        for node in nodes:
            by_parent.setdefault(node["parent_goal_id"], []).append(node)

        def visit(goal_id):
            return {
                "goal_id": goal_id,
                "children": [visit(child["goal_id"])
                             for child in sorted(
                                 by_parent.get(goal_id, []),
                                 key=lambda item: item["goal_id"])],
            }
        return visit(root_goal_id)

    @staticmethod
    def _validate_structure(nodes, errors):
        structured = {goal_id: node for goal_id, node in nodes.items()
                      if node["parentage"] == "RECORDED"}
        for goal_id, node in structured.items():
            if node["relation_type"] == "ROOT":
                if (node["root_goal_id"] != goal_id
                        or node["parent_goal_id"] is not None):
                    errors.append("ROOT_INVARIANT:%s" % goal_id)
                continue
            parent_id = node["parent_goal_id"]
            parent = structured.get(parent_id)
            if parent is None:
                errors.append("PARENT_NOT_FOUND:%s:%s" % (goal_id, parent_id))
            elif parent["root_goal_id"] != node["root_goal_id"]:
                errors.append("CROSS_ROOT_PARENT:%s:%s" % (goal_id, parent_id))
        for start in structured:
            seen = set()
            current = start
            while current is not None and current in structured:
                if current in seen:
                    errors.append("CYCLE:%s" % start)
                    break
                seen.add(current)
                current = structured[current]["parent_goal_id"]
