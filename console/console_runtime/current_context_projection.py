"""Pure read projection for the minimum engineering working context.

The projection consumes existing Canonical Recall output and exact Receipt
bytes referenced by the operational Candidate store.  It never writes
Canonical, mutates Candidate lifecycle state, consumes chat text, or treats a
Handoff Snapshot as fact.
"""
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from ingestion.envelope import payload_to_bytes, validate_envelope
from ingestion.receipt import _envelope_dir, load_envelope
from runtime.jcs import canonical_json

from .json_snapshot import detach_json_snapshot

_DEFAULT_LOAD_ENVELOPE = load_envelope
_RECEIPT_CACHE = {}
_RECEIPT_CACHE_LOCK = threading.RLock()
_RECEIPT_CACHE_MAX = 8192
_PROJECTION_RECEIPT_FIELDS = (
    "receipt_id", "project_id", "goal_id", "task_id", "receipt_type",
    "outcome", "decisions", "next_actions", "unresolved", "extensions",
)

from .contracts import (
    CURRENT_CONTEXT_LANE_STATES, MAINLINE_NAVIGATION_REQUIRED_FIELDS,
    receipt_semantic_profile,
)
from .goal_projection import (approved_closeout_candidate,
                             approved_correction_candidate,
                             canonical_sequences,
                             effective_goal_lifecycle_state)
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
_NAVIGATION_ANCHOR_FIELDS = (
    "current_phase", "latest_decision", "next_action",
)
_TASK_COMPLETION_RECEIPT_TYPES = frozenset({
    "TASK_COMPLETED", "READ_ONLY_REVIEW", "VERIFICATION",
})
_TASK_COMPLETION_RESULTS = frozenset({"PASS"})
_POLICY_RECEIPT_TYPES = frozenset({"POLICY_RECONCILIATION"})
_MAINLINE_NAVIGATION_RECEIPT_TYPE = "MAINLINE_NAVIGATION"
_LANE_STATES = frozenset(CURRENT_CONTEXT_LANE_STATES)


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
        "parallel_lanes": [],
        "inert_navigation": [],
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

    for field in (
            "active_goal", "lane_state", "current_phase", "next_action",
            "blockers"):
        if field in state and state[field] is not None:
            values[field] = (state[field], state_prefix + "/" + field)
    if ("current_phase" not in values
            and state.get("resume_phase") is not None):
        values["current_phase"] = (
            state["resume_phase"], state_prefix + "/resume_phase")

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


def _policy_execution_anchor(receipt):
    """Return true only for policy records that explicitly keep work active."""
    state, _state_prefix = _exact_goal_state(receipt)
    return bool(
        state.get("active_goal")
        or state.get("git_closeout_deferred") is True
        or state.get("execution_active") is True
    )


def _source_field_values(receipt, *, structured_only=False):
    values = _field_values(receipt, structured_only=structured_only)
    receipt_type = _action_name(receipt.get("receipt_type"))
    state, _state_prefix = _exact_goal_state(receipt)
    if (receipt_type != _MAINLINE_NAVIGATION_RECEIPT_TYPE
            and state.get("lane_state") is not None
            and "active_goal" not in state):
        # New lane-only facts never inherit the legacy /goal_id mainline
        # fallback.  Historical Receipts without lane_state retain it.
        values.pop("active_goal", None)
    if (receipt_type in _POLICY_RECEIPT_TYPES
            and not _policy_execution_anchor(receipt)):
        # A standing policy remains relevant evidence, but it cannot become the
        # active execution merely because its Receipt is newer.
        values.pop("active_goal", None)
    elif (receipt_type in _POLICY_RECEIPT_TYPES
          and "active_goal" not in values and receipt.get("goal_id")):
        values["active_goal"] = (receipt["goal_id"], "/goal_id")
    return values


def _load_candidate_receipt(data_dir, candidate):
    fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
    ingestion_id = fetch.get("ingestion_id")
    report_id = fetch.get("report_id")
    if not (isinstance(ingestion_id, str) and ingestion_id
            and isinstance(report_id, str) and report_id.startswith("EFR-")):
        return None
    root = str(Path(data_dir) / "ingestion")
    stat_key = None
    if load_envelope is _DEFAULT_LOAD_ENVELOPE:
        env_path = os.path.join(_envelope_dir(root), ingestion_id + ".json")
        try:
            st = os.stat(env_path)
            stat_key = (env_path, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            return None
        with _RECEIPT_CACHE_LOCK:
            cached = _RECEIPT_CACHE.get(stat_key)
        if cached is not None:
            cached_rid, cached_pid, cached_slim = cached
            if (cached_rid != report_id
                    or cached_pid != candidate.get("project_id")):
                return None
            return detach_json_snapshot(cached_slim)
    envelope = load_envelope(root, ingestion_id)
    if envelope is None:
        return None
    validate_envelope(envelope)
    raw = json.loads(payload_to_bytes(envelope["payload"]).decode("utf-8"))
    receipt, _digest = normalize_receipt(raw)
    if stat_key is not None:
        slim = {
            key: detach_json_snapshot(receipt[key])
            for key in _PROJECTION_RECEIPT_FIELDS
            if key in receipt
        }
        entry = (
            receipt.get("receipt_id"),
            receipt.get("project_id"),
            slim,
        )
        with _RECEIPT_CACHE_LOCK:
            if len(_RECEIPT_CACHE) >= _RECEIPT_CACHE_MAX:
                _RECEIPT_CACHE.pop(next(iter(_RECEIPT_CACHE)))
            _RECEIPT_CACHE[stat_key] = entry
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
        "goal_id": receipt.get("goal_id"),
        "task_id": receipt.get("task_id"),
        "receipt_type": receipt.get("receipt_type"),
    }


def _candidate_timestamp(candidate):
    return (candidate.get("approved_at") or candidate.get("rejected_at")
            or candidate.get("prepared_at") or candidate.get("created_at")
            or "")


def _normalized_timestamp(value):
    """Return an RFC3339 value in UTC so offsets compare chronologically."""
    if not isinstance(value, str) or not value.strip():
        return ""
    source = value.strip()
    try:
        parsed = datetime.fromisoformat(
            source[:-1] + "+00:00" if source.endswith("Z") else source)
    except ValueError:
        # Receipt and Candidate schemas already validate machine timestamps.
        # Keeping an invalid value deterministic preserves fail-closed
        # diagnostics without inventing a time.
        return source
    if parsed.tzinfo is None:
        return source
    return parsed.astimezone(timezone.utc).isoformat(
        timespec="microseconds").replace("+00:00", "Z")


def _source_timestamp(candidate, receipt):
    observation = (receipt.get("extensions") or {}).get("observation") or {}
    observed_at = observation.get("observed_at")
    if isinstance(observed_at, str) and observed_at.strip():
        return _normalized_timestamp(observed_at)
    evidence = candidate.get("evidence") or {}
    observation_time = evidence.get("observation_time")
    if isinstance(observation_time, str) and observation_time.strip():
        return _normalized_timestamp(observation_time)
    return _normalized_timestamp(_candidate_timestamp(candidate))


def _valid_rfc3339_utc_comparable(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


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
                       evidence_gaps, sequence_by_revision,
                       inert_navigation):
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

    by_goal = {}
    for candidate, receipt, _semantic_profile in records:
        if receipt.get("goal_id"):
            by_goal.setdefault(receipt["goal_id"], []).append(
                (receipt, candidate))
    closed_goal_ids = set()
    unknown_goal_ids = set()
    if callable(sequence_by_revision):
        needs_sequence = any(
            approved_closeout_candidate(receipt, (candidate,))
            or approved_correction_candidate(receipt, candidate)
            for candidate, receipt, _profile in records)
        sequence_by_revision = sequence_by_revision() if needs_sequence else {}
    for goal_id, facts in by_goal.items():
        effective = effective_goal_lifecycle_state(
            project_id, goal_id, facts, sequence_by_revision)
        if effective["state"] == "CLOSED":
            closed_goal_ids.add(goal_id)
        elif effective["state"] == "UNKNOWN":
            evidence_gaps.append("GOAL_LIFECYCLE_SEQUENCE_GAP:%s" % goal_id)
            unknown_goal_ids.add(goal_id)

    sources = []
    for candidate, receipt, semantic_profile in records:
        status = candidate.get("status")
        eligibility = semantic_profile.current_context_eligibility
        if eligibility == "INELIGIBLE":
            # Receipt/Candidate bytes remain historical evidence; the profile
            # denies direct use as live working-state fields.
            continue
        if receipt.get("goal_id") in closed_goal_ids:
            if (receipt.get("receipt_type") == _MAINLINE_NAVIGATION_RECEIPT_TYPE
                    and status == "APPROVED" and _checkpoint_bound(candidate)):
                inert_navigation.append({
                    "receipt_id": receipt["receipt_id"],
                    "navigation_effective": False,
                    "reason_code": "NAVIGATION_INERT:GOAL_EFFECTIVELY_CLOSED",
                })
            continue
        if receipt.get("goal_id") in unknown_goal_ids:
            continue
        receipt_type = _action_name(receipt.get("receipt_type"))
        state, _state_prefix = _exact_goal_state(receipt)
        if (receipt_type == _MAINLINE_NAVIGATION_RECEIPT_TYPE
                and isinstance(state.get("active_goal"), str)
                and state.get("active_goal") in closed_goal_ids):
            if status == "APPROVED" and _checkpoint_bound(candidate):
                inert_navigation.append({
                    "receipt_id": receipt["receipt_id"],
                    "navigation_effective": False,
                    "reason_code": "NAVIGATION_INERT:GOAL_EFFECTIVELY_CLOSED",
                })
            continue
        if (receipt_type == _MAINLINE_NAVIGATION_RECEIPT_TYPE
                and isinstance(state.get("active_goal"), str)
                and state.get("active_goal") in unknown_goal_ids):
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
                "values": _source_field_values(
                    receipt, structured_only=conditional),
                "timestamp": _source_timestamp(candidate, receipt),
            })
            continue

        if status == "REJECTED":
            historical = _source_field_values(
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
                    "timestamp": _source_timestamp(candidate, receipt),
                })
            continue

        structured = _source_field_values(receipt, structured_only=True)
        if structured:
            sources.append({
                "priority": 3,
                "source_type": "STRUCTURED_GOAL_STATE",
                "candidate": candidate,
                "receipt": receipt,
                "values": structured,
                "timestamp": _source_timestamp(candidate, receipt),
            })
        if not conditional:
            sources.append({
                "priority": 4,
                "source_type": "RECEIPT_DERIVED_STATE",
                "candidate": candidate,
                "receipt": receipt,
                "values": _source_field_values(receipt),
                "timestamp": _source_timestamp(candidate, receipt),
            })
    return sources


def _valid_mainline_anchor(source):
    state, _state_prefix = _exact_goal_state(source["receipt"])
    return bool(
        _action_name(source["receipt"].get("receipt_type"))
        == _MAINLINE_NAVIGATION_RECEIPT_TYPE
        and source["candidate"].get("status") == "APPROVED"
        and _checkpoint_bound(source["candidate"])
        # Only explicit navigation state can establish a mainline anchor.
        # Legacy goal/decision/action/unresolved and resume_phase fallbacks
        # remain available to ordinary Receipts, never to this authority gate.
        and all(field in state and state[field] is not None
                for field in MAINLINE_NAVIGATION_REQUIRED_FIELDS)
        and isinstance(state["active_goal"], str)
        and bool(state["active_goal"].strip())
        and isinstance(state["lane_state"], str)
        and state["lane_state"] in _LANE_STATES
        and _valid_rfc3339_utc_comparable(source["timestamp"])
    )


def _explicit_mainline_source(sources, evidence_gaps):
    anchors = []
    for source in sources:
        if _valid_mainline_anchor(source):
            anchors.append(source)
    if not anchors:
        return None, None, False
    latest_at = max(source["timestamp"] for source in anchors)
    latest = [source for source in anchors
              if source["timestamp"] == latest_at]
    goals = {
        canonical_json(source["values"]["active_goal"][0])
        for source in latest
    }
    if len(goals) != 1:
        evidence_gaps.append("ACTIVE_GOAL_SOURCE_CONFLICT")
        return _gap("SOURCE_CONFLICT"), None, True
    chosen = sorted(
        latest,
        key=lambda source: source["candidate"].get("candidate_id") or "")[0]
    value, path = chosen["values"]["active_goal"]
    return _available(
        value,
        _source(
            chosen["candidate"], chosen["receipt"],
            priority=chosen["priority"],
            source_type="EXPLICIT_MAINLINE_NAVIGATION", path=path,
        )), chosen, True


def _parallel_lanes(sources, primary_goal, evidence_gaps):
    by_goal = {}
    for source in sources:
        if (source["candidate"].get("status") != "APPROVED"
                or not _checkpoint_bound(source["candidate"])
                or "lane_state" not in source["values"]
                or not _valid_rfc3339_utc_comparable(source["timestamp"])
                or (_action_name(source["receipt"].get("receipt_type"))
                    == _MAINLINE_NAVIGATION_RECEIPT_TYPE
                    and not _valid_mainline_anchor(source))):
            continue
        lane_state = source["values"]["lane_state"][0]
        goal_id = source["receipt"].get("goal_id")
        if (not goal_id or goal_id == primary_goal
                or not isinstance(lane_state, str)
                or lane_state not in _LANE_STATES):
            continue
        by_goal.setdefault(goal_id, []).append(source)

    lanes = []
    for goal_id in sorted(by_goal):
        goal_sources = by_goal[goal_id]
        latest_at = max(source["timestamp"] for source in goal_sources)
        latest = [source for source in goal_sources
                  if source["timestamp"] == latest_at]
        signatures = set()
        for source in latest:
            signatures.add(canonical_json({
                field: (source["values"][field][0]
                        if field in source["values"] else None)
                for field in (
                    "lane_state", "current_phase", "next_action", "blockers")
            }))
        if len(signatures) != 1:
            evidence_gaps.append(
                "PARALLEL_LANE_SOURCE_CONFLICT:%s" % goal_id)
            continue
        chosen = sorted(
            latest,
            key=lambda source: source["candidate"].get("candidate_id") or "")[0]
        values = chosen["values"]
        lane_state, lane_path = values["lane_state"]

        def lane_value(field):
            selected = values.get(field)
            return selected[0] if selected is not None else None

        lanes.append({
            "goal_id": goal_id,
            "lane_state": lane_state,
            "current_phase": lane_value("current_phase"),
            "next_action": lane_value("next_action"),
            "blockers": lane_value("blockers"),
            "source_ref": _source(
                chosen["candidate"], chosen["receipt"],
                priority=chosen["priority"],
                source_type=chosen["source_type"], path=lane_path,
            )["locator"],
        })
    return lanes


def _source_goal(source):
    active = source["values"].get("active_goal")
    return active[0] if active is not None else source["receipt"].get("goal_id")


def _select_source(field, sources, evidence_gaps, *, active_goal=None,
                   anchor_timestamp=None, return_chosen=False):
    for priority in (2, 3, 4):
        eligible = [source for source in sources
                    if source["priority"] == priority
                    and field in source["values"]
                    and (active_goal is None
                         or _source_goal(source) == active_goal)
                    and (anchor_timestamp is None
                         or source["timestamp"] >= anchor_timestamp)]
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
            result = _gap("SOURCE_CONFLICT")
            return (result, None) if return_chosen else result
        chosen = sorted(
            latest,
            key=lambda source: source["candidate"].get("candidate_id") or "")[0]
        value, path = chosen["values"][field]
        source = _source(
            chosen["candidate"], chosen["receipt"], priority=priority,
            source_type=chosen["source_type"], path=path)
        if field not in _CURRENTNESS_FIELDS:
            result = _available(value, source)
            return (result, chosen) if return_chosen else result
        if _source_next_action_completed(chosen, sources):
            evidence_gaps.append(
                "%s_SOURCE_NEXT_ACTION_COMPLETED" % field.upper())
            result = _gap("SOURCE_NEXT_ACTION_COMPLETED")
            return (result, chosen) if return_chosen else result
        status, reason = _currentness(
            chosen["candidate"], field=field, value=value)
        if status == "AVAILABLE":
            result = _available(value, source)
            return (result, chosen) if return_chosen else result
        result = _historical(
            value, source, status=status, reason=reason)
        return (result, chosen) if return_chosen else result
    evidence_gaps.append("%s_DATA_MISSING" % field.upper())
    result = _gap("DATA_MISSING")
    return (result, None) if return_chosen else result


def _select_navigation_blockers(navigation_source, sources, evidence_gaps):
    """Project blockers from the same Receipt as a navigation checkpoint."""
    selected = navigation_source["values"].get("blockers")
    source_type = navigation_source["source_type"]
    if selected is None:
        unresolved = navigation_source["receipt"].get("unresolved")
        if isinstance(unresolved, list) and unresolved:
            selected = (list(unresolved), "/unresolved")
            source_type = "SAME_RECEIPT_UNRESOLVED_FALLBACK"
        else:
            evidence_gaps.append("BLOCKERS_NAVIGATION_CHECKPOINT_OMITTED")
            return _gap("NAVIGATION_CHECKPOINT_FIELD_MISSING")

    value, path = selected
    source = _source(
        navigation_source["candidate"], navigation_source["receipt"],
        priority=navigation_source["priority"], source_type=source_type,
        path=path)
    if _source_next_action_completed(navigation_source, sources):
        evidence_gaps.append("BLOCKERS_SOURCE_NEXT_ACTION_COMPLETED")
        return _gap("SOURCE_NEXT_ACTION_COMPLETED")
    status, reason = _currentness(
        navigation_source["candidate"], field="blockers", value=value)
    if status == "AVAILABLE":
        return _available(value, source)
    return _historical(value, source, status=status, reason=reason)


def build_current_context_projection(*, recall, project_id,
                                     canonical_revision, candidates=(),
                                     data_dir=None, receipt_loader=None,
                                     canonical_decision=None,
                                     sequence_by_revision=None):
    """Build the minimum working-context projection without side effects."""
    evidence_gaps = []
    projection = empty_projection()
    inert_navigation = []

    sources = _candidate_sources(
        list(candidates), project_id, data_dir,
        receipt_loader or _load_candidate_receipt, evidence_gaps,
        sequence_by_revision or {}, inert_navigation)
    projection["inert_navigation"] = inert_navigation
    active_goal, active_source, explicit_anchor_present = \
        _explicit_mainline_source(sources, evidence_gaps)
    if not explicit_anchor_present:
        legacy_sources = [
            source for source in sources
            if (_action_name(source["receipt"].get("receipt_type"))
                != _MAINLINE_NAVIGATION_RECEIPT_TYPE)
        ]
        active_goal, active_source = _select_source(
            "active_goal", legacy_sources, evidence_gaps, return_chosen=True)
    navigation_candidate_sources = [
        source for source in sources
        if (_action_name(source["receipt"].get("receipt_type"))
            != _MAINLINE_NAVIGATION_RECEIPT_TYPE
            or _valid_mainline_anchor(source))
    ]
    projection["active_goal"] = active_goal
    active_goal_value = (active_goal.get("value")
                         if active_goal.get("status") == "AVAILABLE" else None)
    anchor_timestamp = (active_source.get("timestamp")
                        if active_source is not None else None)
    navigation_sources = {}
    if explicit_anchor_present and active_source is None:
        for field in _NAVIGATION_ANCHOR_FIELDS:
            projection[field] = _gap("SOURCE_CONFLICT")
            navigation_sources[field] = None
        projection["blockers"] = _gap("SOURCE_CONFLICT")
    else:
        for field in _NAVIGATION_ANCHOR_FIELDS:
            projection[field], navigation_sources[field] = _select_source(
                field, navigation_candidate_sources, evidence_gaps,
                active_goal=active_goal_value,
                anchor_timestamp=anchor_timestamp, return_chosen=True)

    selected_navigation_sources = [
        navigation_sources[field] for field in _NAVIGATION_ANCHOR_FIELDS
        if navigation_sources[field] is not None
    ]
    navigation_receipts = {
        source["receipt"].get("receipt_id")
        for source in selected_navigation_sources
    }
    if explicit_anchor_present and active_source is None:
        pass
    elif (len(selected_navigation_sources) == len(_NAVIGATION_ANCHOR_FIELDS)
            and len(navigation_receipts) == 1):
        projection["blockers"] = _select_navigation_blockers(
            selected_navigation_sources[0], navigation_candidate_sources,
            evidence_gaps)
    else:
        projection["blockers"] = _select_source(
            "blockers", navigation_candidate_sources, evidence_gaps,
            active_goal=active_goal_value,
            anchor_timestamp=anchor_timestamp)

    projection["parallel_lanes"] = _parallel_lanes(
        sources, active_goal_value, evidence_gaps)

    if canonical_decision is not None:
        decision_id = canonical_decision.get("entity_id")
        decision_goal = canonical_decision.get("goal_id")
        if active_goal_value is not None and decision_goal == active_goal_value:
            projection["latest_decision"] = _available(
                canonical_decision,
                {
                    "priority": 1,
                    "type": "CANONICAL_DECISION",
                    "locator": "canonical:%s" % (decision_id or "UNKNOWN"),
                    "entity_id": decision_id,
                    "canonical_revision": canonical_revision,
                    "goal_id": decision_goal,
                })
            evidence_gaps = [gap for gap in evidence_gaps
                             if gap != "LATEST_DECISION_DATA_MISSING"]
        else:
            evidence_gaps.append(
                "CANONICAL_DECISION_GOAL_MISMATCH_OR_UNBOUND")

    unavailable = [field for field in FIELD_NAMES
                   if projection[field]["status"] != "AVAILABLE"]
    projection["status"] = (
        "AVAILABLE" if not unavailable else "AMBIGUOUS_OR_UNAVAILABLE")
    projection["reason"] = (None if not unavailable
                            else "COHERENT_FIELDS_UNAVAILABLE")
    projection["unavailable_fields"] = unavailable

    return {
        "projection": projection,
        "evidence_gaps": list(dict.fromkeys(evidence_gaps)),
    }


def project_from_gateway(gateway, *, recall, project_id,
                         canonical_revision, canonical_decision=None):
    """Read existing operational evidence through the configured gateway state."""
    try:
        store = gateway.write_loop.store
        if hasattr(store, "projection_candidates"):
            candidates = store.projection_candidates(project_id)
        else:
            candidates = store.all()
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
        data_dir=data_dir, canonical_decision=canonical_decision,
        sequence_by_revision=lambda: canonical_sequences(data_dir))
