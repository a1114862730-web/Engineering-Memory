"""Read-only Goal family projection derived from Goal Ledger locators."""
from copy import deepcopy
from .canonical import CanonicalSession


CORRECTION_SCHEMA = "EMH_GOAL_LIFECYCLE_CORRECTION_V1"
CORRECTION_ACTION = "INVALIDATE_ERRONEOUS_CLOSEOUT"
MACHINE_APPROVER = "EMH_MACHINE_CONTRACT"
_CLOSEOUT_TYPES = frozenset({"TASK_CLOSEOUT", "DECISION"})


def canonical_sequences(data_dir):
    """Verified checkpoint revision -> Journal sequence, read-only."""
    with CanonicalSession(data_dir) as canon:
        canon.require_current_projection()
        checkpoints = canon.engine.checkpoints
        if hasattr(checkpoints, "checkpoint_sequences"):
            return checkpoints.checkpoint_sequences()
        return {
            "journal:" + item["checkpoint_digest"]: item["last_event_sequence"]
            for item in checkpoints.all_checkpoints
        }


def approved_closeout_candidate(receipt, candidates):
    """Preserve the pre-existing exact closeout admission contract."""
    if receipt.get("receipt_type") != "GOAL_CLOSEOUT":
        return False
    receipt_id = receipt.get("receipt_id")
    if not receipt_id:
        return False
    return any(
        candidate.get("candidate_type") in _CLOSEOUT_TYPES
        and candidate.get("status") == "APPROVED"
        and (candidate.get("canonical_refs") or {}).get("canonical_revision")
        and (candidate.get("evidence") or {}).get("source_revision")
            == receipt_id
        for candidate in candidates
    )


def correction_token(receipt):
    if receipt.get("receipt_type") != "POLICY_RECONCILIATION":
        return None
    return (receipt.get("extensions") or {}).get("goal_lifecycle_correction")


def approved_correction_candidate(receipt, candidate):
    """Only an explicit local HIGH approval can activate a correction."""
    token = correction_token(receipt)
    if (not isinstance(token, dict)
            or set(token) != {"schema", "action", "target",
                                  "expected_state_before", "resulting_state"}
            or token.get("schema") != CORRECTION_SCHEMA
            or token.get("action") != CORRECTION_ACTION
            or token.get("expected_state_before") != "CLOSED"
            or token.get("resulting_state") != "ACTIVE"
            or not isinstance(token.get("target"), dict)
            or set(token["target"]) != {"receipt_id", "candidate_id",
                                         "canonical_revision"}):
        return False
    refs = candidate.get("canonical_refs") or {}
    approval = (candidate.get("commit_report") or {}).get("approval") or {}
    return bool(
        candidate.get("status") == "APPROVED"
        and refs.get("canonical_revision")
        and (candidate.get("evidence") or {}).get("source_revision")
            == receipt.get("receipt_id")
        and (candidate.get("normalize_params") or {}).get("authority_level")
            == "AUTHORITATIVE_RULING"
        and approval.get("status") == "APPROVED"
        and approval.get("approved_by") not in (None, MACHINE_APPROVER)
    )


class CorrectionTargetError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def validate_correction_target(receipt, records, sequence_by_revision):
    """Check exact canonical target and current effective state."""
    target = correction_token(receipt)["target"]
    matches = [record for record in records
               if record[0].get("receipt_id") == target["receipt_id"]]
    if len(matches) != 1:
        raise CorrectionTargetError("CORRECTION_TARGET_NOT_FOUND")
    previous, candidate = matches[0]
    if (previous.get("project_id") != receipt["project_id"]
            or previous.get("goal_id") != receipt["goal_id"]):
        raise CorrectionTargetError("CORRECTION_TARGET_IDENTITY_MISMATCH")
    if (not approved_closeout_candidate(previous, (candidate,))
            or candidate.get("candidate_id") != target["candidate_id"]
            or (candidate.get("canonical_refs") or {}).get(
                "canonical_revision") != target["canonical_revision"]):
        raise CorrectionTargetError("CORRECTION_TARGET_NOT_CANONICAL_CLOSEOUT")
    effective = effective_goal_lifecycle_state(
        receipt["project_id"], receipt["goal_id"], records,
        sequence_by_revision)
    if effective["state"] != "CLOSED" or {
            key: (effective["effective_closeout"] or {}).get(key)
            for key in target} != target:
        raise CorrectionTargetError("TARGET_NOT_CURRENT_EFFECTIVE_CLOSEOUT")


def effective_goal_lifecycle_state(project_id, goal_id, records,
                                   sequence_by_revision):
    """Fold canonical facts for one Goal in Journal order, failing closed.

    ``records`` contains (receipt, candidate) pairs. Missing sequence proof
    on an otherwise approved closeout/correction yields UNKNOWN, never ACTIVE.
    """
    ordered = []
    for receipt, candidate in records:
        if (receipt.get("project_id") != project_id
                or receipt.get("goal_id") != goal_id):
            continue
        closeout = approved_closeout_candidate(receipt, (candidate,))
        correction = approved_correction_candidate(receipt, candidate)
        if not closeout and not correction:
            continue
        revision = (candidate.get("canonical_refs") or {}).get(
            "canonical_revision")
        sequence = sequence_by_revision.get(revision)
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            return {"state": "UNKNOWN", "effective_closeout": None,
                    "reason_code": "CANONICAL_SEQUENCE_NOT_PROVEN"}
        ordered.append((sequence, receipt, candidate, closeout))
    sequences = [item[0] for item in ordered]
    if len(sequences) != len(set(sequences)):
        return {"state": "UNKNOWN", "effective_closeout": None,
                "reason_code": "CANONICAL_SEQUENCE_CONFLICT"}
    state = "ACTIVE"
    effective = None
    corrected = False
    for sequence, receipt, candidate, closeout in sorted(
            ordered, key=lambda item: item[0]):
        if closeout:
            state = "CLOSED"
            corrected = False
            effective = {
                "receipt_id": receipt["receipt_id"],
                "candidate_id": candidate["candidate_id"],
                "canonical_revision": candidate["canonical_refs"]["canonical_revision"],
                "sequence": sequence,
            }
            continue
        token = correction_token(receipt)
        if (state == "CLOSED" and token.get("expected_state_before") == "CLOSED"
                and token.get("resulting_state") == "ACTIVE"
                and token.get("target") == {
                    key: effective[key]
                    for key in ("receipt_id", "candidate_id", "canonical_revision")
                }):
            state = "ACTIVE"
            effective = None
            corrected = True
    return {"state": state, "effective_closeout": effective,
            "corrected": corrected, "reason_code": None}


_PENDING_CANDIDATE_STATUSES = frozenset({
    "DETECTED", "PREPARED", "READY_FOR_REVIEW",
})
_READY_RESULTS = frozenset({"PASS", "PARTIAL", "NO_CHANGE"})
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
        "_lifecycle_records": {},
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
        states = {node["goal_id"]: self._root_lifecycle(node, forest["nodes"])
                  for node in roots}
        # Preserve the single historical root fallback. Multiple proven
        # closeouts leave no current root. UNKNOWN is not proof of closure.
        if not roots or (len(roots) > 1 and all(s == "CLOSED" for s in states.values())):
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
                    forest["evidence_gaps"] + ([] if roots else ["NO_STRUCTURED_ROOT"]))),
                "structure_errors": list(forest["errors"]),
            }
        live = [node for node in roots if states[node["goal_id"]]
                in ("ACTIVE", "WAITING_REVIEW", "READY_FOR_CLOSEOUT", "BLOCKED")]
        candidates = live if live else roots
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
            "root_lifecycle": states[root_id],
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
        ledger = self.goal_ledger
        use_slim = (
            hasattr(ledger, "projection_inputs_for_forest")
            and "projection_inputs" not in vars(ledger)
            and getattr(type(ledger).projection_inputs, "__qualname__", None)
                == "GoalLedgerStore.projection_inputs"
        )
        if use_slim:
            records = ledger.projection_inputs_for_forest(project_id)
        else:
            records = ledger.projection_inputs(project_id)
        sequence_by_revision = getattr(
            self.goal_ledger, "sequence_by_revision", None)
        if sequence_by_revision is None:
            needs_sequence = any(
                record.get("receipt") is not None
                and record.get("candidate") is not None
                and (approved_closeout_candidate(
                    record["receipt"], (record["candidate"],))
                    or approved_correction_candidate(
                        record["receipt"], record["candidate"]))
                for record in records)
            sequence_by_revision = (
                canonical_sequences(self.goal_ledger.canonical_root)
                if needs_sequence else {})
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
            if candidate is not None and candidate.get("candidate_id"):
                node["_lifecycle_records"][candidate["candidate_id"]] = (
                    receipt, candidate)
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
            node["lifecycle_status"] = self._node_lifecycle(
                node, sequence_by_revision)

        self._validate_structure(nodes, errors)
        return {"nodes": nodes, "evidence_gaps": gaps, "errors": errors}

    @staticmethod
    def _latest_receipt(node):
        if not node["_receipts"]:
            return None
        return sorted(
            node["_receipts"].values(),
            key=lambda item: (item[0], item[1]["receipt_id"]))[-1][1]

    def _node_lifecycle(self, node, sequence_by_revision):
        receipt = self._latest_receipt(node)
        result = ((receipt.get("outcome") or {}).get("result")
                  if receipt is not None else None)
        candidates = list(node["_candidates"].values())
        effective = effective_goal_lifecycle_state(
            node["project_id"], node["goal_id"],
            node["_lifecycle_records"].values(), sequence_by_revision)
        if effective["state"] == "CLOSED":
            return "CLOSED"
        if effective["state"] == "UNKNOWN":
            return "UNKNOWN"
        if effective.get("corrected"):
            return "ACTIVE"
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
