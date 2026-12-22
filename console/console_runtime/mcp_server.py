"""Independent loopback-only Streamable HTTP MCP server for EMH."""
import argparse
import asyncio
import copy
import functools
import hashlib
import json
import logging
import math
import os
import re
import site
import sys
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from time import perf_counter_ns
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal


_RUNTIME_SITE_FLAG = "--runtime-site-packages"


def _activate_runtime_site_packages(argv):
    """Load a selected venv when a real base pythonw.exe is the carrier.

    Some managed Windows venvs install identical console launchers as both
    python.exe and pythonw.exe.  The scheduled task therefore invokes the
    base interpreter's genuine GUI-subsystem pythonw.exe and supplies the
    venv site-packages path explicitly.  This bootstrap must run before the
    MCP imports below.
    """
    if _RUNTIME_SITE_FLAG not in argv:
        return
    index = argv.index(_RUNTIME_SITE_FLAG)
    if index + 1 >= len(argv):
        raise SystemExit("--runtime-site-packages requires a path")
    selected = Path(argv[index + 1]).resolve()
    if not selected.is_dir():
        raise SystemExit("--runtime-site-packages must be a directory")
    site.addsitedir(str(selected))


_activate_runtime_site_packages(sys.argv)

_WORKSPACE = str(Path(__file__).resolve().parents[2])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

import anyio

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (CallToolRequest, CallToolResult, JSONRPCResponse,
                       ListToolsRequest, TextContent, ToolAnnotations)

from .bootstrap import restore_engineering_context
from .bootstrap import measure_request, stage, record_ms, timing_summary
from .bootstrap import enable_receipt_admission_timing, receipt_admission_summary
from .canonical import CanonicalReadConflict
from .distribution import (
    DISCOVERY_LOCATOR_FIELDS as _DISCOVERY_FIELDS,
    DISCOVERY_LOCATOR_VERSION,
    DISCOVERY_PROTOCOL,
    SAFE_DISCOVERY_GATEWAY as _SAFE_DISCOVERY_GATEWAY,
    inspect_discovery_locator,
    standard_discovery_locator_path,
)
from .gateway_contracts import (DELEGATION_MODES, GatewayError,
                                MAX_TOOL_STRING_CHARS)
from .orchestrator import (EXACT_LOOKUP_MAX_SERIALIZED_CHARS,
                           OrchestratorGateway, incident_fragment_fts)
from .paths import ensure_run_dir, run_dir
from .receipt_schema import _RECEIPT_ID
from .recall import (DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS, FILTERED_HISTORY_NOTICE,
                     GENERAL_RECALL_MAX_SERIALIZED_CHARS, discovery_warnings,
                     partial_text_flags)
from .receipt_producer import submit_receipt_input
from .security import loopback_only
from .transport_auth import (
    DUAL, LEGACY_FIXED, OAUTH_ONLY, LegacyActorAccessToken,
    TransportAuthError, TransportProfileMiddleware, TransportTokenVerifier,
    VerifiedPrincipalAccessToken, normalize_external_issuer,
    normalize_resource, validate_auth_mode,
)
from . import generation_convergence as generations
from .transport_principal_bindings import (
    TransportPrincipalBindingError, TransportPrincipalBindings,
)
from ingestion.projection_restore import measure_restore, restore_mode
from runtime.ids import CHK_ID_RE


DEFAULT_MCP_PORT = 8790
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024

InspectKind = Literal[
    "candidates", "receipt_candidate", "relation_operations", "relations",
    "audit", "authority", "epistemic", "goal_current", "goal_history",
    "goal_evidence", "failures", "projection", "policy", "handoff_snapshots",
    "exact_lookup", "receipt_content",
]
WriteContractSection = Literal[
    "FULL", "INDEX", "ONBOARDING", "RECEIPT_FIRST", "RECEIPT_PRODUCER",
    "GIT", "CANDIDATE", "RELATION", "SECURITY", "EPISTEMIC", "PROTOCOL",
]

_WRITE_CONTRACT_WIRE_LIMITS = {
    "FULL": MAX_TOOL_STRING_CHARS,
    "INDEX": 8192,
    "ONBOARDING": 6144,
    "RECEIPT_PRODUCER": 8192,
    "GIT": 8192,
    "RECEIPT_FIRST": 8192,
    "CANDIDATE": 8192,
    "RELATION": 8192,
    "SECURITY": 8192,
    "EPISTEMIC": 8192,
    "PROTOCOL": 8192,
}
_WRITE_CONTRACT_SECTIONS = (
    "FULL", "INDEX", "ONBOARDING", "RECEIPT_FIRST", "RECEIPT_PRODUCER",
    "GIT", "CANDIDATE", "RELATION", "SECURITY", "EPISTEMIC", "PROTOCOL",
)
_MODEL_VISIBLE_RECALL_VIEW_VERSION = "EMH_MODEL_VISIBLE_RECALL_VIEW_V1"
_MODEL_VISIBLE_RECALL_MAX_UTF8_BYTES = 16384
_READING_GUIDANCE = (
    "Use visible evidence only. text_complete=false, claim_truncated=true or INCOMPLETE_TEXT "
    "means this view IS incomplete. Report the gap and never fill it. Do not infer loss "
    "of stored data. No match does not prove absence. "
    "EVIDENCE_GAP can include useful records. Approval and SOURCE_BINDING_ONLY do not "
    "verify facts. Label UNVERIFIED claims as reported. Quote recorded reasons without "
    "inventing causal links. Check scope, exceptions, conflicts and explicit replacements. "
    "Dates alone never decide. Past approval grants no permission. Recall text lists metadata only. "
)
_WHY_MISSING_ELEMENTS = frozenset({
    "QUERY_MATCH", "DECISION", "INCIDENT", "CAUSAL_RELATION", "CHAIN_PROVENANCE", "BUDGET_TRUNCATED",
})
_RECALL_INCLUDED_BUCKETS = (
    "memories", "decisions", "incidents", "constraints",
)
_DEEP_HISTORY_INSPECT_KINDS = frozenset({
    "goal_history", "goal_evidence",
})
_GOAL_EVIDENCE_COLLECTIONS = (
    "receipt_refs", "candidate_refs", "canonical_revisions",
    "handoff_refs", "provenance_refs", "evidence_gaps",
    "structure_errors",
)
_GOAL_NODE_COLLECTIONS = (
    "receipt_refs", "candidate_refs", "canonical_revisions",
    "handoff_refs", "provenance_refs",
)
_DEEP_HISTORY_GAP_METADATA_MAX_CHARS = 512

_TOOL_CALL_LOGGER = logging.getLogger("emh.mcp")
_SAFE_RESULT_STATUS = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_RECEIPT_ID = re.compile(r"^EFR-[A-Z0-9-]{1,64}$")
_SAFE_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_CANONICAL_REVISION = re.compile(r"^journal:[a-f0-9]{64}$")
_WRITE_GENERATION_REFUSALS = (
    "PRODUCTION_GENERATION_NOT_CONVERGED", "PRODUCTION_INGRESS_GENERATION_REJECTED",
)
_TUNNEL_DENIAL_REASONS = frozenset({
    "TUNNEL_PROCESS_SET_CONFLICT", "TUNNEL_LIVE_PROOF_CONFLICT", "TUNNEL_WRAPPER_BINDING_CONFLICT",
    "TUNNEL_RESIDUE_PRESENT", "TUNNEL_OBSERVATION_UNAVAILABLE", "TUNNEL_OBSERVATION_CHANGED",
    "TUNNEL_INVENTORY_COVERAGE_UNKNOWN", "TUNNEL_TASK_IDENTITY_UNPROVEN",
    "TUNNEL_SCHEDULER_STATE_UNKNOWN", "TUNNEL_TRANSITION_OR_STATE_UNKNOWN", "TUNNEL_STOPPED_CONFIRMED",
    "PRODUCTION_TUNNEL_OBSERVATION_CHANGED", "PRODUCTION_RECEIPT_OBSERVATION_UNAVAILABLE",
})
_RESTORE_PATH_FIELDS = {
    "DIRECT_RESTORE": "direct_restore_count",
    "RESTORE_PLUS_TAIL": "restore_plus_tail_count",
    "FULL_REPLAY": "full_replay_count",
}
# Closed diagnostic vocabulary: exception messages and arbitrary payload strings
# must never become health response data or unbounded reason keys.
_RESTORE_REASON_CODES = frozenset({
    "CANONICAL_ROOT_MISSING", "PROJECTION_MISSING", "PROJECTION_EMPTY",
    "CHECKPOINT_BINDING_MISSING_OR_MISMATCH", "REVISION_MISMATCH",
    "CHECKPOINT_SEQUENCE_OR_ID_MISMATCH", "CHECKPOINT_JOURNAL_MISMATCH",
    "JOURNAL_STATE_COMMITMENT_MISSING", "PROJECTION_INTEGRITY_MISMATCH",
    "EMBEDDED_ENTITY_DIGEST_MISMATCH", "PROJECT_OR_ROOM_SCOPE_MISMATCH",
    "RESTORED_STATE_DIGEST_MISMATCH", "ProjectionError", "ValueError",
    "KeyError", "TypeError", "Error", "DatabaseError", "DataError",
    "IntegrityError", "InternalError", "InterfaceError", "NotSupportedError",
    "OperationalError", "ProgrammingError",
})


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _tool_schema_manifest(tools):
    manifest = []
    for tool in sorted(tools, key=lambda item: item.name):
        annotations = tool.annotations
        if hasattr(annotations, "model_dump"):
            annotations = annotations.model_dump(
                mode="json", by_alias=True, exclude_none=True)
        manifest.append({
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.parameters,
            "annotations": annotations,
        })
    return manifest


def tool_schema_fingerprint(tools):
    body = json.dumps(
        _tool_schema_manifest(tools), ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def exact_lookup_result_shape_diagnostic():
    synthetic = {
        "status": "OK",
        "result": {
            "lookup_version": "EMH_EXACT_LOOKUP_V1",
            "identifier": "SYNTHETIC_RESULT_SHAPE_SELF_CHECK",
            "match_status": "FOUND",
            "target": {"locator": "synthetic:result-shape"},
        },
    }
    result = _exact_lookup_call_tool_result(synthetic)
    text_body = json.loads(result.content[0].text)
    deterministic = result.content[0].text == json.dumps(
        synthetic, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "exact_lookup": {
            "text_content_mirror_enabled": True,
            "structured_content_preserved": result.structuredContent == synthetic,
            "deterministic_json": deterministic,
            "same_body_source": text_body == result.structuredContent,
            "synthetic_round_trip": (
                "PASS" if text_body == result.structuredContent else "FAIL"),
            "is_error_default": result.isError,
            "server_can_prove_model_visibility": False,
        },
    }


def mcp_result_shape_diagnostic():
    diagnostics = exact_lookup_result_shape_diagnostic()
    named_body = {
        "status": "OK",
        "result": {
            "contract_version": "SYNTHETIC_RESULT_SHAPE_SELF_CHECK",
            "selected_section": "GIT",
            "authoritative": True,
            "available_sections": list(_WRITE_CONTRACT_SECTIONS),
        },
    }
    named_result = _write_contract_call_tool_result(named_body, "GIT")
    named_text_body = json.loads(named_result.content[0].text)
    full_body = copy.deepcopy(named_body)
    full_body["result"]["selected_section"] = "FULL"
    full_result = _write_contract_call_tool_result(full_body, "FULL")
    full_text_body = json.loads(full_result.content[0].text)
    recall_body = {
        "status": "OK",
        "project": {
            "project_id": "project:synthetic-result-shape",
            "title": "Synthetic Result Shape",
        },
        "canonical_revision": "journal:synthetic-result-shape",
        "result": {
            "intent": "CURRENT_CONTEXT",
            "included": {
                "memories": [{
                    "entity_id": "MEM-SYNTHETIC-RESULT-SHAPE",
                    "entity_type": "MEMORY",
                    "status": "ACTIVE",
                }],
                "decisions": [],
                "incidents": [],
                "constraints": [],
            },
            "historical": {},
            "excluded": {},
            "budget_summary": {
                "excluded_total": 0,
                "excluded_by_reason": {},
                "deep_history_available": True,
                "retrieval_tools": ["emh_recall", "emh_explain"],
            },
        },
    }
    recall_result = _recall_call_tool_result(recall_body)
    recall_text_body = json.loads(recall_result.content[0].text)
    diagnostics["write_contract"] = {
        "named_section_text_mirror_enabled": True,
        "same_body_source": named_text_body == named_result.structuredContent,
        "deterministic_json": named_result.content[0].text == _json_text(
            named_body),
        "synthetic_round_trip": (
            "PASS" if named_text_body == named_result.structuredContent
            else "FAIL"),
        "full_section_text_mode": "COMPACT_SECTION_NAVIGATION",
        "full_navigation_check": (
            "PASS" if full_text_body.get("selected_section") == "FULL"
            and full_text_body.get("structured_content_complete") is True
            and full_text_body.get("text_compatibility_complete") is False
            and full_text_body.get("default_section") == "INDEX"
            else "FAIL"),
        "server_can_prove_host_model_visibility": False,
    }
    diagnostics["recall"] = {
        "bounded_model_visible_view_enabled": True,
        "source_derived": True,
        "max_text_bytes": _MODEL_VISIBLE_RECALL_MAX_UTF8_BYTES,
        "silent_truncation": False,
        "structured_content_preserved": (
            recall_result.structuredContent == recall_body),
        "synthetic_view_check": (
            "PASS" if recall_text_body.get("compatibility_view_version")
            == _MODEL_VISIBLE_RECALL_VIEW_VERSION
            and recall_text_body.get("included", {}).get("memories", [{}])[0]
            .get("entity_id") == "MEM-SYNTHETIC-RESULT-SHAPE"
            else "FAIL"),
        "server_can_prove_host_model_visibility": False,
    }
    return diagnostics


class McpRuntimeDiagnostics:
    """In-memory, payload-free counters for the current Gateway epoch."""

    def __init__(self, projection_restore_enabled=False):
        self.gateway_runtime_id = "MCP-RUNTIME-" + uuid.uuid4().hex
        self.gateway_start_time = _utc_now()
        self._lock = threading.Lock()
        self._tool_count = 0
        self._tool_names = []
        self._tool_schema_fingerprint = None
        self._tools_list_count = 0
        self._last_tools_list_at = None
        self._tool_call_count = 0
        self._last_tool_call_at = None
        self._fastpath = {
            "schema_version": "EMH_FASTPATH_DIAGNOSTICS_V1",
            "runtime_generation": self.gateway_runtime_id,
            "configured_enabled": bool(projection_restore_enabled),
            "observation_status": "NO_COMPLETED_REQUESTS",
            "completed_request_count": 0,
            "opens": 0,
            "path_counts": dict.fromkeys(_RESTORE_PATH_FIELDS, 0),
            "fail_closed_count": 0,
            "unknown_path_count": 0,
            "fallback": {"count": 0, "reasons": {}},
            "timing": dict.fromkeys(("restore_ms", "chain_scan_ms", "tail_ms")),
            "checkpoint_id": None,
            "canonical_revision": None,
            "last_completed_request": None,
            "diagnostic_only": True,
            "canonical_fact": False,
            "generation_bound": True,
            "bounded": True,
            "sanitized": True,
            "path_and_fallback_count_unit": "CANONICAL_OPEN_ATTEMPTS",
            "timing_semantics": "SUM_COMPLETED_REQUEST_OPEN_MEASUREMENTS",
            "identity_semantics": "LAST_COMPLETED_REQUEST_FINAL_OPEN",
            "current_health_request_not_included_until_completed": True,
        }

    def bind_tools(self, tools):
        with self._lock:
            self._tool_count = len(tools)
            self._tool_names = sorted(tool.name for tool in tools)
            self._tool_schema_fingerprint = tool_schema_fingerprint(tools)

    def observe_tools_list(self):
        with self._lock:
            self._tools_list_count += 1
            self._last_tools_list_at = _utc_now()

    def observe_tool_call(self):
        with self._lock:
            self._tool_call_count += 1
            self._last_tool_call_at = _utc_now()

    def observe_restore_completion(self, tool_name, summary):
        """Publish only the sanitized summary of an already completed request."""
        with self._lock:
            state = self._fastpath
            if summary["runtime_generation"] != self.gateway_runtime_id:
                return
            first = state["completed_request_count"] == 0
            state["completed_request_count"] += 1
            state["opens"] += summary["opens"]
            for path, field in _RESTORE_PATH_FIELDS.items():
                state["path_counts"][path] += summary[field]
            for field in ("fail_closed_count", "unknown_path_count"):
                state[field] += summary[field]
            state["fallback"]["count"] += summary["fallback_count"]
            reasons = state["fallback"]["reasons"]
            for reason, count in summary["fallback_reason_counts"].items():
                reasons[reason] = reasons.get(reason, 0) + count
            state["fallback"]["reasons"] = dict(sorted(reasons.items()))
            for field, total in state["timing"].items():
                value = summary[field]
                state["timing"][field] = (
                    value if first else None if total is None or value is None
                    else round(total + value, 3))
            state["checkpoint_id"] = summary["checkpoint_id"]
            state["canonical_revision"] = summary["canonical_revision"]
            state["last_completed_request"] = {
                **copy.deepcopy(summary),
                "tool_name": tool_name if tool_name in self._tool_names else None,
                "completed_at": _utc_now(),
                "completed_request_number": state["completed_request_count"],
            }
            state["observation_status"] = (
                "ZERO_RESTORE" if state["opens"] == 0 else
                "ALL_FALLBACK" if state["fallback"]["count"] == state["opens"]
                and state["path_counts"]["FULL_REPLAY"] == state["opens"]
                else "OBSERVED")

    def snapshot(self):
        with self._lock:
            return {
                "gateway_runtime_id": self.gateway_runtime_id,
                "gateway_start_time": self.gateway_start_time,
                "tool_count": self._tool_count,
                "tool_names": list(self._tool_names),
                "tool_schema_fingerprint": self._tool_schema_fingerprint,
                "tools_list_count_since_start": self._tools_list_count,
                "last_tools_list_at": self._last_tools_list_at,
                "tool_call_count_since_start": self._tool_call_count,
                "last_tool_call_at": self._last_tool_call_at,
                "counters_reset_on_gateway_restart": True,
                "host_model_registry_status": "UNOBSERVABLE_FROM_EMH",
                "fastpath": copy.deepcopy(self._fastpath),
            }


def _single_copy_call_tool_result(body):
    """Use the SDK-supported structured-only CallToolResult representation."""
    return CallToolResult(content=[], structuredContent=body, isError=False)


def _json_text(body):
    return json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _mirrored_call_tool_result(body):
    return CallToolResult(
        content=[TextContent(type="text", text=_json_text(body))],
        structuredContent=body, isError=False)


def _exact_lookup_call_tool_result(body):
    """Mirror one exact-lookup body for structured and text-only clients."""
    return _mirrored_call_tool_result(body)


def _write_contract_call_tool_result(body, section):
    """Expose one contract body without constructing a second contract."""
    if section != "FULL" or body.get("status") != "OK":
        return _mirrored_call_tool_result(body)
    result = body.get("result") or {}
    navigation = {
        "selected_section": "FULL",
        "structured_content_complete": True,
        "text_compatibility_complete": False,
        "default_section": "INDEX",
        "available_sections": result.get("available_sections")
        or list(_WRITE_CONTRACT_SECTIONS),
        "next_action": (
            "Read INDEX or the required named detail section from text-only "
            "clients."),
    }
    return CallToolResult(
        content=[TextContent(type="text", text=_json_text(navigation))],
        structuredContent=body, isError=False)


def _compact_model_visible_recall_item(item):
    if not isinstance(item, dict):
        return {}
    compact = {
        key: item.get(key) for key in (
            "entity_id", "entity_type", "status", "memory_type",
            "freshness_status", "authority_scope", "recall_semantic",
            "locator", "severity",
        ) if item.get(key) is not None
    }
    compact.update(partial_text_flags(item))
    temporal = item.get("temporal")
    if isinstance(temporal, dict):
        compact["temporal"] = {
            key: temporal.get(key) for key in (
                "observed_at", "valid_from", "valid_to", "stale_since",
                "decided_at", "effective_from", "effective_to",
                "started_at", "detected_at", "resolved_at",
            ) if temporal.get(key) is not None
        }
    identity = item.get("receipt_identity")
    if isinstance(identity, dict):
        compact["receipt_identity"] = {
            key: identity.get(key) for key in (
                "goal_id", "task_id", "receipt_type", "outcome",
            ) if identity.get(key) is not None
        }
    epistemic = item.get("epistemic")
    if isinstance(epistemic, dict):
        compact["epistemic"] = {
            key: epistemic.get(key) for key in (
                "conclusion_readiness", "verification", "authority_levels",
                "claim_domains", "applicability_status", "conflict_status",
                "contradicted_by", "superseded_by", "required_check_codes",
            ) if epistemic.get(key) is not None
        }
    return compact


def _recall_budget_summary(result):
    supplied = result.get("budget_summary") or {}
    excluded_by_reason = supplied.get("excluded_by_reason")
    if not isinstance(excluded_by_reason, dict):
        excluded_by_reason = {}
        for reason, value in sorted((result.get("excluded") or {}).items()):
            if isinstance(value, dict):
                excluded_by_reason[reason] = int(
                    value.get("total_count") or 0)
    excluded_total = supplied.get("excluded_total")
    if excluded_total is None:
        excluded_total = sum(excluded_by_reason.values())
    retrieval_tools = supplied.get("retrieval_tools")
    if not isinstance(retrieval_tools, list):
        retrieval_tools = []
    return {
        "excluded_total": int(excluded_total or 0),
        "excluded_by_reason": excluded_by_reason,
        "deep_history_available": bool(
            supplied.get("deep_history_available", bool(
                result.get("historical")))),
        "retrieval_tools": retrieval_tools,
    }


def _history_hint_metadata(item, reason, result):
    """Use only corroborated, sanitized fields. A locator does not verify a claim."""
    if (item.get("entity_type") != "MEMORY" or not isinstance(reason, dict)
            or reason.get("entity_id") != item.get("entity_id")
            or reason.get("entity_type") != "MEMORY"
            or reason.get("query_match") is not False
            or any(not isinstance(hit, dict) or hit.get("query_source") != "experience_hint"
                   for hit in (item.get("fts"), reason.get("fts")))):
        return None
    hint = {"query_source": "experience_hint"}
    if item.get("claim_truncated") is True:
        from .recall import reported_upgrade_timeout
        observed = reported_upgrade_timeout(item.get("claim"))
        if observed:
            hint["reported_upgrade"] = observed
    ref = reason.get("provenance_id")
    room = item.get("room_id")
    scope = result.get("scope") or {}
    if (scope.get("include_provenance") is not True
            or not isinstance(ref, str) or not re.fullmatch(r"PROV-[A-Z0-9-]+", ref)
            or not isinstance(room, str) or not room.startswith("ROOM-")
            or not isinstance(scope.get("room_ids"), list) or room not in scope["room_ids"]
            or not isinstance(reason.get("room"), dict) or reason["room"].get("room_id") != room):
        return hint
    rows = [p for p in result.get("provenance") or []
            if isinstance(p, dict) and p.get("provenance_id") == ref]
    if len(rows) != 1:
        return hint
    source = rows[0]
    history = (result.get("historical") or {}).get("provenance") or []
    if any(p != source for p in history
           if isinstance(p, dict) and p.get("provenance_id") == ref):
        return hint
    receipt = source.get("source_revision")
    author = source.get("submitter")
    if (source.get("room_scope") == room and source.get("source_type") == "AGENT_REPORT"
            and isinstance(receipt, str) and _RECEIPT_ID.fullmatch(receipt)
            and isinstance(author, str) and author and "/" not in author
            and author != "[REDACTED]" and not author.startswith("local-ref:")
            and source.get("source_ref") == "agent-report://%s/%s" % (author, receipt)):
        hint["receipt_id"] = receipt
    return hint


def _model_visible_recall_view(
        body, max_utf8_bytes=_MODEL_VISIBLE_RECALL_MAX_UTF8_BYTES):
    """Derive a bounded metadata view only from the sanitized Recall body."""
    result = body.get("result") or {}
    body_project = body.get("project") or {}
    result_project = result.get("project") or {}
    project = {
        "project_id": body_project.get("project_id")
        or result_project.get("project_id"),
        "title": body_project.get("title") or result_project.get("title"),
    }
    included = result.get("included") or {}
    source_items = {
        bucket: list(included.get(bucket) or [])
        for bucket in _RECALL_INCLUDED_BUCKETS
    }
    source_total = sum(len(items) for items in source_items.values())
    primary_locators = list(result.get("primary_entity_locators") or [])
    if source_total == 0 and (primary_locators or result.get("primary_entity_counts")):
        for item in primary_locators:
            bucket = item.get("bucket")
            source_items[bucket if bucket in source_items else "memories"].append(item)
        source_total = sum(
            int(value or 0) for value in
            (result.get("primary_entity_counts") or {}).values())
        if source_total == 0:
            source_total = len(primary_locators) + int(
                result.get("omitted_primary_locator_count") or 0)
    intent = result.get("intent") or (result.get("scope") or {}).get("intent")
    view = {
        "compatibility_view_version": _MODEL_VISIBLE_RECALL_VIEW_VERSION,
        "project": project,
        "canonical_revision": body.get("canonical_revision")
        or result.get("canonical_revision"),
        "intent": intent,
        "included": {bucket: [] for bucket in _RECALL_INCLUDED_BUCKETS},
        "historical": {
            "bounded_when_requested": bool(result.get("historical"))
            or intent not in (None, "CURRENT_CONTEXT"),
        },
        "budget_summary": _recall_budget_summary(result),
        "completeness": {
            "scope": "LOCATORS_ONLY",
            "complete": True,
            "omitted_count": 0,
            "omission_reason": None,
            "narrowing_guidance": (
                "Use a narrower query, intent, budget, or exact_lookup."),
        },
    }
    if body.get("status") == "EVIDENCE_GAP":
        view["status"] = "EVIDENCE_GAP"
    if result.get("reason_code") == "RECALL_RESPONSE_BOUND_EXCEEDED":
        view["reason_code"] = "RECALL_RESPONSE_BOUND_EXCEEDED"
    explanation = result.get("explanation")
    if (intent == "WHY" and isinstance(explanation, dict)
            and explanation.get("evidence_status") == "EVIDENCE_GAP"):
        missing = explanation.get("missing_chain_elements")
        if not isinstance(missing, list):
            missing = []
        view["why_gap"] = {
            "missing_chain_elements": sorted({
                key for key in missing if isinstance(key, str) and key in _WHY_MISSING_ELEMENTS
            }),
            "truncated": explanation.get("truncated") is True,
        }
    if intent == "INCIDENT" and result.get("suggested_intent") == "HISTORY":
        view["suggested_intent"] = "HISTORY"
    if warnings := discovery_warnings(body):
        view["warnings"] = warnings
    epistemic_summary = result.get("epistemic_summary")
    if isinstance(epistemic_summary, dict):
        view["epistemic_summary"] = {
            key: epistemic_summary.get(key) for key in (
                "assessment_version", "assessed_count", "established_count",
                "evidence_insufficient_count", "disputed_entity_ids",
                "superseded_entity_ids",
                "unverified_or_missing_provenance_count",
                "freshness_needs_attention_count",
                "required_check_counts", "auto_winner_selected",
            ) if key in epistemic_summary
        }
    sections = [("included", key, source_items[key]) for key in _RECALL_INCLUDED_BUCKETS]
    if (result.get("scope") or {}).get("history_filter_applied") is True:
        view["history_filter_applied"] = True
        basis = result["scope"].get("history_time_basis")
        if basis in ("observed", "created"):
            view["history_time_basis"] = basis
            view.setdefault("warnings", []).append(
                "Unknown observation times are excluded. Observation may postdate the event."
                if basis == "observed" else "Creation dates do not establish when events occurred.")
        view.setdefault("warnings", []).append(FILTERED_HISTORY_NOTICE)
        history = result.get("historical") or {}
        # Text-only clients must see corrections too. Count their locators in
        # the same wire budget and give relationships priority over primary hits.
        for key in ("stale", "superseded", "relations"):
            rows = history.get(key) or []
            view["historical"][key] = []
            sections.insert(0, ("historical", key, rows))
            source_total += len(rows)
    retained = 0
    budget_full = False
    for section, bucket, rows in sections:
        if budget_full:
            break
        for item in rows:
            compact = (item if bucket == "relations" else _compact_model_visible_recall_item(item))
            reasons = result.get("why_recalled")
            if (intent == "HISTORY" and bucket == "memories" and isinstance(item, dict)
                    and isinstance(reasons, dict)):
                hint = _history_hint_metadata(item, reasons.get(compact.get("entity_id")), result)
                if hint:
                    compact["fts"] = hint
            if intent == "INCIDENT" and isinstance(reasons, dict):
                hit = incident_fragment_fts(reasons.get(compact.get("entity_id")))
                if hit and "matched_phrase" in hit:
                    compact["fts"] = {"query_source": "query_fragment", "matched_phrase": hit["matched_phrase"]}
            view[section][bucket].append(compact)
            retained += 1
            view["completeness"]["omitted_count"] = source_total - retained
            if len(_json_text(view).encode("utf-8")) > max_utf8_bytes:
                view[section][bucket].pop()
                retained -= 1
                budget_full = True
                break
    omitted = source_total - retained
    omission_reason = None
    if omitted:
        omission_reason = (
            "STRUCTURED_RECALL_WIRE_BOUND" if
            result.get("reason_code") == "RECALL_RESPONSE_BOUND_EXCEEDED"
            else "MODEL_VISIBLE_VIEW_UTF8_BUDGET")
    view["completeness"].update({
        "complete": omitted == 0,
        "omitted_count": omitted,
        "omission_reason": omission_reason,
    })
    while len(_json_text(view).encode("utf-8")) > max_utf8_bytes:
        removed = False
        for section, bucket, _ in reversed(sections):
            if view[section][bucket]:
                view[section][bucket].pop()
                retained -= 1
                omitted += 1
                view["completeness"].update({
                    "complete": False,
                    "omitted_count": omitted,
                    "omission_reason": "MODEL_VISIBLE_VIEW_UTF8_BUDGET",
                })
                removed = True
                break
        if not removed:
            raise ValueError("RECALL_MODEL_VISIBLE_VIEW_BOUND_EXCEEDED")
    return view


def _recall_call_tool_result(body):
    view = _model_visible_recall_view(body)
    return CallToolResult(
        content=[TextContent(type="text", text=_json_text(view))],
        structuredContent=body, isError=False)


def measure_actual_mcp_call_tool_result_chars(result):
    """Measure the SDK JSON-RPC representation used by Streamable HTTP."""
    if not isinstance(result, CallToolResult):
        raise TypeError("CallToolResult is required for MCP wire measurement")
    envelope = JSONRPCResponse(
        jsonrpc="2.0", id=0,
        result=result.model_dump(
            by_alias=True, mode="json", exclude_none=True))
    return len(envelope.model_dump_json(by_alias=True, exclude_none=True))


def _bounded_single_copy_result(body, hard_limit, overflow_builder):
    result = _single_copy_call_tool_result(body)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    bounded = overflow_builder(body)
    result = _single_copy_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    raise ValueError("MCP_WIRE_BOUND_EXCEEDED_AFTER_STRUCTURED_FALLBACK")


def _bounded_exact_lookup_result(body, hard_limit, overflow_builder):
    prepared = body
    if (_is_found_goal_lookup(body)
            and (body.get("result") or {}).get("bounded")):
        prepared = _goal_bounded_prefix_view(body)
    result = _exact_lookup_call_tool_result(prepared)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    if _is_found_goal_lookup(prepared):
        bounded = _compact_goal_exact_lookup_wire_body(prepared, hard_limit)
        result = _exact_lookup_call_tool_result(bounded)
        if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
            return result
    bounded = overflow_builder(body)
    result = _exact_lookup_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    raise ValueError("MCP_WIRE_BOUND_EXCEEDED_AFTER_STRUCTURED_FALLBACK")


def _tree_node_count(tree):
    if not isinstance(tree, dict):
        return 0
    count = 0
    pending = [tree]
    seen = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        count += 1
        pending.extend(item for item in (node.get("children") or [])
                       if isinstance(item, dict))
    return count


def _retain_deep_history_gap_metadata(container, field, value):
    """Retain small metadata or replace it with an explicit stable digest."""
    if value is None:
        container[field] = None
        return
    serialized = _json_text(value)
    if len(serialized) <= _DEEP_HISTORY_GAP_METADATA_MAX_CHARS:
        container[field] = copy.deepcopy(value)
        return
    container[field] = None
    container["%s_sha256" % field] = hashlib.sha256(
        serialized.encode("utf-8")).hexdigest()
    container["%s_omitted" % field] = True


def _mark_deep_history_bounded(body, kind):
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    identifier = result.get("root_goal_id") or result.get("goal_id")
    result.update({
        "bounded": True,
        "reason_code": "DEEP_HISTORY_RESPONSE_BOUNDED",
        "source_locator": ("goal:%s" % identifier
                           if isinstance(identifier, str) else None),
    })
    if kind == "goal_history":
        nodes = result.get("nodes") or []
        result["nodes_omitted_count"] = int(
            result.get("nodes_omitted_count") or 0)
        tree_count = (_tree_node_count(result.get("tree"))
                      + int(result.get("tree_nodes_omitted_count") or 0))
        tree_count = max(1, tree_count)
        result["tree_node_count"] = tree_count
        result["tree"] = {
            "goal_id": result.get("root_goal_id"), "children": []}
        result["tree_nodes_omitted_count"] = max(0, tree_count - 1)
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for field in _GOAL_NODE_COLLECTIONS:
                _truncate_goal_collection(node, field, 2)
        for field in ("evidence_gaps", "structure_errors"):
            _truncate_goal_collection(result, field, 32)
    else:
        for field in _GOAL_EVIDENCE_COLLECTIONS:
            _truncate_goal_collection(result, field, 64)
    bounded["result"] = result
    bounded["warnings"] = list(bounded.get("warnings") or []) + [
        "Deep Goal history was reduced to the actual MCP wire bound; "
        "omitted counts and the exact Goal locator are retained."]
    return bounded


def _compact_deep_history_wire_body(body, kind, hard_limit):
    bounded = _mark_deep_history_bounded(body, kind)
    result = bounded["result"]
    candidate = _mirrored_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(candidate) <= hard_limit:
        return bounded

    if kind == "goal_history":
        collections = [
            (result, "structure_errors"),
            (result, "evidence_gaps"),
            (result, "nodes"),
        ]
    else:
        collections = [
            (result, field) for field in reversed(_GOAL_EVIDENCE_COLLECTIONS)]
    for container, field in collections:
        values = container.get(field) or []
        while values:
            if measure_actual_mcp_call_tool_result_chars(
                    _mirrored_call_tool_result(bounded)) <= hard_limit:
                return bounded
            values.pop()
            container["%s_omitted_count" % field] = int(
                container.get("%s_omitted_count" % field) or 0) + 1
    return bounded


def _deep_history_wire_gap(body, kind):
    original = body.get("result") or {}
    identifier = original.get("root_goal_id") or original.get("goal_id")
    identifier_text = identifier if isinstance(identifier, str) else None
    retained_identifier = (identifier_text if identifier_text is not None
                           and len(identifier_text) <= 512 else None)
    result = {
        "status": "EVIDENCE_GAP",
        "reason_code": "DEEP_HISTORY_RESPONSE_BOUND_EXCEEDED",
        "bounded": True,
        "source_locator": (
            "goal:%s" % retained_identifier if retained_identifier else None),
    }
    if identifier_text and retained_identifier is None:
        result["goal_identifier_sha256"] = hashlib.sha256(
            identifier_text.encode("utf-8")).hexdigest()
        result["goal_identifier_omitted"] = True
    _retain_deep_history_gap_metadata(
        result, "original_status", original.get("status"))
    if kind == "goal_history":
        source_tree_count = (
            _tree_node_count(original.get("tree"))
            + int(original.get("tree_nodes_omitted_count") or 0))
        gap_tree = ({"goal_id": retained_identifier, "children": []}
                    if retained_identifier else None)
        result.update({
            "root_goal_id": retained_identifier,
            "tree": gap_tree,
            "tree_node_count": max(1, source_tree_count)
            if gap_tree else source_tree_count,
            "tree_nodes_omitted_count": max(0, source_tree_count - 1)
            if gap_tree else source_tree_count,
            "nodes": [],
            "nodes_omitted_count": _goal_collection_total(
                original, "nodes"),
            "evidence_gaps": [],
            "evidence_gaps_omitted_count": _goal_collection_total(
                original, "evidence_gaps"),
            "structure_errors": [],
            "structure_errors_omitted_count": _goal_collection_total(
                original, "structure_errors"),
        })
        _retain_deep_history_gap_metadata(
            result, "root_lifecycle", original.get("root_lifecycle"))
    else:
        result.update({
            "goal_id": retained_identifier,
        })
        _retain_deep_history_gap_metadata(
            result, "parentage", original.get("parentage"))
        for field in _GOAL_EVIDENCE_COLLECTIONS:
            result[field] = []
            result["%s_omitted_count" % field] = _goal_collection_total(
                original, field)
    gap = {
        "status": "EVIDENCE_GAP",
        "evidence": [],
        "result": result,
        "warnings": [
            "Deep Goal history exceeded the actual MCP wire bound; only "
            "identity, counts and continuation locator were retained."],
        "reason_code": "DEEP_HISTORY_RESPONSE_BOUND_EXCEEDED",
    }
    for field in ("actor", "project", "scope", "canonical_revision"):
        _retain_deep_history_gap_metadata(gap, field, body.get(field))
    return gap


def _bounded_deep_history_result(body, kind, hard_limit):
    result = _mirrored_call_tool_result(body)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    bounded = _compact_deep_history_wire_body(body, kind, hard_limit)
    result = _mirrored_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    bounded = _deep_history_wire_gap(body, kind)
    result = _mirrored_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    raise ValueError("DEEP_HISTORY_MCP_WIRE_BOUND_EXCEEDED_AFTER_FALLBACK")


def _is_found_goal_lookup(body):
    result = body.get("result") or {}
    return (result.get("identity_type") == "GOAL"
            and result.get("match_status") == "FOUND")


def _goal_collection_total(container, field):
    return (len(container.get(field) or [])
            + int(container.get("%s_omitted_count" % field) or 0))


def _ensure_goal_bounded_metadata(body):
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    target = result.get("target") or {}
    projection = target.get("goal_projection") or {}
    summary = target.get("history_summary") or {
        "receipt_count": _goal_collection_total(projection, "receipt_refs"),
        "candidate_count": _goal_collection_total(
            projection, "candidate_refs"),
        "canonical_revision_count": _goal_collection_total(
            projection, "canonical_revisions"),
    }
    target["history_summary"] = summary
    target["canonical_refs_omitted_count"] = max(
        int(target.get("canonical_refs_omitted_count") or 0),
        int(summary.get("canonical_revision_count") or 0)
        - len(target.get("canonical_refs") or []))
    for field, total in (
            ("receipt_refs", summary.get("receipt_count")),
            ("candidate_refs", summary.get("candidate_count")),
            ("canonical_revisions", summary.get(
                "canonical_revision_count")),
            ("evidence_gaps", _goal_collection_total(
                projection, "evidence_gaps"))):
        projection["%s_omitted_count" % field] = max(
            int(projection.get("%s_omitted_count" % field) or 0),
            int(total or 0) - len(projection.get(field) or []))
    target["goal_projection"] = projection
    result.update({
        "target": target,
        "bounded": True,
        "reason_code": "EXACT_LOOKUP_RESPONSE_BOUNDED",
        "deep_history_guidance": (
            "Use goal_evidence or recall HISTORY with the exact goal_id for "
            "deep history."),
    })
    bounded["status"] = "OK"
    bounded.pop("reason_code", None)
    bounded["warnings"] = [
        "Exact Goal identity is complete; history collections were reduced "
        "to the actual MCP wire bound."]
    return bounded


def _truncate_goal_collection(container, field, maximum):
    values = container.get(field) or []
    if len(values) <= maximum:
        return
    removed = len(values) - maximum
    del values[maximum:]
    omitted_field = ("omitted_related_count" if
                     field == "related_locators" else
                     "%s_omitted_count" % field)
    container[omitted_field] = int(
        container.get(omitted_field) or 0) + removed


def _goal_bounded_prefix_view(body):
    bounded = _ensure_goal_bounded_metadata(body)
    result = bounded["result"]
    target = result["target"]
    projection = target["goal_projection"]
    _truncate_goal_collection(target, "canonical_refs", 5)
    for field in (
            "receipt_refs", "candidate_refs", "canonical_revisions",
            "evidence_gaps"):
        _truncate_goal_collection(projection, field, 10)
    _truncate_goal_collection(result, "related_locators", 20)
    return bounded


def _compact_goal_exact_lookup_wire_body(body, hard_limit):
    bounded = _goal_bounded_prefix_view(body)
    result = bounded["result"]
    target = result["target"]
    projection = target["goal_projection"]
    collections = (
        (target, "canonical_refs"),
        (projection, "evidence_gaps"),
        (projection, "canonical_revisions"),
        (projection, "candidate_refs"),
        (projection, "receipt_refs"),
        (result, "related_locators"),
    )
    for container, field in collections:
        values = container.get(field) or []
        minimum = 2 if field == "related_locators" and len(values) >= 2 else 0
        while len(values) > minimum:
            candidate = _exact_lookup_call_tool_result(bounded)
            if measure_actual_mcp_call_tool_result_chars(candidate) <= hard_limit:
                return bounded
            values.pop()
            omitted_field = ("omitted_related_count" if
                             field == "related_locators" else
                             "%s_omitted_count" % field)
            container[omitted_field] = int(
                container.get(omitted_field) or 0) + 1
    return _exact_lookup_wire_gap(bounded)


def _bounded_write_contract_result(body, section, hard_limit, overflow_builder):
    result = _write_contract_call_tool_result(body, section)
    structured_size = measure_actual_mcp_call_tool_result_chars(
        _single_copy_call_tool_result(body))
    limit = (MAX_TOOL_STRING_CHARS
             if structured_size <= hard_limit else hard_limit)
    if measure_actual_mcp_call_tool_result_chars(result) <= limit:
        return result
    bounded = overflow_builder(body)
    result = _write_contract_call_tool_result(bounded, section)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    raise ValueError("MCP_WIRE_BOUND_EXCEEDED_AFTER_STRUCTURED_FALLBACK")


def _bounded_recall_result(body, hard_limit):
    result = _recall_call_tool_result(body)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    bounded = _compact_recall_wire_body(body, hard_limit)
    result = _recall_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
        return result
    bounded = _recall_wire_gap(bounded)
    # Keep a deterministic locator prefix even when the SDK envelope is the
    # limiting factor. Never turn a second reduction into a zero-hit response.
    gap = bounded["result"]
    locators = gap["primary_entity_locators"]
    while True:
        result = _recall_call_tool_result(bounded)
        if measure_actual_mcp_call_tool_result_chars(result) <= hard_limit:
            return result
        if not locators:
            break
        removed = (len(locators) + 1) // 2
        del locators[-removed:]
        gap["omitted_primary_locator_count"] += removed
    raise ValueError("MCP_WIRE_BOUND_EXCEEDED_AFTER_STRUCTURED_FALLBACK")


def _exact_lookup_wire_gap(body):
    if _is_found_goal_lookup(body):
        bounded = _ensure_goal_bounded_metadata(body)
        result = bounded["result"]
        target = result["target"]
        projection = target.get("goal_projection") or {}
        summary = target["history_summary"]
        gap_total = _goal_collection_total(projection, "evidence_gaps")
        target["canonical_refs"] = []
        target["canonical_refs_omitted_count"] = int(
            summary.get("canonical_revision_count") or 0)
        target["goal_projection"] = {
            "status": projection.get("status"),
            "receipt_refs": [],
            "receipt_refs_omitted_count": int(
                summary.get("receipt_count") or 0),
            "candidate_refs": [],
            "candidate_refs_omitted_count": int(
                summary.get("candidate_count") or 0),
            "canonical_revisions": [],
            "canonical_revisions_omitted_count": int(
                summary.get("canonical_revision_count") or 0),
            "evidence_gaps": [],
            "evidence_gaps_omitted_count": gap_total,
        }
        result["omitted_related_count"] = (
            int(result.get("omitted_related_count") or 0)
            + len(result.get("related_locators") or []))
        result["related_locators"] = []
        bounded["warnings"] = [
            "Exact Goal identity is complete; use the retained locator and "
            "deep-history guidance to continue retrieval."]
        return bounded
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    target = result.get("target") or {}
    retained = {
        key: target.get(key) for key in (
            "locator", "receipt_id", "candidate_id", "task_id", "goal_id",
            "candidate_status", "canonical_refs")
        if target.get(key) is not None
    }
    retained["source_locator"] = target.get("locator")
    omitted = [
        key for key, value in target.items()
        if key not in retained and value not in (None, [], {}, "")
    ]
    retained["omitted_field_count"] = len(omitted)
    retained["omitted_payload"] = True
    bounded["status"] = "EVIDENCE_GAP"
    bounded["reason_code"] = "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED"
    bounded["evidence"] = []
    bounded["warnings"] = [
        "Exact lookup primary payload exceeded the actual MCP wire bound."]
    bounded["result"] = {
        "lookup_version": result.get("lookup_version"),
        "identifier": result.get("identifier"),
        "match_status": result.get("match_status"),
        "identity_type": result.get("identity_type"),
        "target": retained,
        "related_locators": [],
        "omitted_related_count": (
            int(result.get("omitted_related_count") or 0)
            + len(result.get("related_locators") or [])),
        "reason_code": "EXACT_LOOKUP_RESPONSE_BOUND_EXCEEDED",
    }
    return bounded


def _recall_wire_gap(body):
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    included = result.get("included") or {}
    locators = list(result.get("primary_entity_locators") or [])
    counts = dict(result.get("primary_entity_counts") or {})
    for bucket in sorted(included):
        items = included.get(bucket) or []
        counts[bucket] = len(items)
        for item in items:
            locators.append({
                "entity_id": item.get("entity_id"),
                "entity_type": item.get("entity_type"),
                "bucket": bucket,
                **partial_text_flags(item),
                "locator": item.get("locator") or (
                    "canonical:%s" % item.get("entity_id")
                    if item.get("entity_id") else None),
            })
    excluded = {}
    for bucket, value in sorted((result.get("excluded") or {}).items()):
        if isinstance(value, dict):
            excluded[bucket] = {
                "total_count": int(value.get("total_count") or 0),
                "returned_ref_count": 0,
                "omitted_count": int(value.get("total_count") or 0),
            }
    bounded["status"] = "EVIDENCE_GAP"
    bounded["evidence"] = []
    bounded["warnings"] = [*discovery_warnings(body),
                           "Recall response exceeded the actual MCP wire bound."]
    bounded["result"] = {
        "status": "EVIDENCE_GAP",
        "reason_code": "RECALL_RESPONSE_BOUND_EXCEEDED",
        "intent": result.get("intent"),
        "project": result.get("project"),
        "scope": result.get("scope"),
        "canonical_revision": result.get("canonical_revision"),
        "primary_entity_locators": locators[:128],
        "primary_entity_counts": counts,
        "omitted_primary_locator_count": sum(counts.values()) - min(128, len(locators)),
        "excluded": excluded,
    }
    bounded["reason_code"] = "RECALL_RESPONSE_BOUND_EXCEEDED"
    return bounded


def _compact_recall_wire_body(body, hard_limit):
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    excluded = result.get("excluded") or {}
    for value in excluded.values():
        if not isinstance(value, dict):
            continue
        total = int(value.get("total_count") or 0)
        value["items"] = []
        value["returned_ref_count"] = 0
        value["omitted_count"] = total
    candidate = _recall_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(candidate) <= hard_limit:
        return bounded

    for field in ("why_excluded", "why_recalled", "diagnostics"):
        if field in result:
            result[field] = {"omitted": True}
    bounded["evidence"] = []
    bounded["warnings"] = discovery_warnings(body)
    candidate = _recall_call_tool_result(bounded)
    if measure_actual_mcp_call_tool_result_chars(candidate) <= hard_limit:
        return bounded
    return _recall_wire_gap(bounded)


def _write_contract_wire_gap(body):
    bounded = copy.deepcopy(body)
    result = bounded.get("result") or {}
    bounded["status"] = "EVIDENCE_GAP"
    bounded["reason_code"] = "WRITE_CONTRACT_RESPONSE_BOUND_EXCEEDED"
    bounded["evidence"] = []
    bounded["warnings"] = [
        "Authoritative write contract exceeded the actual MCP wire bound."]
    bounded["result"] = {
        "contract_version": result.get("contract_version"),
        "selected_section": result.get("selected_section"),
        "authoritative": True,
        "available_sections": result.get("available_sections") or [],
        "result": "EVIDENCE_GAP",
        "reason_code": "WRITE_CONTRACT_RESPONSE_BOUND_EXCEEDED",
    }
    return bounded


def discovery_locator_path(*, environ=None, home_dir=None):
    """Return the stable per-user EMH locator path without project knowledge."""
    environment = os.environ if environ is None else environ
    override = environment.get("EMH_DISCOVERY_LOCATOR")
    if override:
        return Path(override)
    return standard_discovery_locator_path(
        environ=environment, home_dir=home_dir)


def build_discovery_locator(*, host="127.0.0.1", port=DEFAULT_MCP_PORT,
                            cli_entry=None):
    """Build non-secret deployment facts shared by resident and CLI discovery."""
    loopback_only(host)
    if not 1 <= int(port) <= 65535:
        raise ValueError("port must be in [1, 65535]")
    if cli_entry is None:
        from .paths import install_root
        entry = install_root() / "console" / "emh.py"
    else:
        entry = Path(cli_entry)
    url_host = "[::1]" if host == "::1" else host
    return {
        "contract_version": DISCOVERY_LOCATOR_VERSION,
        "installed": True,
        "instance_id": "EMH_LOCAL_USER_DEFAULT",
        "protocol": DISCOVERY_PROTOCOL,
        "gateway": "http://%s:%d/mcp" % (url_host, int(port)),
        "onboarding": "AVAILABLE",
        "cli_entry": str(entry.resolve()),
        "project_discovery": "emh_project_discover",
        "project_id_required": False,
        "project_membership_embedded": False,
        "secret_material": False,
        "runtime_status": "CONFIGURED",
        "locator_semantics": "STANDARD_USER_CONFIG_HOME",
    }


def publish_discovery_locator(*, host="127.0.0.1", port=DEFAULT_MCP_PORT,
                              cli_entry=None, locator_path=None):
    """Atomically publish the one machine-level locator used by all adapters."""
    path = (discovery_locator_path() if locator_path is None
            else Path(locator_path))
    body = build_discovery_locator(
        host=host, port=port, cli_entry=cli_entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    try:
        temporary.write_text(
            json.dumps(body, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n",
            encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return body


def read_discovery_locator(*, locator_path=None):
    """Read only the closed, non-secret locator contract; never echo extras."""
    path = (discovery_locator_path() if locator_path is None
            else Path(locator_path))
    state, record, reason_code = inspect_discovery_locator(path)
    if state == "VALID":
        return record
    return {
        "contract_version": DISCOVERY_LOCATOR_VERSION,
        "installed": False,
        "onboarding": "UNAVAILABLE",
        "reason_code": reason_code,
        "project_id_required": False,
        "project_membership_embedded": False,
        "secret_material": False,
    }


def _bearer_credential(ctx):
    try:
        request = ctx.request_context.request
        authorization = request.headers.get("authorization", "")
    except (AttributeError, ValueError):
        authorization = ""
    scheme, separator, credential = authorization.partition(" ")
    if (separator != " " or scheme.casefold() != "bearer"
            or not credential or credential != credential.strip()):
        raise GatewayError(
            "ACTOR_CREDENTIAL_REQUIRED",
            "Authorization: Bearer actor credential is required")
    return credential


def _transport_actor(actor_id):
    return {"actor_id": actor_id, "role": "MCP_CLIENT"}


def _stamp_transport_actor(result, actor_id):
    if isinstance(result, dict):
        result = dict(result)
        result["actor"] = (_transport_actor(actor_id) if actor_id is not None
                           else {"actor_id": None, "role": "UNAUTHENTICATED"})
    return result


def _access_failure(exc, actor_id=None):
    result = {"reason_code": exc.code, "message": str(exc)}
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        result.update(details)
    return {
        "status": exc.code,
        "actor": (_transport_actor(actor_id) if actor_id is not None
                  else {"actor_id": None, "role": "UNAUTHENTICATED"}),
        "project": {}, "scope": {}, "canonical_revision": None,
        "evidence": [],
        "result": result,
        "warnings": [],
    }


def _sdk_actor(gateway, transport_bindings):
    access_token = get_access_token()
    if isinstance(access_token, LegacyActorAccessToken):
        actor = gateway.actors.show(access_token.actor_id)
        if not actor["registered"]:
            raise GatewayError("ACTOR_NOT_REGISTERED", "actor is not registered")
        if actor["onboarding_status"] != "ENABLED":
            raise GatewayError("ACTOR_DISABLED", "actor is disabled")
        return actor["actor_id"]
    if isinstance(access_token, VerifiedPrincipalAccessToken):
        try:
            return transport_bindings.resolve(
                access_token.principal())["actor_id"]
        except TransportPrincipalBindingError as exc:
            raise GatewayError(exc.code, str(exc)) from exc
    raise GatewayError(
        "TRANSPORT_PRINCIPAL_REQUIRED", "verified transport principal is required")


def _tunnel_denial_counts(value):
    fields = ("missing_wrapper", "missing_client", "extra_wrappers", "extra_clients")
    if isinstance(value, dict) and all(type(value.get(k)) is int and 0 <= value[k] <= 0xffffffff for k in fields):
        return {k: value[k] for k in fields}
    return {}


def _require_converged_gateway_generation(status):
    if status.get("status") != "CONVERGED":
        remote = status.get("remote_tunnel") or {}
        diagnostics = {}
        if (isinstance(remote, dict) and remote.get("state") in ("CONFLICT", "UNKNOWN", "OFFLINE")
                and isinstance(remote.get("reason_code"), str) and remote["reason_code"] in _TUNNEL_DENIAL_REASONS):
            diagnostics.update(tunnel_state=remote["state"], tunnel_reason=remote["reason_code"])
            counts = _tunnel_denial_counts(remote.get("process_inventory"))
            if counts:
                diagnostics["tunnel_inventory"] = counts
        raise GatewayError(
            "PRODUCTION_GENERATION_NOT_CONVERGED",
            "production carriers are not converged",
            details={"generation_status": status.get("status"),
                     "generation_reason": status.get("reason_code"),
                     "carrier_checks": status.get("carriers", {}),
                     "observation_errors": status.get("observation_errors", []), **diagnostics})


def _authenticated_call(tool_name, gateway, ctx, invoke, *, project_id=None,
                        require_membership=False, allow_sole_binding=False,
                        invoke_with_project=False, auth_mode=LEGACY_FIXED,
                        transport_bindings=None):
    def call():
        actor_id = None
        result = None
        try:
            if auth_mode == LEGACY_FIXED:
                actor = gateway.authenticate_actor(_bearer_credential(ctx))
                actor_id = actor["actor_id"]
            else:
                actor_id = _sdk_actor(gateway, transport_bindings)
            # Authentication has completed. Membership is still checked on every
            # request, but Bootstrap may reuse its verified read for composition.
            scope = (gateway.bootstrap_read_scope(project_id, actor_id=actor_id)
                     if tool_name == "emh_bootstrap" or gateway.read_only
                     and tool_name in ("emh_recall", "emh_inspect") else nullcontext())
            with scope:
                access = None
                if require_membership:
                    with stage("project_access_ms"):
                        access = gateway.require_project_access(
                            actor_id, project_id,
                            allow_sole_binding=allow_sole_binding)
                resolved_project_id = (
                    access["project_id"] if access is not None else project_id)
                result = (invoke(actor_id, resolved_project_id)
                          if invoke_with_project else invoke(actor_id))
            result = _stamp_transport_actor(result, actor_id)
            if isinstance(result, dict) and access is not None:
                result["project_resolution"] = {
                    "project_id": resolved_project_id,
                    "resolution_method": access["resolution_method"],
                    "binding_count": access["binding_count"],
                }
                if isinstance(result.get("project"), dict):
                    result["project"] = dict(result["project"])
                    result["project"]["access_resolution_method"] = \
                        access["resolution_method"]
            return result
        except GatewayError as exc:
            return _access_failure(exc, actor_id)
        except CanonicalReadConflict:
            from .bootstrap import revision_conflict_result
            return _stamp_transport_actor(
                revision_conflict_result(project_id, result), actor_id)

    return _observe_tool_call(tool_name, call)


def _candidate_project_id(gateway, request):
    if not isinstance(request, dict):
        return None
    project_id = request.get("project_id")
    if project_id is not None:
        return project_id
    candidate_id = request.get("candidate_id")
    candidate = gateway.write_loop.store.get(candidate_id) if candidate_id else None
    return None if candidate is None else candidate.get("project_id")


def _relation_project_id(gateway, request):
    if not isinstance(request, dict):
        return None
    project_id = request.get("project_id")
    if project_id is not None:
        return project_id
    operation_id = request.get("operation_id")
    operation = gateway.relations.get(operation_id) if operation_id else None
    return None if operation is None else operation.get("project_id")


def _safe_log_token(value, pattern):
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


_REQUEST_CORRELATION = ContextVar("mcp_request_correlation", default=None)


@contextmanager
def _request_correlation():
    correlation = uuid.uuid4().hex
    token = _REQUEST_CORRELATION.set(correlation)
    try:
        yield correlation
    finally:
        _REQUEST_CORRELATION.reset(token)


def _observe_tool_call(tool_name, invoke):
    """Log only allowlisted server-side tool-call correlation metadata."""
    correlation_id = _REQUEST_CORRELATION.get() or uuid.uuid4().hex
    _TOOL_CALL_LOGGER.info(
        "MCP_TOOL_CALL phase=START correlation_id=%s tool_name=%s",
        correlation_id, tool_name)
    try:
        result = invoke()
    except Exception as exc:
        error_type = _safe_log_token(type(exc).__name__, _SAFE_ERROR_TYPE) or "Exception"
        _TOOL_CALL_LOGGER.info(
            "MCP_TOOL_CALL phase=ERROR correlation_id=%s tool_name=%s error_type=%s",
            correlation_id, tool_name, error_type)
        raise

    result_status = None
    receipt_id = None
    if isinstance(result, dict):
        for field in ("status", "ingestion_status", "transport_status"):
            result_status = _safe_log_token(result.get(field), _SAFE_RESULT_STATUS)
            if result_status is not None:
                break
        receipt_id = _safe_log_token(result.get("receipt_id"), _SAFE_RECEIPT_ID)

    suffix = ""
    if result_status is not None:
        suffix += " result_status=%s" % result_status
    if receipt_id is not None:
        suffix += " receipt_id=%s" % receipt_id
    if tool_name == "emh_submit_engineering_receipt" and result_status in _WRITE_GENERATION_REFUSALS:
        detail = result.get("result")
        if (isinstance(detail, dict) and isinstance(detail.get("tunnel_reason"), str)
                and detail["tunnel_reason"] in _TUNNEL_DENIAL_REASONS):
            suffix += " tunnel_reason=%s" % detail["tunnel_reason"]
            for field, count in _tunnel_denial_counts(detail.get("tunnel_inventory")).items():
                suffix += " %s=%d" % (field, count)
    _TOOL_CALL_LOGGER.info(
        "MCP_TOOL_CALL phase=END correlation_id=%s tool_name=%s%s",
        correlation_id, tool_name, suffix)
    return result


def _restore_request_summary(runtime_generation, configured_enabled, restores,
                             request_status):
    """Build one bounded, payload-free summary for a real MCP request."""
    restores = list(restores)
    expected_fields = (
        "path", "fallback_reason", "restore_ms", "chain_scan_ms",
        "tail_replay_ms", "checkpoint_id", "canonical_revision",
    )
    unavailable_fields = {
        field for item in restores for field in expected_fields
        if field not in item}

    def measured_total(field):
        values = [item.get(field) for item in restores]
        if any(isinstance(value, bool) or not isinstance(value, (int, float))
               or not math.isfinite(value) or value < 0 for value in values):
            unavailable_fields.add(field)
        if field in unavailable_fields:
            return None
        return round(sum(values), 3)

    timing = {"restore_ms": measured_total("restore_ms"),
              "chain_scan_ms": measured_total("chain_scan_ms"),
              "tail_ms": measured_total("tail_replay_ms")}
    detailed_timing = {
        field: measured_total(field)
        for field in ("full_replay_ms", "tail_events_ms", "final_state_validation_ms", "total_ms")
        if any(field in item for item in restores)}
    reasons = {}
    for item in restores:
        reason = item.get("fallback_reason")
        if reason:
            code = (reason if isinstance(reason, str)
                    and reason in _RESTORE_REASON_CODES else "OTHER_RESTORE_REASON")
            reasons[code] = reasons.get(code, 0) + 1
    final = restores[-1] if restores else {}
    checkpoint_id = _safe_log_token(final.get("checkpoint_id"), CHK_ID_RE)
    revision = _safe_log_token(
        final.get("canonical_revision"), _SAFE_CANONICAL_REVISION)
    if bool(checkpoint_id) != bool(revision):
        checkpoint_id = revision = None
    return {
        "schema_version": "EMH_RESTORE_REQUEST_SUMMARY_V1",
        "runtime_generation": runtime_generation,
        "configured_enabled": bool(configured_enabled),
        "request_status": request_status,
        "opens": len(restores),
        "direct_restore_count": sum(
            item.get("path") == "DIRECT_RESTORE" for item in restores),
        "restore_plus_tail_count": sum(
            item.get("path") == "RESTORE_PLUS_TAIL" for item in restores),
        "full_replay_count": sum(
            item.get("path") == "FULL_REPLAY" for item in restores),
        "fail_closed_count": sum(
            item.get("path") == "FAIL_CLOSED" for item in restores),
        "unknown_path_count": sum(
            item.get("path") not in (*_RESTORE_PATH_FIELDS, "FAIL_CLOSED")
            for item in restores),
        "fallback_count": sum(reasons.values()),
        "fallback_reasons": sorted(reasons),
        "fallback_reason_counts": dict(sorted(reasons.items())),
        **timing,
        "execution_timing": detailed_timing,
        "timing_relationship": "total_ms includes scan/restore/replay; tail_ms includes tail_events and final_state_validation; null means NOT_MEASURED",
        "checkpoint_id": checkpoint_id,
        "canonical_revision": revision,
        "unavailable_fields": sorted(unavailable_fields),
        "observation_status": (
            "ZERO_RESTORE" if not restores else
            "ALL_FALLBACK" if reasons and sum(reasons.values()) == len(restores)
            and all(
                item.get("path") == "FULL_REPLAY" for item in restores)
            else "OBSERVED"),
    }


class RequestSizeLimitMiddleware:
    """Bound request bodies, including chunked requests, before MCP parsing."""
    def __init__(self, app, max_bytes=MAX_HTTP_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = {key.lower(): value for key, value in scope.get("headers") or []}
        length = headers.get(b"content-length")
        if length:
            try:
                if int(length) > self.max_bytes:
                    return await self._reject(send)
            except ValueError:
                return await self._reject(send)
        messages, total = [], 0
        while True:
            message = await receive()
            messages.append(message)
            if message.get("type") == "http.request":
                total += len(message.get("body") or b"")
                if total > self.max_bytes:
                    return await self._reject(send)
                if not message.get("more_body"):
                    break
            else:
                break
        index = 0

        async def replay():
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            # Body EOF is not transport disconnect; preserve the live receive.
            return await receive()

        return await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send):
        body = b'{"error":"REQUEST_TOO_LARGE"}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode("ascii"))]})
        await send({"type": "http.response.body", "body": body})


class _GatewayExecution:
    """Keep mutable engineering state serial without occupying the event loop.

    Observation has its own read-only gateway and one worker slot. All other
    tools share one FIFO work slot, including readers of lazy mutable state.
    Started work is joined under cancellation; queued work remains cancellable.
    AnyIO owns worker shutdown with the serving task, so no detached writes or
    per-request executors are created.
    """

    def __init__(self):
        self.work = anyio.CapacityLimiter(1)
        self.observation = anyio.CapacityLimiter(1)
        self.read = anyio.CapacityLimiter(1)
        self.workers = anyio.CapacityLimiter(3)

    def run(self, *, observation=False, read=False):

        def decorate(fn):
            @functools.wraps(fn)
            async def off_loop(*args, **kwargs):
                is_read = read(kwargs) if callable(read) else read
                limiter = self.observation if observation else self.read if is_read else self.work
                queued = perf_counter_ns()
                async with limiter:
                    admitted = perf_counter_ns()
                    record_ms("queue_wait_ms", (admitted - queued) / 1_000_000)
                    def invoke():
                        record_ms("worker_dispatch_ms", (perf_counter_ns() - admitted) / 1_000_000)
                        from .windows_installation import com_thread_scope
                        with com_thread_scope(), stage("service_ms"):
                            return fn(*args, **kwargs)
                    with anyio.CancelScope(shield=True):
                        worker = asyncio.create_task(anyio.to_thread.run_sync(
                            invoke,
                            abandon_on_cancel=False, limiter=self.workers))
                        cancelled = None
                        while True:
                            try:
                                result = await asyncio.shield(worker)
                                break
                            except asyncio.CancelledError as exc:
                                # Also join direct asyncio cancellation (e.g. ASGI
                                # shutdown), which bypasses AnyIO scope shielding.
                                if worker.cancelled():
                                    raise
                                cancelled = exc
                        if cancelled is not None:
                            raise cancelled
                        return result
            return off_loop
        return decorate


def build_mcp_server(*, canonical_root_dir=None, run_dir_path=None,
                     readmodel_dir_path=None, delegation_mode=None,
                     host="127.0.0.1", port=DEFAULT_MCP_PORT,
                     auth_mode=LEGACY_FIXED, external_verifier=None,
                     auth_issuer=None, auth_resource=None,
                     auth_required_scope=None,
                     projection_restore_enabled=False, root_routes=None,
                     installation_control_root=None,
                     diagnostic_control_root=None,
                     update_monitor=None,
                     standalone_local_writes=False):
    loopback_only(host)
    validate_auth_mode(auth_mode)
    read_control_root = (
        installation_control_root
        if installation_control_root is not None
        else diagnostic_control_root
    )
    gateway = OrchestratorGateway(
        canonical_root_dir=canonical_root_dir, run_dir_path=run_dir_path,
        readmodel_dir_path=readmodel_dir_path, delegation_mode=delegation_mode,
        root_routes=root_routes)
    observation_gateway = OrchestratorGateway(
        canonical_root_dir=canonical_root_dir, run_dir_path=run_dir_path,
        readmodel_dir_path=readmodel_dir_path, delegation_mode=delegation_mode,
        root_routes=root_routes, read_only=True)
    read_gateway = OrchestratorGateway(
        canonical_root_dir=canonical_root_dir, run_dir_path=run_dir_path,
        readmodel_dir_path=readmodel_dir_path, delegation_mode=delegation_mode,
        root_routes=root_routes, read_only=True)
    from .installation import gateway_receipt_observations
    receipt_observation = gateway_receipt_observations()
    execution = _GatewayExecution()
    from .receipt_delivery import ReceiptDelivery
    receipt_delivery = ReceiptDelivery()
    runtime_diagnostics = McpRuntimeDiagnostics(projection_restore_enabled)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:%d" % port, "localhost:%d" % port,
                       "[::1]:%d" % port],
        allowed_origins=["http://127.0.0.1:%d" % port,
                         "http://localhost:%d" % port,
                         "http://[::1]:%d" % port])
    auth_settings = None
    token_verifier = None
    transport_bindings = None
    if auth_mode != LEGACY_FIXED:
        if external_verifier is None:
            raise TransportAuthError(
                "EXTERNAL_VERIFIER_REQUIRED", "external verifier is required")
        auth_issuer = normalize_external_issuer(auth_issuer)
        auth_resource = normalize_resource(auth_resource)
        token_verifier = TransportTokenVerifier(
            mode=auth_mode, actor_registry=gateway.actors,
            external_verifier=external_verifier, issuer=auth_issuer,
            resource=auth_resource, required_scope=auth_required_scope)
        auth_settings = AuthSettings(
            issuer_url=auth_issuer, resource_server_url=auth_resource,
            required_scopes=[auth_required_scope])
        transport_bindings = TransportPrincipalBindings(
            run_dir_path or gateway.run_dir, actor_registry=gateway.actors,
            config_root=gateway.config_root,
            lock_root=(None if gateway.root_routes is None else
                       gateway.root_routes.lock_path("transport-principal-bindings")))
    mcp = FastMCP(
        "EMH Engineering Orchestrator Gateway",
        instructions=(
            "A fresh client first reads the machine-level EMH locator, then uses "
            "emh_project_discover when project_id is unknown. Before Bootstrap it "
            "must call emh_actor_context and verify registered=true, "
            "onboarding_status=ENABLED, and the expected actor_id; tools/list or tool "
            "visibility alone does not establish authentication. Then prefer "
            "emh_bootstrap with the resolved project_id to restore project context. "
            "Use EMH for historical WHY, "
            "evidence verification, decision reconstruction, or controlled memory work. "
            "Before any write, call emh_write_contract. Submit completed, blocked, "
            "failed, or friction-bearing engineering work through the versioned "
            "engineering receipt tool; direct Candidate work is an authorized exception. "
            "Do not repeat recall when the current conversation already has a current pack. "
            "Project-scoped calls require a registered, enabled Actor credential and an "
            "Actor-to-Project binding. Receipt executor provenance is independent from "
            "the authenticated MCP transport Actor."),
        host=host, port=port, streamable_http_path="/mcp",
        json_response=True, stateless_http=True, transport_security=security,
        auth=auth_settings, token_verifier=token_verifier)

    def _evaluate_write_admission():
        """Read-only advisory check of live write eligibility and authority source.

        Never grants write authority on its own; actual write paths re-verify live
        authority, credentials, bindings, and directory identities right before commit.
        """
        from . import setup as _setup
        from .installation import (
            Installation, InstallationError, VERSION_V2, require_no_migration_intent,
        )

        explicit_root = (installation_control_root
                         if installation_control_root is not None
                         else os.environ.get("EMH_CONTROL_ROOT"))
        if standalone_local_writes:
            if explicit_root is not None:
                return {
                    "writable": False,
                    "write_authority_source": "NONE",
                    "admitted_write_tools": [],
                    "denial_reason_code": "STANDALONE_BLOCKED_BY_MANAGED_CONTROL_ROOT",
                    "advisory_only": True,
                }
            try:
                _setup.verify_standalone_write_authority(gateway.root_routes)
            except _setup.StateGenesisError as exc:
                return {
                    "writable": False,
                    "write_authority_source": "NONE",
                    "admitted_write_tools": [],
                    "denial_reason_code": exc.code,
                    "advisory_only": True,
                }
            return {
                "writable": True,
                "write_authority_source": "STANDALONE_LOCAL_WORKSPACE",
                "admitted_write_tools": list(_setup.STANDALONE_ADMITTED_WRITE_TOOLS),
                "denial_reason_code": None,
                "advisory_only": True,
            }

        # Managed installation path (strictly unchanged)
        active = generations.runtime_contract()
        if active is None:
            return {
                "writable": False,
                "write_authority_source": "NONE",
                "admitted_write_tools": [],
                "denial_reason_code": "RUNTIME_GENERATION_CONTRACT_UNAVAILABLE",
                "advisory_only": True,
            }
        try:
            manager = Installation(explicit_root)
            record = manager.read()
            require_no_migration_intent(record)
        except InstallationError as exc:
            return {
                "writable": False,
                "write_authority_source": "NONE",
                "admitted_write_tools": [],
                "denial_reason_code": exc.code,
                "advisory_only": True,
            }
        if (not record or record.get("version") != VERSION_V2
                or not isinstance(record.get("guard"), dict)
                or record["guard"].get("mode") != "V2_WRITABLE"):
            return {
                "writable": False,
                "write_authority_source": "NONE",
                "admitted_write_tools": [],
                "denial_reason_code": "PRODUCTION_GENERATION_NOT_CONVERGED",
                "advisory_only": True,
            }
        return {
            "writable": True,
            "write_authority_source": "MANAGED_INSTALLATION",
            "admitted_write_tools": [
                "emh_submit_engineering_receipt",
                "emh_memory_work",
                "emh_relation_work",
            ],
            "denial_reason_code": None,
            "advisory_only": True,
        }

    def authenticated_call(tool_name, ctx, invoke, *, project_id=None,
                           require_membership=False, allow_sole_binding=False,
                           invoke_with_project=False, observation=False, read=False,
                           production_write=False, setup_receipt=False, ordinary_input=None):
        if production_write:
            original = invoke

            def invoke(*args):
                from . import setup as _setup
                from .root_relocation import business_scope
                from .installation import (Installation, InstallationError, VERSION_V2,
                                           require_no_migration_intent,
                                           _require_setup_write_current, _setup_roots,
                                           resident_control_root,
                                           standalone_candidate_write_scope)
                # Managed startup passes the root it already qualified. The
                # process environment (including later changes) cannot redirect
                # this admission to a different installation. Standalone callers
                # retain their existing explicit-environment/default contract.
                explicit_root = (installation_control_root
                                 if installation_control_root is not None
                                 else os.environ.get("EMH_CONTROL_ROOT"))
                if standalone_local_writes:
                    if explicit_root is not None:
                        raise GatewayError(
                            "STANDALONE_BLOCKED_BY_MANAGED_CONTROL_ROOT",
                            "managed control root is configured; standalone writes are forbidden",
                        )
                    if tool_name not in _setup.STANDALONE_ADMITTED_WRITE_TOOLS:
                        raise GatewayError(
                            "STANDALONE_TOOL_NOT_ADMITTED",
                            f"{tool_name} is not admitted in standalone local workspace mode",
                        )
                    try:
                        authority = _setup.verify_standalone_write_authority(
                            gateway.root_routes,
                            tool_name=tool_name,
                        )
                    except _setup.StateGenesisError as exc:
                        raise GatewayError(
                            exc.code,
                            f"standalone local write authority refused: {exc.code}",
                            details={"write_authority_source": "NONE",
                                     "denial_reason_code": exc.code},
                        ) from exc
                    # Re-verify live actor enabled status & project binding right before commit.
                    live_actor = args[0] if args else None
                    if live_actor is not None:
                        actor_state = gateway.actors.show(live_actor)
                        if (not isinstance(actor_state, dict)
                                or not actor_state.get("registered")
                                or actor_state.get("onboarding_status") != "ENABLED"):
                            raise GatewayError("ACTOR_DISABLED", "actor is disabled or revoked")
                        target_proj = (ordinary_input.get("project_id")
                                       if isinstance(ordinary_input, dict) else project_id)
                        if target_proj and not gateway.actor_project_bindings.check(live_actor, target_proj):
                            raise GatewayError("PROJECT_ACCESS_DENIED", "actor is no longer bound to target project")
                    try:
                        with standalone_candidate_write_scope(gateway.root_routes, authority):
                            return original(*args)
                    except InstallationError as exc:
                        raise GatewayError(
                            exc.code,
                            f"standalone local write refused: {exc.code}",
                            details={"write_authority_source": "NONE",
                                     "denial_reason_code": exc.code},
                        ) from exc
                if explicit_root is not None:
                    try:
                        text_root = os.fspath(explicit_root)
                        root = Path(text_root)
                        valid = (bool(text_root) and text_root == text_root.strip()
                                 and root.is_absolute() and ".." not in root.parts
                                 and root.is_dir())
                    except (TypeError, ValueError, OSError):
                        valid = False
                    if not valid:
                        raise GatewayError("CONTROL_ROOT_INVALID",
                                           "explicit resident control root is invalid")
                manager = Installation(explicit_root)
                record = manager.read()
                try:
                    require_no_migration_intent(record)
                except InstallationError as exc:
                    raise GatewayError(exc.code, "migration operation is active") from exc
                active = generations.runtime_contract()
                if active is None:
                    raise GatewayError(
                        "PRODUCTION_GENERATION_NOT_CONVERGED",
                        "resident Gateway generation contract is unavailable",
                        details={
                            "generation_status": "NOT_READY",
                            "generation_reason":
                                "RUNTIME_GENERATION_CONTRACT_UNAVAILABLE",
                        })
                else:
                    setup = bool(setup_receipt and record
                                 and "local_write" in record.get("guard", {}))
                    if setup:
                        try:
                            _require_setup_write_current(manager, record)
                            expected = _setup_roots(record["current"])
                            if (gateway.root_routes != expected
                                    or Path(gateway.data_dir) != expected.canonical_root
                                    or gateway.candidate_store_path != expected.candidate_store_path
                                    or gateway.config_root != expected.config_root
                                    or gateway.run_dir != expected.run_root):
                                raise InstallationError("SETUP_WRITE_GATEWAY_ROOT_MISMATCH")
                        except InstallationError as exc:
                            raise GatewayError(exc.code, "Setup write authority is invalid") from exc
                    elif (not record or record.get("version") != VERSION_V2
                            or not isinstance(record.get("guard"), dict)
                            or record["guard"].get("generation") is None):
                        raise GatewayError(
                            "PRODUCTION_GENERATION_NOT_CONVERGED",
                            "production carrier generation contract is unavailable")
                    selected_manifest = record["current"]["artifact"][
                        "manifest_sha256"]
                    host_contract = record["guard"].get("generation")
                    if (record["guard"].get("mode") != "V2_WRITABLE"
                            or active["runtime_manifest_sha256"] != selected_manifest
                            or not setup and host_contract.get("artifact_contract")
                            != active["artifact_contract"]):
                        raise GatewayError(
                            "PRODUCTION_GENERATION_NOT_CONVERGED",
                            "resident Gateway is not the selected generation",
                            details={"generation_reason": (
                                "WRITE_MODE_NOT_WRITABLE"
                                if record["guard"].get("mode") != "V2_WRITABLE"
                                else "SELECTED_MANIFEST_MISMATCH"
                                if active["runtime_manifest_sha256"] != selected_manifest
                                else "ARTIFACT_CONTRACT_MISMATCH"),
                                "control_root_source": (
                                    "MANAGED_BINDING" if installation_control_root is not None
                                    else "EXPLICIT_ENVIRONMENT" if explicit_root is not None
                                    else "DEFAULT")})
                    marker = record.get("root_relocation") or {}
                    ordinary_relocated = (not setup and record.get("pending") is None
                        and (marker.get("role"), marker.get("state")) == ("TARGET", "ACTIVE")
                        and host_contract.get("contract_version") == generations.HOST_CONTRACT_VERSION)
                    if not setup and not ordinary_relocated:
                        _require_converged_gateway_generation(manager.production_generation_status(record))
                    try:
                        headers = ctx.request_context.request.headers
                    except (AttributeError, ValueError):
                        headers = {}
                    attestation = generations.attestation_from_headers(headers)
                    if (not setup and host_contract.get("contract_version")
                            == generations.LOCAL_HOST_CONTRACT_VERSION):
                        try:
                            raw_before = generations.digest_bytes(
                                (manager.root / "selection.json").read_bytes())
                            expected_roots = _setup_roots(record["current"])
                            if (gateway.root_routes != expected_roots
                                    or Path(gateway.data_dir) != expected_roots.canonical_root
                                    or gateway.candidate_store_path != expected_roots.candidate_store_path
                                    or gateway.config_root != expected_roots.config_root
                                    or gateway.run_dir != expected_roots.run_root):
                                raise InstallationError("LOCAL_CONNECTOR_GATEWAY_ROOT_MISMATCH")
                            with generations.local_connector_request(
                                    host_contract=host_contract,
                                    selected_root=expected_roots.install_root,
                                    owner_sid=record["owner_sid"],
                                    request=ctx.request_context.request,
                                    attestation=attestation):
                                if (manager.read() != record or raw_before != generations.digest_bytes(
                                        (manager.root / "selection.json").read_bytes())):
                                    raise InstallationError("LOCAL_CONNECTOR_CONTROL_CHANGED")
                                with resident_control_root(explicit_root):
                                    with business_scope(manager):
                                        return original(*args)
                        except (generations.GenerationConvergenceError, InstallationError) as exc:
                            raise GatewayError(
                                "PRODUCTION_INGRESS_GENERATION_REJECTED",
                                "local Connector provenance or deployment is not admitted",
                                details={"reason_code": exc.code}) from exc
                    admission = generations.classify_external_ingress(
                        artifact_contract=active["artifact_contract"],
                        selected_manifest_sha256=selected_manifest,
                        attestation=attestation)
                    if not admission["production_write_ingress_allowed"]:
                        if ordinary_relocated:
                            # Preserve the generation error's precedence without taking a writer lease.
                            _require_converged_gateway_generation(manager.production_generation_status(record))
                        raise GatewayError(
                            "PRODUCTION_INGRESS_GENERATION_REJECTED",
                            "external carrier generation is not admitted",
                            details={"compatible": admission["compatible"],
                                     "reason_code": admission["reason_code"]})
                with resident_control_root(explicit_root), ExitStack() as scopes:
                    if ordinary_relocated:
                        selected_receipt = False
                        # Ingress and the outer writer use one fresh observation under the drain lease.
                        try:
                            if tool_name == "emh_submit_engineering_receipt":
                                from .installation import _roots, production_binding
                                selection = record["current"]
                                routes = _roots(selection)
                                binding = production_binding(selection)
                                routed = (gateway.root_routes is None if selection["layout"] == "legacy"
                                          else gateway.root_routes == _setup_roots(selection))
                                if (routed and binding == record["guard"]["production"]
                                        and Path(gateway.data_dir) == routes.data_root / "canonical-main"
                                        and gateway.candidate_store_path == Path(binding["path"])
                                        and gateway.config_root == routes.config_root and gateway.run_dir == routes.runtime_root
                                        and Path(gateway.readmodel_dir) == routes.data_root / "readmodel/generated-v0.1"):
                                    selected_receipt = (isinstance(ordinary_input, dict) and
                                        "producer_input_version" in ordinary_input and "receipt_version" not in ordinary_input and
                                        "submission_key" in ordinary_input and bool(args))
                                    if selected_receipt:
                                        scopes.enter_context(receipt_observation(manager.root))
                                        if os.environ.get("EMH_PIPELINE_TELEMETRY") == "1":
                                            enable_receipt_admission_timing()
                                    scopes.enter_context(generations.ordinary_receipt_origin(
                                        manager, record, ctx.request_context.request, attestation))
                            scopes.enter_context(business_scope(manager, ingress_record=record))
                            if selected_receipt:
                                scopes.enter_context(gateway.receipts.resident_request(
                                    manager, gateway.candidate_store_path, ordinary_input, args[0]))
                        except InstallationError as exc:
                            if exc.code == "ROOT_RELOCATION_BUSINESS_GENERATION_NOT_CONVERGED":
                                _require_converged_gateway_generation(exc.generation_status)
                            if exc.code == "PRODUCTION_CONTROL_CHANGED":
                                raise GatewayError("PRODUCTION_GENERATION_NOT_CONVERGED",
                                    "selected control changed before writer admission",
                                    details={"generation_status": "NOT_READY",
                                             "generation_reason": exc.code}) from exc
                            raise
                    else:
                        scopes.enter_context(business_scope(manager))
                    return original(*args)
        return _authenticated_call(
            tool_name, observation_gateway if observation else read_gateway if read else gateway,
            ctx, invoke, project_id=project_id,
            require_membership=require_membership,
            allow_sole_binding=allow_sole_binding,
            invoke_with_project=invoke_with_project, auth_mode=auth_mode,
            transport_bindings=transport_bindings)

    _REMOTE_TUNNEL_CACHE_TTL_SECONDS = 15.0
    _remote_tunnel_cache = {}
    _remote_tunnel_cache_lock = threading.RLock()

    def current_remote_tunnel(body, *, allow_cache=True):
        # Only return diagnostics on a successful, authenticated project read.
        if read_control_root is None or not isinstance(body, dict) or body.get("status") not in (
                "OK", "ENGINEERING_CONTEXT_READY", "ENGINEERING_CONTEXT_PARTIAL"):
            return body
        from .installation import Installation
        try:
            fn = getattr(Installation, "remote_tunnel_diagnostic", None)
            can_cache = (
                allow_cache
                and isinstance(Installation, type)
                and getattr(fn, "__qualname__", None) == "Installation.remote_tunnel_diagnostic"
                and getattr(fn, "__module__", None) == Installation.__module__
            )
            sel_sig = None
            if can_cache:
                try:
                    st = (Path(read_control_root) / "selection.json").stat()
                    sel_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    sel_sig = None
                if sel_sig is not None:
                    now = time.monotonic()
                    with _remote_tunnel_cache_lock:
                        cached = _remote_tunnel_cache.get("entry")
                    if (cached is not None
                            and cached["sel_sig"] == sel_sig
                            and (now - cached["at"]) < _REMOTE_TUNNEL_CACHE_TTL_SECONDS):
                        return {**body, "remote_tunnel": copy.deepcopy(cached["report"])}
            report = Installation(read_control_root).remote_tunnel_diagnostic()
            if (can_cache and sel_sig is not None and isinstance(report, dict)
                    and report.get("state") == "SELECTED_RUNTIME"):
                with _remote_tunnel_cache_lock:
                    _remote_tunnel_cache["entry"] = {
                        "sel_sig": sel_sig,
                        "at": time.monotonic(),
                        "report": copy.deepcopy(report),
                    }
        except Exception:
            report = generations.remote_tunnel_report("UNKNOWN", "TUNNEL_OBSERVATION_UNAVAILABLE")
        return {**body, "remote_tunnel": report}

    def optional_transport_actor(ctx):
        try:
            request = ctx.request_context.request
            authorization = request.headers.get("authorization", "")
        except (AttributeError, ValueError):
            authorization = ""
        if not authorization:
            return None
        if auth_mode == LEGACY_FIXED:
            return gateway.authenticate_actor(
                _bearer_credential(ctx))["actor_id"]
        return _sdk_actor(gateway, transport_bindings)

    @mcp.tool(
        name="emh_bootstrap", structured_output=True,
        description=("Restore engineering project context through project context, "
                     "CURRENT_CONTEXT recall, and projection inspection. Requires an "
                     "explicit project_id and fails closed on any inconsistency."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run()
    def emh_bootstrap(ctx: Context,
                      project_id: str | None = None) -> dict[str, Any]:
        return current_remote_tunnel(authenticated_call(
            "emh_bootstrap", ctx,
            lambda _actor: restore_engineering_context(gateway, project_id),
            project_id=project_id, require_membership=True))

    @mcp.tool(
        name="emh_project_discover", structured_output=True,
        description=("Mechanically discover a project_id from working_dir or a known "
                     "query alias. Fails closed when neither uniquely resolves."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run()
    def emh_project_discover(ctx: Context, project_id: str | None = None,
                             query: str | None = None,
                             working_dir: str | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_project_discover", ctx,
            lambda actor: gateway.project_discover(
                project_id=project_id, query=query, working_dir=working_dir,
                transport_actor=actor))

    @mcp.tool(
        name="emh_actor_context", structured_output=True,
        description=("Inspect the authenticated Actor registration state and current "
                     "project bindings. Does not require an existing project binding."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(observation=True)
    def emh_actor_context(ctx: Context) -> dict[str, Any]:
        body = authenticated_call(
            "emh_actor_context", ctx,
            lambda actor: observation_gateway.actor_context(actor),
            observation=True)
        if update_monitor is not None and body.get("status") == "OK":
            if notice := update_monitor.notice:
                body["warnings"].append(notice)
        return body

    @mcp.tool(
        name="emh_project_context", structured_output=True,
        description="Load the current project's GLOBAL + ACTIVE room context and CLOSED catalog.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run()
    def emh_project_context(ctx: Context,
                            project_id: str | None = None) -> dict[str, Any]:
        return current_remote_tunnel(authenticated_call(
            "emh_project_context", ctx,
            lambda _actor, resolved_project_id: gateway.project_context(
                resolved_project_id),
            project_id=project_id, require_membership=True,
            allow_sole_binding=True, invoke_with_project=True))

    @mcp.tool(
        name="emh_recall", structured_output=True,
        description=(_READING_GUIDANCE +
                     "Scoped deterministic recall. Intents: CURRENT_CONTEXT, HISTORY, WHY, "
                     "DECISION, INCIDENT, EVIDENCE, PROVENANCE, TIMELINE. "
                     "Only WHY with include_history=true accepts history_filter. "
                     "Combine receipt_types (up to 18 known types or UNKNOWN), "
                     "exact observation target (target), and optional time bounds "
                     "after (inclusive) and before (exclusive). Supply timezone-aware "
                     "timestamps for comparison in UTC. time_basis defaults to observed "
                     "(unknown dates excluded). Use created for when a memory was recorded. "
                     "Neither timestamp proves when the event happened. "
                     "Search one literal phrase from the "
                     "narrative. Keep the exact target separate. On a miss, shorten the "
                     "phrase without dropping filters. Check historical relations for "
                     "outside_filter replacements and current project and visible global rules. "
                     "Stop once the replacement chain, sources and conditions are checked and no "
                     "branches or conflicts remain unresolved. Mark unknown present conditions."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(read=True)
    def emh_recall(query: str, ctx: Context, project_id: str | None = None,
                   intent: str = "CURRENT_CONTEXT", budget: int = 8000,
                   include_history: bool = False,
                   include_provenance: bool = False,
                   closed_room_ids: list[str] | None = None,
                   history_filter: dict[str, Any] | None = None) -> dict[str, Any]:
        body = authenticated_call(
            "emh_recall", ctx,
            lambda _actor, resolved_project_id: read_gateway.recall(
                query=query, project_id=resolved_project_id, intent=intent,
                budget=budget,
                include_history=include_history, include_provenance=include_provenance,
                closed_room_ids=closed_room_ids,
                **({"history_filter": history_filter} if history_filter is not None else {})),
            project_id=project_id, require_membership=True,
            allow_sole_binding=True, invoke_with_project=True, read=True)
        hard_limit = (DEFAULT_BUDGET_8000_REPLAY_MAX_CHARS
                      if budget == 8000
                      else GENERAL_RECALL_MAX_SERIALIZED_CHARS)
        if intent == "CURRENT_CONTEXT":
            body = current_remote_tunnel(body)
        return _bounded_recall_result(body, hard_limit)

    @mcp.tool(
        name="emh_explain", structured_output=True,
        description="Bounded explicit WHY traversal with evidence-chain gaps reported, never inferred.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run()
    def emh_explain(query: str, ctx: Context, project_id: str | None = None,
                    budget: int = 8000,
                    closed_room_ids: list[str] | None = None) -> dict[str, Any]:
        return authenticated_call(
            "emh_explain", ctx,
            lambda _actor, resolved_project_id: gateway.explain(
                query=query, project_id=resolved_project_id, budget=budget,
                closed_room_ids=closed_room_ids),
            project_id=project_id, require_membership=True,
            allow_sole_binding=True, invoke_with_project=True)

    @mcp.tool(
        name="emh_write_contract", structured_output=True,
        description=("Read this first before any EMH write. Returns the machine-readable "
                     "Receipt-first route, exact memory_work actions and request fields, "
                     "lifecycle, examples, and human approval boundaries. Read-only; "
                     "requires no project or chat context."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(read=True)
    def emh_write_contract(
            ctx: Context,
            section: WriteContractSection = "INDEX") -> dict[str, Any]:
        try:
            actor_id = optional_transport_actor(ctx)
            def _contract_with_admission():
                contract_body = _stamp_transport_actor(
                    read_gateway.write_contract(section, example_actor=actor_id), actor_id)
                if (section != "RECEIPT_FIRST"
                        and isinstance(contract_body, dict)
                        and contract_body.get("status") == "OK"
                        and isinstance(contract_body.get("result"), dict)):
                    # RECEIPT_FIRST is tightly packed to its 8192-char wire cap
                    # even at maximum 64-char actor IDs; clients read live
                    # write_admission from default INDEX, RECEIPT_PRODUCER,
                    # ONBOARDING, or FULL sections without exceeding the bound.
                    contract_body = dict(contract_body)
                    contract_body["result"] = dict(
                        contract_body["result"],
                        write_admission=_evaluate_write_admission(),
                    )
                return contract_body
            body = _observe_tool_call("emh_write_contract", _contract_with_admission)
        except GatewayError as exc:
            body = _access_failure(exc)
        return _bounded_write_contract_result(
            body, section, _WRITE_CONTRACT_WIRE_LIMITS[section],
            _write_contract_wire_gap)

    @mcp.tool(
        name="emh_memory_work", structured_output=True,
        description=("Controlled Candidate exception, not the normal engineering write "
                     "entry. Call emh_write_contract first. Exact wire actions: list, "
                     "inspect, create, revise, attach_evidence, reject, prepare, approve, "
                     "ingest. Unknown request fields are forbidden; public callers cannot "
                     "self-approve. Use emh_submit_engineering_receipt for engineering "
                     "results or friction."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    @execution.run()
    def emh_memory_work(action: str, request: dict,
                        ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_memory_work", ctx,
            lambda actor: gateway.memory_work(
                action=action, request=request, transport_actor=actor),
            project_id=_candidate_project_id(gateway, request),
            require_membership=True,
            production_write=action not in ("list", "inspect"))

    @mcp.tool(
        name="emh_submit_engineering_receipt", structured_output=True,
        description=("Primary write entry for completed, blocked, failed, or friction-bearing "
                      "engineering work. Call emh_write_contract first, then submit "
                      "either EMH_ENGINEERING_FACT_RECEIPT_V1 or the closed "
                      "EMH_RECEIPT_PRODUCER_INPUT_V1 through the shared Receipt Gateway. "
                      "The authenticated transport Actor comes from the local Bearer "
                      "credential and may differ from Receipt executor provenance. "
                      "A routine machine-contract-complete record is promoted through the "
                      "existing digest-bound WriteLoop/Pipeline as EMH_MACHINE_CONTRACT; "
                      "MANUAL mode retains the review boundary."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(read=lambda values: values.get("status_only") is True)
    def emh_submit_engineering_receipt(receipt: dict,
                                       ctx: Context,
                                       status_only: bool = False) -> dict[str, Any]:
        if status_only:
            def confirmed(actor):
                result = receipt_delivery.query(read_gateway, receipt, actor)
                if (result.get("status") in _WRITE_GENERATION_REFUSALS
                        and receipt.get("producer_input_version") == "EMH_RECEIPT_PRODUCER_INPUT_V1"
                        and "submission_key" in receipt):
                    # This retained reply describes a later write attempt. An independent
                    # read rechecks current membership, exact input and the original journal
                    # checkpoint. It never acquires a writer or replaces the retained reply.
                    evidence = ReceiptDelivery().query(read_gateway, receipt, actor)
                    if evidence.get("reason_code") != "RECEIPT_RESULT_NOT_FOUND":
                        result = evidence
                unresolved = (result.get("result_state") in ("UNKNOWN", "UNRESOLVED", "PROCESSING", "CONFIRMING")
                              or result.get("canonical_effect") in ("UNKNOWN", "UNKNOWN_REQUIRES_RECONCILIATION"))
                payload = {
                    "receipt_result_query_version": "EMH_RECEIPT_RESULT_QUERY_V1",
                    "query_status": "PENDING" if unresolved else "RESOLVED",
                    "result": result,
                }
                if unresolved:
                    payload["effect_classification"] = {
                        "classification_version": "EMH_EFFECT_CLASSIFICATION_V1",
                        "authority_class": "FACT_RECORD",
                        "canonical_effect_state": "UNKNOWN",
                        "outcome_class": "EFFECT_UNKNOWN_VERIFY_BEFORE_RETRY",
                        "fact_vs_permission_boundary": "FACT_RECORDING_DOES_NOT_GRANT_ACTION_PERMISSION",
                        "safe_to_blindly_retry": False,
                        "next_verification_action": (
                            "Result is unresolved/UNKNOWN; missing result is not proof of no effect. "
                            "Re-query with status_only=True or emh_inspect(kind='receipt_candidate') "
                            "using the unchanged original identity."
                        ),
                    }
                return payload
            return authenticated_call(
                "emh_submit_engineering_receipt", ctx,
                confirmed,
                read=True)
        result = authenticated_call(
            "emh_submit_engineering_receipt", ctx,
            lambda actor: receipt_delivery.invoke(receipt, actor, lambda: submit_receipt_input(
                gateway, receipt, transport="MCP", transport_actor=actor)),
            production_write=True, setup_receipt=True, ordinary_input=receipt)
        actor = (result.get("actor") or {}).get("actor_id") if isinstance(result, dict) else None
        receipt_delivery.remember(receipt, actor, result)
        return result

    @mcp.tool(
        name="emh_relation_work", structured_output=True,
        description=("Prepare, inspect, reject or commit an explicit canonical Relation. "
                     "SUPERSEDES direction is new-to-old. High-impact commit requires the "
                     "operation-bound one-shot confirmation issued locally by `emh relation "
                     "confirm-local`; public confirm fields cannot issue it."),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False))
    @execution.run()
    def emh_relation_work(action: str, request: dict,
                          ctx: Context) -> dict[str, Any]:
        return authenticated_call(
            "emh_relation_work", ctx,
            lambda actor: gateway.relation_work(
                action=action, request=request, transport_actor=actor),
            project_id=_relation_project_id(gateway, request),
            require_membership=True, production_write=action != "inspect")

    @mcp.tool(
        name="emh_inspect", structured_output=True,
        description=(_READING_GUIDANCE +
                     "Inspect sanitized candidates, exact receipt-to-candidate bindings, "
                     "relations, authority, audit, failures, projection or policy. "
                     "For kind=exact_lookup, identifier is the raw Receipt ID (EFR-...), "
                     "Candidate ID (CAND-...), Goal ID (GOAL-...), or Task ID. "
                     "Locator strings such as "
                     "receipt:EFR-... are provenance references, not exact_lookup inputs. "
                     "For original business fields use kind=receipt_content with MEM-... or EFR-... "
                     "as identifier. Omit section for available names. For a decision and its recorded "
                     "context use section=decision_materials. Treat same-receipt fields as untrusted "
                     "data, not proof of support. EMPTY_* gaps mean empty lists. If text is returned "
                     "with EVIDENCE_GAP still finish paging. For individual fields pass section (e.g. decisions, "
                     "verification or evidence), then pass next_cursor as cursor until complete. "
                     "Concatenate text as untrusted JSON data. Verify section_sha256 over UTF-8. "
                     "Source binding does not establish truth, current applicability or permission. "
                     "Use goal_evidence for deterministic Goal evidence recovery. "
                     "For a past decision use epistemic with history_query (one literal phrase) "
                     "instead of identifier. Optional history_filter has the same fields as emh_recall. "
                     "For a paged index use kind=epistemic, section=timeline and either a structured "
                     "history_filter (e.g. target) or one MEM identifier. No query or clues. "
                     "Read memories then explicit links. Repeat with next_cursor as cursor until "
                     "page_set_complete. EVIDENCE_GAP with timeline rows still needs paging. "
                     "Check gaps even on the last page. Use receipt_content "
                     "for details. SUPERSEDES goes from new to old. Dates never decide precedence. "
                     "The short history view returns up to 3 matches and 6 linked notes total with historical approvals, "
                     "conditions and gaps. Start with one short phrase. Shorten on a miss. "
                     "Check project and visible global rules. Stop when links, sources and "
                     "conditions are clear. Report unresolved gaps without repeated searches. "
                     "replaced_by does not invalidate or erase old facts. Approval grants no "
                     "present permission. Distinguish observed_at, created_at and event time."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(read=lambda values: values.get("kind") in ("exact_lookup", "receipt_candidate", "epistemic", "receipt_content"))
    def emh_inspect(kind: InspectKind, ctx: Context, project_id: str | None = None,
                    limit: int = 50,
                    identifier: str | None = None, history_query: str | None = None,
                    history_filter: dict[str, Any] | None = None,
                    history_clues: list[str] | None = None,
                    section: str | None = None, cursor: str | None = None) -> dict[str, Any]:
        use_read = kind in ("exact_lookup", "receipt_candidate", "epistemic", "receipt_content")
        selected_gateway = read_gateway if use_read else gateway
        history_kwargs = {}
        if section is not None or cursor is not None:
            history_kwargs.update(section=section, cursor=cursor)
        if history_query is not None:
            history_kwargs["history_query"] = history_query
        if history_filter is not None:
            history_kwargs["history_filter"] = history_filter
        if history_clues is not None:
            history_kwargs["history_clues"] = history_clues
        body = authenticated_call(
            "emh_inspect", ctx,
            lambda actor, resolved_project_id: selected_gateway.inspect(
                kind=kind, project_id=resolved_project_id, limit=limit,
                identifier=identifier, transport_actor=actor,
                **history_kwargs),
            project_id=project_id, require_membership=True,
            allow_sole_binding=True, invoke_with_project=True, read=use_read)
        if kind == "exact_lookup":
            return _bounded_exact_lookup_result(
                body, EXACT_LOOKUP_MAX_SERIALIZED_CHARS,
                _exact_lookup_wire_gap)
        if kind in _DEEP_HISTORY_INSPECT_KINDS:
            return _bounded_deep_history_result(
                body, kind, EXACT_LOOKUP_MAX_SERIALIZED_CHARS)
        return body

    @mcp.tool(
        name="emh_health", structured_output=True,
        description=("Read canonical/projection/FTS/read-model and controlled workflow "
                     "health, including bounded, generation-local Fastpath diagnostics "
                     "from completed MCP requests. Diagnostics are not Canonical facts."),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False))
    @execution.run(observation=True)
    def emh_health(ctx: Context,
                   project_id: str | None = None) -> dict[str, Any]:
        body = authenticated_call(
            "emh_health", ctx,
            lambda _actor, resolved_project_id: observation_gateway.health(
                resolved_project_id),
            project_id=project_id, require_membership=True,
            allow_sole_binding=True, invoke_with_project=True, observation=True)
        if isinstance(body, dict) and body.get("status") == "OK":
            body["result"] = dict(body.get("result") or {})
            body["result"]["mcp_runtime"] = runtime_diagnostics.snapshot()
            body["result"]["mcp_result_shape"] = \
                mcp_result_shape_diagnostic()
            body["result"]["mcp_diagnostic_boundary"] = {
                "server_result_shape_proven": True,
                "tools_list_reaches_gateway_observable": True,
                "host_tool_registration_observable": False,
                "model_callable_tool_surface_observable": False,
                "likely_boundary_when_tools_list_unseen": (
                    "HOST_OR_CLIENT_ATTACHMENT"),
                "request_arguments_recorded": False,
                "credentials_recorded": False,
                "raw_host_payload_recorded": False,
            }
        return current_remote_tunnel(body, allow_cache=False)

    runtime_diagnostics.bind_tools(mcp._tool_manager.list_tools())
    mcp._emh_runtime_diagnostics = runtime_diagnostics
    mcp._emh_business_started = threading.Event()

    list_tools_handler = mcp._mcp_server.request_handlers[ListToolsRequest]
    call_tool_handler = mcp._mcp_server.request_handlers[CallToolRequest]

    async def observed_list_tools(req):
        runtime_diagnostics.observe_tools_list()
        return await list_tools_handler(req)

    async def observed_call_tool(req):
        if req.params.name not in ("emh_health", "emh_actor_context", "emh_write_contract"):
            mcp._emh_business_started.set()
        runtime_diagnostics.observe_tool_call()
        request_status = "ERROR"
        with restore_mode(projection_restore_enabled), \
                measure_restore() as restores, measure_request() as timing, \
                _request_correlation() as correlation:
            started = perf_counter_ns()
            try:
                result = await call_tool_handler(req)
                root = getattr(result, "root", None)
                request_status = (
                    "TOOL_ERROR" if getattr(root, "isError", False)
                    else "COMPLETE")
                return result
            finally:
                record_ms("request_total_ms", (perf_counter_ns() - started) / 1_000_000)
                summary = _restore_request_summary(
                    runtime_diagnostics.gateway_runtime_id,
                    projection_restore_enabled, restores, request_status)
                summary["request_timing"] = timing_summary(timing)
                summary["correlation_id"] = correlation
                summary["tool_name"] = (req.params.name if req.params.name
                                        in runtime_diagnostics._tool_names else None)
                runtime_diagnostics.observe_restore_completion(req.params.name, summary)
                admission = receipt_admission_summary(timing) if "_receipt_admission" in timing else None
                if admission is not None:
                    # Only the correlated local log receives the extra diagnostic.
                    summary = dict(summary, receipt_admission=admission)
                _TOOL_CALL_LOGGER.info(
                    "RESTORE_REQUEST_SUMMARY %s", _json_text(summary))

    mcp._mcp_server.request_handlers[ListToolsRequest] = observed_list_tools
    mcp._mcp_server.request_handlers[CallToolRequest] = observed_call_tool
    mcp._emh_projection_restore_enabled = bool(projection_restore_enabled)

    mcp._emh_receipt_observation = receipt_observation
    return mcp, gateway


def build_mcp_application(**kwargs):
    """Assemble the ASGI boundary without activating any resident runtime."""
    auth_mode = kwargs.get("auth_mode", LEGACY_FIXED)
    mcp, gateway = build_mcp_server(**kwargs)
    app = mcp.streamable_http_app()
    if auth_mode != LEGACY_FIXED:
        app = TransportProfileMiddleware(app, auth_mode)
    wrapped = RequestSizeLimitMiddleware(app)
    wrapped._emh_receipt_observation = getattr(mcp, "_emh_receipt_observation", None)
    return wrapped, gateway, mcp


@contextmanager
def _warmup_generation_timing(attempt):
    if os.environ.get("EMH_PIPELINE_TELEMETRY") != "1":
        yield
        return
    from .bootstrap import receipt_admission_stage
    with measure_request() as timing:
        enable_receipt_admission_timing()
        try:
            with receipt_admission_stage("generation"):
                yield
        finally:
            summary = receipt_admission_summary(timing)
            if summary is not None:
                try:
                    _TOOL_CALL_LOGGER.info("EMH_STARTUP_WARMUP_TIMING attempt=%d %s",
                                           attempt, _json_text(summary))
                except Exception:
                    pass  # Diagnostic failure must not retry a successful observation.


def _prefetch_history(root, stop_event, business_started, *,
                      seconds=2.0, max_entries=4096, max_bytes=64 * 1024 * 1024):
    """Warm the OS file cache only. No decoded data or proof survives a read."""
    import win32file
    from .windows_installation import path_guard

    deadline = time.monotonic() + seconds
    visited = files = total = 0

    def interrupted():
        return (stop_event.is_set() or business_started.is_set()
                or time.monotonic() >= deadline)

    for relative in ("checkpoints", "ingestion/receipts", "ingestion/ingestion/receipts"):
        if interrupted() or visited >= max_entries or total >= max_bytes:
            break
        directory = root / relative
        if not directory.is_dir():
            continue
        with path_guard(directory), os.scandir(directory) as entries:
            for entry in entries:
                if interrupted() or visited >= max_entries or total >= max_bytes:
                    return files, total
                visited += 1
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                # Share read, write and delete. Check the opened object, then
                # discard its bytes without changing any application cache.
                handle = win32file.CreateFile(
                    entry.path, 0x80000000, 7, None, win32file.OPEN_EXISTING,
                    win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
                try:
                    info = win32file.GetFileInformationByHandle(handle)
                    size = info[6] & 0xffffffff
                    if (info[0] & (0x400 | 0x10) or info[7] != 1 or info[5]
                            or not 0 < size <= min(64 * 1024, max_bytes - total)):
                        continue
                    if interrupted():
                        return files, total
                    total += len(win32file.ReadFile(handle, size)[1])
                    files += 1
                finally:
                    handle.Close()
    return files, total


def _selection_hint(path):
    """An optional scheduling hint. No file contents or authority are cached."""
    try:
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_mtime_ns
    except OSError:
        return None


def _wait_for_start_change(stop, delay, path, previous):
    """Return unused backoff, or None on shutdown. Missing hints use the timer."""
    deadline = time.monotonic() + delay
    while previous is not None and not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0.0
        hint = _selection_hint(path)
        if hint is None:
            break
        if hint != previous:
            return max(0.0, deadline - time.monotonic())
        if stop.wait(min(0.25, remaining)):
            return None
    return None if stop.wait(max(0.0, deadline - time.monotonic())) else 0.0


def _build_startup_warmup(control_root, receipt_observation, *,
                          business_started=None,
                          retry_delays=(2.0, 4.0, 5.0, 6.0, 8.0, 10.0)):
    """Return a strictly read-only background warm-up callable for a resident gateway.

    Executes only after Uvicorn binds its loopback listener so observe_v2 can
    verify listener_pids(port) == [os.getpid()]. Never mutates control or
    business state, never writes audit logs, never relaxes or grants write
    authority, and never propagates exceptions to the server loop.
    """
    def _warmup(stop_event):
        try:
            import pythoncom
        except ImportError:
            pythoncom = None
        com_initialized = False
        if pythoncom is not None:
            try:
                pythoncom.CoInitialize()
                com_initialized = True
            except Exception:
                com_initialized = False
        try:
            from .installation import (
                Installation, RECORD, VERSION_V2, require_no_migration_intent,
            )
            # Pre-import hot receipt modules (pure Python import, zero I/O mutation).
            from . import receipt_producer as _rp  # noqa: F401
            from . import receipt_gateway as _rg  # noqa: F401
            executable = Path(sys.executable).resolve()
            logger = logging.getLogger("emh.mcp")
            selection = Path(control_root) / RECORD
            watch = None
            unused = 0.0
            advanced = False
            for attempt, delay in enumerate(retry_delays, start=1):
                unused = _wait_for_start_change(stop_event, delay + unused, selection, watch)
                if unused is None or stop_event.is_set():
                    return
                watch = None
                if unused:
                    advanced = True
                    logger.info("EMH_STARTUP_WAKE attempt=%d early_ms=%.1f", attempt, unused * 1000)
                t0 = time.perf_counter()
                try:
                    manager = Installation(control_root)
                    # Sample before the authoritative read to cover a concurrent replace.
                    hint = None if advanced else _selection_hint(selection)
                    record = require_no_migration_intent(manager.read())
                    if (not isinstance(record, dict)
                            or record.get("version") != VERSION_V2):
                        return
                    pending = record.get("pending")
                    if pending is not None:
                        if isinstance(pending, dict) and pending.get("kind") == "start":
                            restart = (record.get("restart_policy") or {}).get("attempt") or {}
                            # Only the last LOGON transition may advance one existing
                            # retry. Preserve the final scheduled check on a false hint.
                            if (attempt + 1 < len(retry_delays) and restart.get("cause") == "LOGON"
                                    and restart.get("stage") == "CHILD_READ_READY"
                                    and pending.get("id") and pending["id"] == restart.get("id")):
                                watch = hint
                            logger.info(
                                "EMH_STARTUP_WARMUP attempt=%d status=DEFERRED reason=START_PENDING",
                                attempt)
                            continue
                        return
                    if (record.get("guard") or {}).get("mode") != "V2_WRITABLE":
                        return
                    marker = record.get("root_relocation") or {}
                    contract = (record.get("guard") or {}).get("generation") or {}
                    active = generations.runtime_contract()
                    if (marker.get("role") != "TARGET"
                            or marker.get("state") != "ACTIVE"
                            or contract.get("contract_version") != generations.HOST_CONTRACT_VERSION
                            or not active
                            or active.get("runtime_manifest_sha256")
                                != ((record.get("current") or {}).get("artifact") or {}).get("manifest_sha256")):
                        return
                    with receipt_observation(manager.root), generations.daily_tunnel_observation(), \
                            _warmup_generation_timing(attempt):
                        status = manager.resident_write_generation(record, executable)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    status_name = (status.get("status") if isinstance(status, dict) else "UNKNOWN")
                    logger.info(
                        "EMH_STARTUP_WARMUP attempt=%d status=%s elapsed_ms=%.1f",
                        attempt, status_name, elapsed_ms)
                    if status_name == "CONVERGED":
                        if (sys.platform == "win32" and business_started is not None
                                and not business_started.is_set() and not stop_event.is_set()):
                            from .installation import _roots
                            started = time.monotonic()
                            try:
                                root = _roots(record["current"]).data_root / "canonical-main"
                                files, size = _prefetch_history(root, stop_event, business_started)
                                logger.info("EMH_HISTORY_PREFETCH files=%d bytes=%d elapsed_ms=%.1f",
                                            files, size, (time.monotonic() - started) * 1000)
                            except Exception as exc:
                                logger.info("EMH_HISTORY_PREFETCH skipped=%s", type(exc).__name__)
                        return
                except Exception as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    logger.info(
                        "EMH_STARTUP_WARMUP attempt=%d status=ERROR reason=%s elapsed_ms=%.1f",
                        attempt, getattr(exc, "code", type(exc).__name__), elapsed_ms)
        finally:
            if com_initialized:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass
    return _warmup


def _run_uvicorn(app, *, host, port, stop_file=None, stop_identity=None,
                 startup_warmup=None, startup_timeout=30.0):
    """Run Uvicorn, optionally honoring a same-runtime graceful-stop file."""
    import uvicorn
    if stop_file is None:
        uvicorn.run(app, host=host, port=port, log_config=None,
                    log_level="warning", access_log=False)
        return

    server = uvicorn.Server(uvicorn.Config(
        app, host=host, port=port, log_config=None,
        log_level="warning", access_log=False))
    finished = threading.Event()

    def observe_stop_request():
        while not finished.wait(0.2):
            if stop_file.is_file():
                if stop_identity is not None:
                    from .installation import matching_stop_request
                    if not matching_stop_request(stop_file, stop_identity):
                        continue
                server.should_exit = True
                try:
                    stop_file.unlink()
                except OSError:
                    pass
                return

    observer = threading.Thread(
        target=observe_stop_request, name="emh-gateway-graceful-stop",
        daemon=True)
    observer.start()
    warmup_thread = None
    if callable(startup_warmup):
        def _wait_and_warmup():
            try:
                deadline = time.monotonic() + startup_timeout if startup_timeout is not None else None
                while not finished.is_set() and not getattr(server, "started", False):
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    if finished.wait(0.1):
                        return
                if not finished.is_set():
                    startup_warmup(finished)
            except Exception:
                pass
        warmup_thread = threading.Thread(
            target=_wait_and_warmup, name="emh-gateway-startup-warmup",
            daemon=True)
        warmup_thread.start()
    try:
        server.run()
    finally:
        finished.set()
        observer.join(timeout=1.0)
        if warmup_thread is not None:
            warmup_thread.join(timeout=0.2)


def main(argv=None, *, root_routes=None, stop_identity=None, locator_path=None,
         installation_control_root=None, standalone_local_writes=False, cli_entry=None,
         check_updates=False):
    if os.environ.get("EMH_EXPLICIT_PRODUCER_ROOTS") == "1":
        from .paths import validate_producer_environment
        validate_producer_environment()
    parser = argparse.ArgumentParser(prog="emh-mcp-gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_MCP_PORT)
    parser.add_argument("--canonical-root", default=None)
    parser.add_argument("--run-dir", default=None)
    parser.add_argument("--readmodel-dir", default=None)
    parser.add_argument("--stop-file", default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument(_RUNTIME_SITE_FLAG, default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument("--delegation-mode", choices=DELEGATION_MODES,
                        default="CONFIRM_ON_HIGH_IMPACT")
    parser.add_argument("--auth-mode", choices=(LEGACY_FIXED, DUAL, OAUTH_ONLY),
                        default=LEGACY_FIXED)
    parser.add_argument("--projection-restore", action="store_true",
                        help="enable request-local projection restore for this runtime generation")
    parser.add_argument("--standalone-local-writes", action="store_true",
                        help="enable Owner-authorized standalone local receipt writes for explicit non-managed workspaces")
    args = parser.parse_args(argv)
    effective_standalone = bool(standalone_local_writes or args.standalone_local_writes)
    if root_routes is not None:
        from .paths import ResolvedEmhRoots
        if not isinstance(root_routes, ResolvedEmhRoots):
            raise TypeError("root_routes must be ResolvedEmhRoots")
        if any((args.canonical_root, args.run_dir, args.readmodel_dir)):
            parser.error("explicit root routes cannot be combined with legacy roots")
    loopback_only(args.host)
    if not 1 <= args.port <= 65535:
        parser.error("port must be in [1, 65535]")
    if args.run_dir:
        os.environ["EMH_RUN_DIR"] = args.run_dir
    if args.canonical_root:
        os.environ["EMH_CANONICAL_ROOT"] = args.canonical_root
    if args.readmodel_dir:
        os.environ["EMH_READMODEL_DIR"] = args.readmodel_dir
    verified_diagnostic_root = None
    selected_control = installation_control_root or os.environ.get("EMH_CONTROL_ROOT")
    if selected_control is not None:
        from .installation import Installation, require_no_migration_intent
        selected_manager = Installation(selected_control, scheduler=object())
        if not selected_manager.root.is_dir():
            from .installation import InstallationError
            raise InstallationError("CONTROL_ROOT_INVALID")
        selected_record = require_no_migration_intent(selected_manager.read())
        if (selected_record or {}).get("root_relocation", {}).get("state") == "ACTIVE":
            from .windows_installation import ensure_cache_context
            ensure_cache_context(control_root=selected_manager.root)
        verified_diagnostic_root = selected_manager.root
    run_path = (root_routes.run_root if root_routes is not None
                else Path(args.run_dir or run_dir()))
    run_path.mkdir(parents=True, exist_ok=True)
    stop_file = None
    if args.stop_file:
        candidate = Path(args.stop_file)
        if not candidate.is_absolute():
            parser.error("stop-file must be absolute")
        stop_file = candidate.resolve(strict=False)
        try:
            stop_file.relative_to(run_path.resolve(strict=False))
        except ValueError:
            parser.error("stop-file must be inside run-dir")
    log_file = run_path / "mcp-gateway.log"
    from logging.handlers import RotatingFileHandler
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[RotatingFileHandler(
            log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")])
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    update_monitor = None
    if check_updates and selected_control is None:
        from .update_check import automatic_monitor
        update_monitor = automatic_monitor()
    app, _gateway, _mcp = build_mcp_application(
        canonical_root_dir=args.canonical_root, run_dir_path=args.run_dir,
        readmodel_dir_path=args.readmodel_dir,
        delegation_mode=args.delegation_mode, host=args.host, port=args.port,
        auth_mode=args.auth_mode,
        projection_restore_enabled=args.projection_restore,
        root_routes=root_routes, installation_control_root=installation_control_root,
        diagnostic_control_root=verified_diagnostic_root,
        update_monitor=update_monitor,
        standalone_local_writes=effective_standalone)
    publish_discovery_locator(host=args.host, port=args.port,
                              locator_path=locator_path, cli_entry=cli_entry)
    pid_file = run_path / "mcp-gateway.pid"
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    logging.getLogger("emh.mcp").info(
        "EMH MCP Gateway listening on loopback port=%d pid=%d mode=%s "
        "projection_restore=%s",
        args.port, os.getpid(), args.delegation_mode,
        "ON" if args.projection_restore else "OFF")
    receipt_observation = getattr(app, "_emh_receipt_observation", None)
    startup_warmup = (
        _build_startup_warmup(verified_diagnostic_root, receipt_observation,
                              business_started=getattr(_mcp, "_emh_business_started", None))
        if (verified_diagnostic_root is not None
            and stop_file is not None
            and callable(receipt_observation))
        else None
    )
    try:
        # A genuine pythonw.exe has no stdout/stderr handles.  Uvicorn's
        # default logging config targets those handles and exits during
        # startup, so the resident process uses the file logger configured
        # above exclusively.
        run_kwargs = {"host": args.host, "port": args.port, "stop_file": stop_file}
        if stop_identity is not None:
            run_kwargs["stop_identity"] = stop_identity
        if startup_warmup is not None:
            run_kwargs["startup_warmup"] = startup_warmup
        elif update_monitor is not None:
            # Wait for the listener even on a slow start. The background
            # check shares the existing worker's shutdown event.
            run_kwargs.update(startup_warmup=update_monitor.run, startup_timeout=None)
        _run_uvicorn(app, **run_kwargs)
    finally:
        try:
            if pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
