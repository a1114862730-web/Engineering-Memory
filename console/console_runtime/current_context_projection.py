"""Pure read projection for the minimum engineering working context.

The projection consumes existing Canonical Recall output and exact Receipt
bytes referenced by the operational Candidate store.  It never writes
Canonical, mutates Candidate lifecycle state, consumes chat text, or treats a
Handoff Snapshot as fact.
"""
import json
from pathlib import Path

from ingestion.envelope import payload_to_bytes, validate_envelope
from ingestion.receipt import load_envelope
from runtime.jcs import canonical_json

from .contracts import receipt_semantic_profile
from .goal_projection import approved_closeout_candidate
from .receipt_schema import normalize_receipt


PROJECTION_VERSION = "EMH_CURRENT_CONTEXT_PROJECTION_V1"
FIELD_NAMES = (
    "active_goal", "current_phase", "latest_decision", "next_action",
    "blockers",
)
_PENDING_CANDIDATE_STATUSES = frozenset({
    "DETECTED", "PREPARED", "READY_FOR_REVIEW",
})
_CURRENTNESS_FIELDS = frozenset({"next_action", "blockers"})
_TASK_COMPLETION_RECEIPT_TYPES = frozenset({
    "TASK_COMPLETED", "READ_ONLY_REVIEW", "VERIFICATION",
})
_TASK_COMPLETION_RESULTS = frozenset({"PASS"})


def empty_projection(reason="DATA_MISSING"):
    """Return the complete fail-closed projection shape."""
    return {
        "projection_version": PROJECTION_VERSION,
        **{
            field: {
                "value": None,
                "status": "EVIDENCE_GAP",
                "source": None,
                "reason": reason,
            }
            for field in FIELD_NAMES
        },
    }


def _available(value, source):
    return {
        "value": value,
        "status": "AVAILABLE",
        "source": source,
        "reason": None,
    }


def _historical(value, source, *, status, reason):
    return {
        "value": value,
        "status": status,
        "source": source,
        "reason": reason,
    }


def _gap(reason):
    return {
        "value": None,
        "status": "EVIDENCE_GAP",
        "source": None,
        "reason": reason,
    }


def _exact_goal_state(receipt):
    resulting = (receipt.get("outcome") or {}).get("resulting_state")
    if not isinstance(resulting, dict):
        return {}, "/outcome/resulting_state"
    nested = resulting.get("current_context")
    if isinstance(nested, dict):
        return nested, "/outcome/resulting_state/current_context"
    return resulting, "/outcome/resulting_state"


def _explicit_receipt_decision(receipt, state, state_prefix,
                               *, allow_receipt_decisions):
    if "latest_decision" in state and state["latest_decision"] is not None:
        return state["latest_decision"], state_prefix + "/latest_decision"
    if not allow_receipt_decisions:
        return None, None
    decisions = receipt.get("decisions") or []
    if len(decisions) == 1:
        return decisions[0], "/decisions/0"
    if not decisions:
        return None, None
    comparable = []
    for index, decision in enumerate(decisions):
        if not isinstance(decision, dict):
            return None, None
        decided_at = decision.get("decided_at")
        if not isinstance(decided_at, str) or not decided_at.strip():
            return None, None
        comparable.append((decided_at, index, decision))
    latest_at = max(item[0] for item in comparable)
    latest = [item for item in comparable if item[0] == latest_at]
    if len(latest) != 1:
        return None, None
    _decided_at, index, decision = latest[0]
    return decision, "/decisions/%d" % index


def _field_values(receipt, *, structured_only=False):
    state, state_prefix = _exact_goal_state(receipt)
    values = {}

    for field in ("active_goal", "current_phase", "next_action", "blockers"):
        if field in state and state[field] is not None:
            values[field] = (state[field], state_prefix + "/" + field)

    decision, decision_path = _explicit_receipt_decision(
        receipt, state, state_prefix,
        allow_receipt_decisions=not structured_only)
    if decision is not None:
        values["latest_decision"] = (decision, decision_path)

    if structured_only:
        return values

    if "active_goal" not in values and receipt.get("goal_id"):
        values["active_goal"] = (receipt["goal_id"], "/goal_id")
    if "next_action" not in values and receipt.get("next_actions"):
        values["next_action"] = (receipt["next_actions"][0], "/next_actions/0")
    if "blockers" not in values and isinstance(receipt.get("unresolved"), list):
        values["blockers"] = (list(receipt["unresolved"]), "/unresolved")
    return values


def _load_candidate_receipt(data_dir, candidate):
    fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
    ingestion_id = fetch.get("ingestion_id")
    report_id = fetch.get("report_id")
    if not (isinstance(ingestion_id, str) and ingestion_id
            and isinstance(report_id, str) and report_id.startswith("EFR-")):
        return None
    envelope = load_envelope(str(Path(data_dir) / "ingestion"), ingestion_id)
    if envelope is None:
        return None
    validate_envelope(envelope)
    raw = json.loads(payload_to_bytes(envelope["payload"]).decode("utf-8"))
    receipt, _digest = normalize_receipt(raw)
    if (receipt.get("receipt_id") != report_id
            or receipt.get("project_id") != candidate.get("project_id")):
        return None
    return receipt


def _source(candidate, receipt, *, priority, source_type, path):
    refs = candidate.get("canonical_refs") or {}
    return {
        "priority": priority,
        "type": source_type,
        "locator": "receipt:%s#%s" % (receipt["receipt_id"], path),
        "receipt_id": receipt["receipt_id"],
        "candidate_id": candidate.get("candidate_id"),
        "candidate_status": candidate.get("status"),
        "checkpoint_id": refs.get("checkpoint_id"),
        "canonical_revision": refs.get("canonical_revision"),
    }


def _candidate_timestamp(candidate):
    return (candidate.get("approved_at") or candidate.get("rejected_at")
            or candidate.get("prepared_at") or candidate.get("created_at")
            or "")


def _checkpoint_bound(candidate):
    refs = candidate.get("canonical_refs") or {}
    return bool(refs.get("checkpoint_id") and refs.get("canonical_revision"))


def _action_name(value):
    if isinstance(value, dict):
        value = value.get("action")
    if not isinstance(value, str):
        return None
    return value.strip().upper() or None


def _qualifying_task_completion(source):
    candidate = source["candidate"]
    receipt = source["receipt"]
    receipt_type = _action_name(receipt.get("receipt_type"))
    result = _action_name((receipt.get("outcome") or {}).get("result"))
    semantic_profile, known_semantic = receipt_semantic_profile(receipt_type)
    return bool(
        candidate.get("status") == "APPROVED"
        and _checkpoint_bound(candidate)
        and known_semantic
        and semantic_profile.retrospective
        and receipt_type in _TASK_COMPLETION_RECEIPT_TYPES
        and result in _TASK_COMPLETION_RESULTS
    )


def _source_next_action_completed(source, sources):
    next_action = source["values"].get("next_action")
    if next_action is None:
        return False
    action = _action_name(next_action[0])
    goal_id = _action_name(source["receipt"].get("goal_id"))
    timestamp = source["timestamp"]
    if not action or not goal_id or not timestamp:
        return False
    return any(
        later["timestamp"] > timestamp
        and _action_name(later["receipt"].get("goal_id")) == goal_id
        and _action_name(later["receipt"].get("task_id")) == action
        and _qualifying_task_completion(later)
        for later in sources
    )


def _currentness(candidate, *, field=None, value=None):
    status = candidate.get("status")
    checkpoint_exists = _checkpoint_bound(candidate)
    reason = {
        "candidate_status": status,
        "checkpoint_exists": checkpoint_exists,
    }
    if status in _PENDING_CANDIDATE_STATUSES:
        return "AVAILABLE", None
    if status == "APPROVED" and checkpoint_exists:
        if (field == "next_action"
                and _action_name(value) == "HUMAN_REVIEW_CANDIDATE"):
            reason.update({
                "action": "HUMAN_REVIEW_CANDIDATE",
                "satisfied_by": "EXACT_SOURCE_CANDIDATE_APPROVED",
            })
            return "SUPERSEDED", reason
        # Canonical commit validates this record; it does not supersede the
        # record's unrelated actions or blockers.  Only the exact Candidate
        # review boundary above is satisfied by this lifecycle transition.
        return "AVAILABLE", None
    if status == "REJECTED":
        return "INVALID", reason
    return "EVIDENCE_GAP", reason


def _candidate_sources(candidates, project_id, data_dir, receipt_loader,
                       evidence_gaps):
    records = []
    for candidate in candidates:
        if candidate.get("project_id") != project_id:
            continue
        fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
        if not str(fetch.get("report_id") or "").startswith("EFR-"):
            continue
        status = candidate.get("status")
        if (status not in _PENDING_CANDIDATE_STATUSES
                and status not in ("APPROVED", "REJECTED")):
            continue
        try:
            receipt = receipt_loader(data_dir, candidate)
        except Exception:
            receipt = None
        if receipt is None:
            evidence_gaps.append(
                "RECEIPT_RESOLUTION_FAILED:%s" % (
                    candidate.get("candidate_id") or "UNKNOWN"))
            continue

        semantic_profile, _known_semantic = receipt_semantic_profile(
            receipt.get("receipt_type"))
        records.append((candidate, receipt, semantic_profile))

    closed_goal_ids = set()
    for candidate, receipt, _semantic_profile in records:
        goal_id = receipt.get("goal_id")
        if (goal_id
                and approved_closeout_candidate(receipt, (candidate,))):
            closed_goal_ids.add(goal_id)

    sources = []
    for candidate, receipt, semantic_profile in records:
        status = candidate.get("status")
        eligibility = semantic_profile.current_context_eligibility
        if eligibility == "INELIGIBLE":
            # Receipt/Candidate bytes remain historical evidence; the profile
            # denies direct use as live working-state fields.
            continue
        if receipt.get("goal_id") in closed_goal_ids:
            # Goal Tree treats an exact, approved, Canonical-bound closeout as
            # terminal for the complete same-Goal chain.  No reopen semantic
            # exists, so later operational Receipts cannot revive that Goal.
            continue
        conditional = eligibility == "CONDITIONAL"

        if status == "APPROVED":
            if not _checkpoint_bound(candidate):
                evidence_gaps.append(
                    "APPROVED_RECEIPT_CHECKPOINT_BINDING_MISSING:%s" % (
                        candidate.get("candidate_id") or "UNKNOWN"))
                continue
            sources.append({
                "priority": 2,
                "source_type": "APPROVED_RECEIPT_CHECKPOINT",
                "candidate": candidate,
                "receipt": receipt,
                "values": _field_values(
                    receipt, structured_only=conditional),
                "timestamp": _candidate_timestamp(candidate),
            })
            continue

        if status == "REJECTED":
            historical = _field_values(
                receipt, structured_only=conditional)
            historical = {
                field: historical[field]
                for field in _CURRENTNESS_FIELDS if field in historical
            }
            if historical:
                sources.append({
                    "priority": 4,
                    "source_type": "RECEIPT_DERIVED_STATE",
                    "candidate": candidate,
                    "receipt": receipt,
                    "values": historical,
                    "timestamp": _candidate_timestamp(candidate),
                })
            continue

        structured = _field_values(receipt, structured_only=True)
        if structured:
            sources.append({
                "priority": 3,
                "source_type": "STRUCTURED_GOAL_STATE",
                "candidate": candidate,
                "receipt": receipt,
                "values": structured,
                "timestamp": _candidate_timestamp(candidate),
            })
        if not conditional:
            sources.append({
                "priority": 4,
                "source_type": "RECEIPT_DERIVED_STATE",
                "candidate": candidate,
                "receipt": receipt,
                "values": _field_values(receipt),
                "timestamp": _candidate_timestamp(candidate),
            })
    return sources


def _select_source(field, sources, evidence_gaps):
    for priority in (2, 3, 4):
        eligible = [source for source in sources
                    if source["priority"] == priority
                    and field in source["values"]]
        if not eligible:
            continue
        latest_at = max(source["timestamp"] for source in eligible)
        latest = [source for source in eligible
                  if source["timestamp"] == latest_at]
        distinct = set()
        for source in latest:
            value = source["values"][field][0]
            signature = {"value": value}
            if field in _CURRENTNESS_FIELDS:
                signature["currentness"] = _currentness(
                    source["candidate"], field=field, value=value)[0]
                signature["source_next_action_completed"] = \
                    _source_next_action_completed(source, sources)
            distinct.add(canonical_json(signature))
        if len(distinct) != 1:
            evidence_gaps.append("%s_SOURCE_CONFLICT" % field.upper())
            return _gap("SOURCE_CONFLICT")
        chosen = sorted(
            latest,
            key=lambda source: source["candidate"].get("candidate_id") or "")[0]
        value, path = chosen["values"][field]
        source = _source(
            chosen["candidate"], chosen["receipt"], priority=priority,
            source_type=chosen["source_type"], path=path)
        if field not in _CURRENTNESS_FIELDS:
            return _available(value, source)
        if _source_next_action_completed(chosen, sources):
            evidence_gaps.append(
                "%s_SOURCE_NEXT_ACTION_COMPLETED" % field.upper())
            return _gap("SOURCE_NEXT_ACTION_COMPLETED")
        status, reason = _currentness(
            chosen["candidate"], field=field, value=value)
        if status == "AVAILABLE":
            return _available(value, source)
        return _historical(
            value, source, status=status, reason=reason)
    evidence_gaps.append("%s_DATA_MISSING" % field.upper())
    return _gap("DATA_MISSING")


def build_current_context_projection(*, recall, project_id,
                                     canonical_revision, candidates=(),
                                     data_dir=None, receipt_loader=None,
                                     canonical_decision=None):
    """Build the minimum working-context projection without side effects."""
    evidence_gaps = []
    projection = empty_projection()

    sources = _candidate_sources(
        list(candidates), project_id, data_dir,
        receipt_loader or _load_candidate_receipt, evidence_gaps)
    for field in FIELD_NAMES:
        projection[field] = _select_source(field, sources, evidence_gaps)

    if canonical_decision is not None:
        decision_id = canonical_decision.get("entity_id")
        projection["latest_decision"] = _available(
            canonical_decision,
            {
                "priority": 1,
                "type": "CANONICAL_DECISION",
                "locator": "canonical:%s" % (decision_id or "UNKNOWN"),
                "entity_id": decision_id,
                "canonical_revision": canonical_revision,
            })
        evidence_gaps = [gap for gap in evidence_gaps
                         if gap != "LATEST_DECISION_DATA_MISSING"]

    return {
        "projection": projection,
        "evidence_gaps": list(dict.fromkeys(evidence_gaps)),
    }


def project_from_gateway(gateway, *, recall, project_id,
                         canonical_revision, canonical_decision=None):
    """Read existing operational evidence through the configured gateway state."""
    try:
        candidates = gateway.write_loop.store.all()
        data_dir = gateway.data_dir
    except Exception:
        result = build_current_context_projection(
            recall=recall, project_id=project_id,
            canonical_revision=canonical_revision,
            canonical_decision=canonical_decision)
        result["evidence_gaps"].append("RECEIPT_STATE_UNAVAILABLE")
        return result
    return build_current_context_projection(
        recall=recall, project_id=project_id,
        canonical_revision=canonical_revision, candidates=candidates,
        data_dir=data_dir, canonical_decision=canonical_decision)
