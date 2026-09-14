"""Shared read-only operational Bootstrap for MCP and CLI entries."""

from types import SimpleNamespace
from contextlib import nullcontext, contextmanager
from contextvars import ContextVar
from time import perf_counter_ns

from .current_context_projection import empty_projection, project_from_gateway
from .canonical import CanonicalReadConflict


_TIMINGS = ContextVar("bootstrap_request_timings", default=None)


@contextmanager
def measure_request():
    """Bounded request-local timings; no payloads, global cache or stdout."""
    values = {}
    token = _TIMINGS.set(values)
    try:
        yield values
    finally:
        _TIMINGS.reset(token)


def record_ms(name, value):
    values = _TIMINGS.get()
    if values is not None:
        values[name] = value


@contextmanager
def stage(name):
    start = perf_counter_ns()
    try:
        yield
    finally:
        record_ms(name, (perf_counter_ns() - start) / 1_000_000)


def timing_summary(values):
    fields = ("queue_wait_ms", "worker_dispatch_ms", "service_ms",
              "project_access_ms", "project_context_ms", "recall_ms",
              "projection_inspection_ms", "context_composition_ms",
              "bootstrap_ms", "serialization_ms", "request_total_ms")
    return {"clock": "perf_counter_ns", "timing_relationship":
            "inclusive parents: request_total > service > bootstrap > stages; do not add parents to children",
            **{name: round(values[name], 3) if name in values else "NOT_MEASURED"
               for name in fields}}


ENGINEERING_CONTEXT_READY = "ENGINEERING_CONTEXT_READY"
ENGINEERING_CONTEXT_NOT_READY = "ENGINEERING_CONTEXT_NOT_READY"
_INCLUDED_BUCKETS = ("memories", "decisions", "incidents", "constraints")


def excluded_bucket_count(bucket):
    """Read compact Recall counts while preserving legacy list compatibility."""
    if isinstance(bucket, dict):
        for field in ("total_count", "count"):
            value = bucket.get(field)
            if isinstance(value, int) and not isinstance(value, bool) \
                    and value >= 0:
                return value
        for field in ("items", "refs"):
            value = bucket.get(field)
            if isinstance(value, list):
                return len(value)
        return 0
    if isinstance(bucket, list):
        return len(bucket)
    return 0


def _not_ready(*, project_id=None, failed_step, reason, error=None,
               responses=()):
    revisions = sorted({
        item.get("canonical_revision")
        for item in responses
        if isinstance(item, dict) and item.get("canonical_revision") is not None
    })
    warnings = []
    for item in responses:
        if isinstance(item, dict):
            warnings.extend(item.get("warnings") or [])
    return {
        "status": ENGINEERING_CONTEXT_NOT_READY,
        "reason": reason,
        "project_id": project_id,
        "project": ({"project_id": project_id} if project_id else {}),
        "current_context": {
            "memories": [],
            "decisions": [],
            "incidents": [],
            "constraints": [],
            "projection": empty_projection(reason),
        },
        "active_constraints": [],
        "latest_decision": None,
        "canonical_revision": None,
        "observed_canonical_revisions": revisions,
        "failed_step": failed_step,
        "error": error or reason,
        "evidence_gaps": [reason],
        "warnings": list(dict.fromkeys(warnings)),
    }


def _response_error(body):
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return "MALFORMED_TOOL_RESPONSE"
    code = result.get("error_code")
    message = result.get("message")
    if code and message:
        return "%s: %s" % (code, message)
    return str(code or message or "TOOL_NOT_READY")


def _latest_decision(decisions, evidence_gaps):
    if not decisions:
        evidence_gaps.append("LATEST_DECISION_MISSING")
        return None
    comparable = []
    for decision in decisions:
        temporal = decision.get("temporal") or {}
        decided_at = temporal.get("decided_at")
        if not isinstance(decided_at, str) or not decided_at.strip():
            evidence_gaps.append("LATEST_DECISION_TIME_INCOMPLETE")
            return None
        comparable.append((decided_at, decision))
    latest_time = max(item[0] for item in comparable)
    latest = [item[1] for item in comparable if item[0] == latest_time]
    if len(latest) != 1:
        evidence_gaps.append("LATEST_DECISION_NOT_UNIQUE")
        return None
    return latest[0]


def _reconcile_latest_decision(recall_latest_decision, projection,
                               evidence_gaps):
    """Reconcile the consumer aggregate without changing either source."""
    projected = projection.get("latest_decision") \
        if isinstance(projection, dict) else None
    if (not isinstance(projected, dict)
            or projected.get("status") != "AVAILABLE"
            or projected.get("value") is None):
        if recall_latest_decision is not None:
            evidence_gaps.append("RECALL_DECISION_NOT_BOUND_TO_ACTIVE_GOAL")
        return None, evidence_gaps
    return projected["value"], [
        gap for gap in evidence_gaps if gap != "LATEST_DECISION_MISSING"
    ]


def _ready_response(gateway, project_context, recall, projection):
    included = recall["result"]["included"]
    active_constraints = [
        {
            "entity_id": item.get("entity_id"),
            "entity_type": item.get("entity_type"),
            "status": item.get("status"),
            "locator": "%s:%s" % (
                str(item.get("entity_type") or "entity").lower(),
                item.get("entity_id") or "UNKNOWN"),
        }
        for item in included["constraints"][:8]
    ]
    evidence_gaps = []
    warnings = []
    if not any(included[bucket] for bucket in _INCLUDED_BUCKETS):
        evidence_gaps.append("CURRENT_CONTEXT_EMPTY")
    if not active_constraints:
        evidence_gaps.append("ACTIVE_CONSTRAINTS_EMPTY")
    latest_decision = _latest_decision(
        list(included["decisions"]), evidence_gaps)
    for bucket in _INCLUDED_BUCKETS:
        for item in included[bucket]:
            if (item.get("entity_type") == "MEMORY"
                    and item.get("freshness_status") is None):
                evidence_gaps.append(
                    "FRESHNESS_UNKNOWN:%s" % (
                        item.get("entity_id") or "UNKNOWN"))

    excluded = recall["result"].get("excluded") or {}
    for key in sorted(excluded):
        count = excluded_bucket_count(excluded[key])
        if count:
            if key != "budget":
                evidence_gaps.append(
                    "RECALL_EXCLUDED_%s:%d" % (key.upper(), count))
            warnings.append("Recall excluded %d %s item(s)." % (count, key))
    for body in (project_context, recall, projection):
        warnings.extend(body.get("warnings") or [])

    project = dict(project_context["project"])
    project["active_project_room_id"] = project_context["scope"].get(
        "active_project_room_id")
    read_gateway = gateway
    read_candidate_store = getattr(gateway, "read_candidate_store", None)
    if callable(read_candidate_store):
        read_gateway = SimpleNamespace(
            data_dir=gateway.data_dir,
            write_loop=SimpleNamespace(store=read_candidate_store()))
    projected = project_from_gateway(
        read_gateway, recall=recall, project_id=project["project_id"],
        canonical_revision=project_context["canonical_revision"],
        canonical_decision=latest_decision)
    evidence_gaps.extend(projected["evidence_gaps"])
    latest_decision, evidence_gaps = _reconcile_latest_decision(
        latest_decision, projected["projection"], evidence_gaps)
    current_context = {
        "memories": list(included["memories"]),
        "decisions": list(included["decisions"]),
        "incidents": list(included["incidents"]),
        "constraints": list(included["constraints"]),
        "projection": projected["projection"],
    }
    budget_summary = dict(recall["result"].get("budget_summary") or {})
    if not budget_summary:
        counts = {
            key: excluded_bucket_count(value)
            for key, value in sorted(excluded.items())
        }
        budget_summary = {
            "excluded_total": sum(counts.values()),
            "excluded_by_reason": counts,
            "deep_history_available": True,
            "retrieval_tools": ["emh_recall", "emh_explain"],
        }
    def navigation_field(name):
        field = projected["projection"].get(name) or {}
        source = field.get("source") or {}
        return {
            "value": field.get("value"),
            "status": field.get("status"),
            "reason": field.get("reason"),
            "source_ref": source.get("locator"),
        }

    working_set = {
        "L0_NAVIGATION": {
            "project_id": project["project_id"],
            "canonical_revision": project_context["canonical_revision"],
            "active_goal": navigation_field("active_goal"),
            "current_phase": navigation_field("current_phase"),
            "next_action": navigation_field("next_action"),
            "blockers": navigation_field("blockers"),
            "parallel_lanes": list(
                projected["projection"].get("parallel_lanes") or []),
        },
        "L1_CURRENT_GOAL_WORKING_SET": {
            "latest_decision": navigation_field("latest_decision"),
            "included_counts": {
                bucket: len(current_context[bucket])
                for bucket in _INCLUDED_BUCKETS
            },
            "full_historical_claim_blobs_included": False,
        },
        "L2_DEEP_HISTORY": {
            "included_by_default": False,
            "retrieval_tools": ["emh_recall", "emh_explain"],
        },
    }
    return {
        "status": ENGINEERING_CONTEXT_READY,
        "project": project,
        "current_context": current_context,
        "active_constraints": active_constraints,
        "latest_decision": latest_decision,
        "working_set": working_set,
        "budget_summary": budget_summary,
        "canonical_revision": project_context["canonical_revision"],
        "evidence_gaps": list(dict.fromkeys(evidence_gaps)),
        "warnings": list(dict.fromkeys(warnings)),
    }


def restore_engineering_context(gateway, project_id):
    """Keep the verified view inside this Bootstrap (or its authenticated entry)."""
    scope = getattr(gateway, "bootstrap_read_scope", None)
    result = None
    try:
        with stage("bootstrap_ms"), (scope(project_id) if callable(scope) else nullcontext()):
            # The owning scope checks currentness before this return completes.
            # For MCP that owner also contains authenticated project admission.
            result = _restore_engineering_context(gateway, project_id)
        return result
    except CanonicalReadConflict:
        return revision_conflict_result(project_id, result)


def revision_conflict_result(project_id, result=None):
    """Keep an earlier admission failure while explicitly reporting drift."""
    if isinstance(result, dict) and result.get("status") == ENGINEERING_CONTEXT_NOT_READY:
        result = dict(result)
        result["warnings"] = list(dict.fromkeys([
            *(result.get("warnings") or []), "CANONICAL_REVISION_MISMATCH"]))
        return result
    return _not_ready(project_id=project_id, failed_step="revision_consistency",
                      reason="CANONICAL_REVISION_MISMATCH")


def _restore_engineering_context(gateway, project_id):
    """Run the fixed read chain; the caller chooses when Bootstrap is preferred."""
    if not isinstance(project_id, str) or not project_id.strip():
        return _not_ready(
            failed_step="emh_project_context", reason="PROJECT_ID_REQUIRED")
    project_id = project_id.strip()
    try:
        with stage("project_context_ms"):
            project_context = gateway.project_context(project_id)
    except Exception:
        return _not_ready(
            project_id=project_id, failed_step="emh_project_context",
            reason="PROJECT_CONTEXT_NOT_READY")
    if (not isinstance(project_context, dict)
            or project_context.get("status") != "OK"):
        return _not_ready(
            project_id=project_id, failed_step="emh_project_context",
            reason="PROJECT_CONTEXT_NOT_READY",
            error=_response_error(project_context), responses=(project_context,))

    try:
        with stage("recall_ms"):
            recall = gateway.recall(
                query="恢复当前工程状态", project_id=project_id,
                intent="CURRENT_CONTEXT", include_history=False,
                include_provenance=True)
    except Exception:
        return _not_ready(
            project_id=project_id, failed_step="emh_recall",
            reason="RECALL_NOT_READY", responses=(project_context,))
    if not isinstance(recall, dict) or recall.get("status") != "OK":
        return _not_ready(
            project_id=project_id, failed_step="emh_recall",
            reason="RECALL_NOT_READY", error=_response_error(recall),
            responses=(project_context, recall))

    try:
        with stage("projection_inspection_ms"):
            projection = gateway.inspect(kind="projection", project_id=project_id)
    except Exception:
        return _not_ready(
            project_id=project_id, failed_step="emh_inspect",
            reason="PROJECTION_NOT_READY", responses=(project_context, recall))
    if not isinstance(projection, dict) or projection.get("status") != "OK":
        return _not_ready(
            project_id=project_id, failed_step="emh_inspect",
            reason="PROJECTION_NOT_READY", error=_response_error(projection),
            responses=(project_context, recall, projection))

    responses = (project_context, recall, projection)
    projects = [item.get("project") for item in responses]
    observed_project_ids = {
        item.get("project_id") for item in projects if isinstance(item, dict)
    }
    recall_result = recall.get("result")
    recall_project = recall_result.get("project") \
        if isinstance(recall_result, dict) else None
    recall_project_id = recall_project.get("project_id") \
        if isinstance(recall_project, dict) else None
    if (any(not isinstance(item, dict) for item in projects)
            or observed_project_ids != {project_id}
            or recall_project_id != project_id):
        return _not_ready(
            project_id=project_id, failed_step="project_consistency",
            reason="PROJECT_ID_MISMATCH", responses=responses)

    revisions = [item.get("canonical_revision") for item in responses]
    projection_result = projection.get("result") or {}
    projection_canonical = projection_result.get("canonical") \
        if isinstance(projection_result, dict) else None
    projection_revision = projection_canonical.get("revision") \
        if isinstance(projection_canonical, dict) else None
    projection_read_model = projection_result.get("read_model") \
        if isinstance(projection_result, dict) else None
    if (any(revision is None for revision in revisions)
            or len(set(revisions)) != 1
            or projection_revision != revisions[0]):
        return _not_ready(
            project_id=project_id, failed_step="revision_consistency",
            reason="CANONICAL_REVISION_MISMATCH", responses=responses)

    if (not isinstance(projection_result, dict)
            or projection_result.get("sqlite") != "CURRENT_AT_CHECKPOINT"
            or projection_result.get("fts") != "CURRENT_AT_PROJECTION"
            or not isinstance(projection_read_model, dict)
            or projection_read_model.get("status") != "OK"):
        return _not_ready(
            project_id=project_id, failed_step="emh_inspect",
            reason="PROJECTION_NOT_READY", responses=responses)

    included = recall_result.get("included") \
        if isinstance(recall_result, dict) else None
    if (not isinstance(recall_result, dict)
            or recall_result.get("intent") != "CURRENT_CONTEXT"
            or not isinstance(project_context.get("scope"), dict)
            or not isinstance(included, dict)
            or any(not isinstance(included.get(bucket), list)
                   for bucket in _INCLUDED_BUCKETS)
            or any(not isinstance(item, dict)
                   for bucket in _INCLUDED_BUCKETS
                   for item in (included.get(bucket) or []))):
        return _not_ready(
            project_id=project_id, failed_step="emh_recall",
            reason="RECALL_RESULT_UNUSABLE", responses=responses)

    with stage("context_composition_ms"):
        return _ready_response(gateway, project_context, recall, projection)
