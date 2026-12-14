"""Stable actor and response contracts for the EMH MCP Gateway."""
import hashlib
import math
import os
import re
from pathlib import Path


ACTOR = {"actor_id": "WEB_CHATGPT", "role": "ENGINEERING_ORCHESTRATOR"}
POLICY_DECISIONS = ("ALLOW", "REQUIRE_CONFIRMATION", "DENY")
DELEGATION_MODES = ("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT")

MAX_TOOL_STRING_CHARS = 32768
MAX_TOOL_LIST_ITEMS = 256
MAX_INLINE_EVIDENCE_BYTES = 1024 * 1024

_SECRET_VALUE = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]{12,}|bearer\s+\S+|"
    r"api[_-]?key\s*[:=]\s*\S+|authorization\s*[:=]\s*\S+)"
)
_WINDOWS_PATH = re.compile(r"(?i)(?:^|[\s'\"])[a-z]:[\\/][^\s'\"]+")


class GatewayError(ValueError):
    def __init__(self, code, message, *, status="INVALID_REQUEST", warnings=None,
                 details=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.warnings = list(warnings or [])
        self.details = dict(details or {})


def validate_payload_shape(value, *, depth=0):
    """Bound generic tool input before it reaches filesystem/canonical code."""
    if depth > 8:
        raise GatewayError("INPUT_TOO_DEEP", "tool input nesting exceeds 8")
    if isinstance(value, str):
        if len(value) > MAX_TOOL_STRING_CHARS:
            raise GatewayError("INPUT_TOO_LARGE", "tool string exceeds %d chars"
                               % MAX_TOOL_STRING_CHARS)
        return
    if isinstance(value, list):
        if len(value) > MAX_TOOL_LIST_ITEMS:
            raise GatewayError("INPUT_TOO_LARGE", "tool list exceeds %d items"
                               % MAX_TOOL_LIST_ITEMS)
        for item in value:
            validate_payload_shape(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_TOOL_LIST_ITEMS:
            raise GatewayError("INPUT_TOO_LARGE", "tool object has too many fields")
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 128:
                raise GatewayError("INVALID_FIELD", "tool field names must be short strings")
            validate_payload_shape(item, depth=depth + 1)
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    raise GatewayError("INVALID_FIELD", "tool input must contain JSON-compatible values")


def response(*, status, project, scope, canonical_revision, result=None,
             evidence=None, warnings=None, audit_receipt=None, policy=None):
    body = {
        "status": status,
        "actor": dict(ACTOR),
        "project": project or {},
        "scope": scope or {},
        "canonical_revision": canonical_revision,
        "evidence": list(evidence or []),
        "result": {} if result is None else result,
        "warnings": list(warnings or []),
    }
    if audit_receipt is not None:
        body["audit_receipt"] = audit_receipt
    if policy is not None:
        body["policy"] = policy
    return body


def opaque_local_reference(value):
    """Never return a local absolute path through the remote MCP surface."""
    if not value:
        return value
    text = str(value)
    looks_local = text.startswith("file://") or os.path.isabs(text) \
        or (len(text) > 2 and text[1:3] in (":\\", ":/"))
    if not looks_local:
        return text
    return "local-ref:sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def public_candidate(candidate):
    """Candidate response allowlist; envelope/source bytes/absolute paths stay local."""
    if candidate is None:
        return None
    evidence = candidate.get("evidence") or {}
    public = {
        "candidate_id": candidate.get("candidate_id"),
        "candidate_type": candidate.get("candidate_type"),
        "project_id": candidate.get("project_id"),
        "room_id": candidate.get("room_id"),
        "claim": candidate.get("claim"),
        "claim_domain": candidate.get("claim_domain"),
        "status": candidate.get("status"),
        "candidate_digest": candidate.get("candidate_digest"),
        "evidence": {
            "source_type": evidence.get("source_type"),
            "source_ref": opaque_local_reference(evidence.get("source_ref")),
            "source_revision": evidence.get("source_revision"),
            "content_hash": evidence.get("content_hash"),
            "observation_time": evidence.get("observation_time"),
            "attachments": sanitize_remote(
                list(candidate.get("evidence_attachments") or [])),
        },
        "review_packet": sanitize_remote(candidate.get("review_packet")),
        "review_packet_digest": candidate.get("review_packet_digest"),
        "canonical_refs": sanitize_remote(candidate.get("canonical_refs")),
        "created_at": candidate.get("created_at"),
        "updated_at": candidate.get("updated_at"),
        "errors": sanitize_remote(list(candidate.get("errors") or [])),
        "revision": candidate.get("revision"),
        "revision_history": sanitize_remote(
            list(candidate.get("revision_history") or [])),
    }
    return sanitize_remote(public)


def public_evidence(provenance):
    provenance = provenance or {}
    public = {
        "provenance_id": provenance.get("provenance_id"),
        "source_type": provenance.get("source_type"),
        "source_ref": opaque_local_reference(provenance.get("source_ref")),
        "source_revision": provenance.get("source_revision"),
        "authority_level": provenance.get("authority_level"),
        "claim_domain": provenance.get("claim_domain"),
        "verification_status": provenance.get("verification_status"),
        "room_scope": provenance.get("room_scope"),
        "captured_at": provenance.get("captured_at"),
        "content_hash": provenance.get("content_hash"),
    }
    return sanitize_remote(public)


_RECEIPT_TASK_HEADER = re.compile(
    r"\AENGINEERING_FACT_RECEIPT_V1\ngoal_id=[^\r\n]*\ntask_id=TASK-"
    r"(?=[A-Z0-9][A-Z0-9_-]*\nreceipt_type=[A-Z_]+\n)"
)


def sanitize_remote(value, key=""):
    """Recursive egress allow/scrub layer for machine-readable tool results."""
    lowered = key.casefold()
    if any(fragment in lowered for fragment in (
            "token", "secret", "password", "credential", "cookie",
            "authorization", "source_bytes", "source_text", "envelope")):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): sanitize_remote(v, str(k)) for k, v in value.items()
                if str(k).casefold() not in ("payload", "intake_source")}
    if isinstance(value, list):
        return [sanitize_remote(item, key) for item in value[:MAX_TOOL_LIST_ITEMS]]
    if isinstance(value, str):
        # A structural TASK- prefix ends in SK-. Ignore only that delimiter in
        # a receipt claim. Still scan the full suffix, other fields and body.
        scan = value
        if lowered == "claim" and (header := _RECEIPT_TASK_HEADER.match(value)):
            scan = value[:header.end() - 3] + " " + value[header.end():]
        if _SECRET_VALUE.search(scan):
            return "[REDACTED]"
        if ("path" in lowered or "root" in lowered or lowered == "source_ref"):
            return opaque_local_reference(value)
        if value.startswith("file://") or os.path.isabs(value) \
                or _WINDOWS_PATH.search(value):
            return "local-ref:sha256:" + hashlib.sha256(
                value.encode("utf-8")).hexdigest()
        return value[:MAX_TOOL_STRING_CHARS]
    return value


def public_error_message(exc):
    """Expose only stable Gateway messages; internal exception text stays local."""
    if isinstance(exc, GatewayError):
        return sanitize_remote(str(exc), "message")
    return "request rejected (%s)" % type(exc).__name__


def require_relative_project_path(path):
    p = Path(path)
    if p.is_absolute() or ".." in p.parts:
        raise GatewayError("PATH_OUTSIDE_PROJECT", "path must be project-relative")
    return str(p)
