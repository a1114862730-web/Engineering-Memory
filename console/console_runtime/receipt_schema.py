"""ENGINEERING_FACT_RECEIPT_V1 deterministic envelope validation.

The receipt fixes the transport envelope while leaving business content inside
the list fields open.  It never accepts a caller-selected Room identifier.
"""
from datetime import datetime
import re

from runtime.jcs import canonical_json, jcs_sha256_hex


RECEIPT_VERSION = "EMH_ENGINEERING_FACT_RECEIPT_V1"
RECEIPT_ID_PREFIX = "EFR-"
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_ITEMS_PER_SECTION = 256
MAX_TEXT_CHARS = 32768
APPLICABILITY_SCOPE_VERSION = "EMH_APPLICABILITY_SCOPE_V1"
_APPLICABILITY_REQUIRED_FIELDS = frozenset({"version", "scope"})
_APPLICABILITY_OPTIONAL_FIELDS = frozenset({
    "applies_to_environment", "applies_to_version",
    "valid_from", "valid_to", "preconditions", "exclusions",
})
_APPLICABILITY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_APPLICABILITY_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")

ACTOR_ROLES = frozenset({
    "CONSTRUCTOR", "READ_ONLY_REVIEWER", "DESIGNER", "ORCHESTRATOR", "OTHER",
})
OUTCOME_RESULTS = frozenset({
    "PASS", "PARTIAL", "FAILED", "BLOCKED", "NO_CHANGE", "EVIDENCE_GAP",
})
CONTENT_SECTIONS = (
    "facts", "decisions", "friction", "verification", "unresolved",
    "next_actions", "constraints", "evidence",
)
REQUIRED_FIELDS = frozenset({
    "receipt_version", "project_id", "goal_id", "task_id", "actor",
    "actor_role", "receipt_type", "baseline", "outcome", "git",
    *CONTENT_SECTIONS,
})
OPTIONAL_FIELDS = frozenset({"receipt_id", "extensions"})
GOAL_NODE_VERSION = "EMH_GOAL_NODE_V1"
GOAL_NODE_RELATION_TYPES = frozenset({
    "ROOT", "AUDIT", "CONSTRUCTION", "REVIEW", "FIX", "RETEST",
    "CLOSEOUT", "BLOCKER",
})
_TOKEN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_RECEIPT_ID = re.compile(r"^EFR-[A-F0-9]{32}$")
_GOAL_ID = re.compile(r"^GOAL-[A-Z0-9][A-Z0-9._-]{0,255}$")


class ReceiptValidationError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _text(value, field, *, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ReceiptValidationError("INVALID_FIELD", "%s must be non-empty text" % field)
    if len(value) > MAX_TEXT_CHARS:
        raise ReceiptValidationError("INPUT_TOO_LARGE", "%s exceeds text limit" % field)
    return value.strip()


def _json_value(value, field, depth=0):
    if depth > 8:
        raise ReceiptValidationError("INPUT_TOO_DEEP", "%s exceeds nesting limit" % field)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        raise ReceiptValidationError("INVALID_FIELD", "%s must not contain floats" % field)
    if isinstance(value, str):
        if len(value) > MAX_TEXT_CHARS:
            raise ReceiptValidationError("INPUT_TOO_LARGE", "%s text exceeds limit" % field)
        return value
    if isinstance(value, list):
        if len(value) > MAX_ITEMS_PER_SECTION:
            raise ReceiptValidationError("INPUT_TOO_LARGE", "%s has too many items" % field)
        return [_json_value(item, "%s[]" % field, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_ITEMS_PER_SECTION:
            raise ReceiptValidationError("INPUT_TOO_LARGE", "%s has too many fields" % field)
        out = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise ReceiptValidationError("INVALID_FIELD", "%s keys must be short text" % field)
            out[key] = _json_value(item, "%s.%s" % (field, key), depth + 1)
        return out
    raise ReceiptValidationError("INVALID_FIELD", "%s must be JSON-compatible" % field)


def _state_block(value, field):
    if not isinstance(value, dict):
        raise ReceiptValidationError("INVALID_FIELD", "%s must be an object" % field)
    allowed = ({"revision", "starting_state"} if field == "baseline"
               else {"result", "resulting_state"})
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ReceiptValidationError(
            "INVALID_FIELD", "%s has unsupported fields: %s" % (field, ", ".join(unknown)))
    if field == "baseline":
        return {
            "revision": _text(value.get("revision"), "baseline.revision", nullable=True),
            "starting_state": _json_value(value.get("starting_state"),
                                          "baseline.starting_state"),
        }
    result = _text(value.get("result"), "outcome.result").upper()
    if result not in OUTCOME_RESULTS:
        raise ReceiptValidationError("INVALID_OUTCOME", "unsupported outcome.result")
    return {"result": result,
            "resulting_state": _json_value(value.get("resulting_state"),
                                           "outcome.resulting_state")}


def _git_block(value, actor_role):
    if not isinstance(value, dict) or set(value) - {"before", "after"}:
        raise ReceiptValidationError(
            "INVALID_FIELD", "git must contain only before and after")
    before = _json_value(value.get("before"), "git.before")
    after = _json_value(value.get("after"), "git.after")
    for name, item in (("before", before), ("after", after)):
        if item is not None and not isinstance(item, dict):
            raise ReceiptValidationError("INVALID_FIELD", "git.%s must be object or null" % name)
    if actor_role == "READ_ONLY_REVIEWER" and (before is not None or after is not None):
        raise ReceiptValidationError(
            "ROLE_GIT_CONFLICT", "read-only reviewer receipts cannot claim Git state")
    return {"before": before, "after": after}


def _goal_id(value, field, *, nullable=False):
    value = _text(value, field, nullable=nullable)
    if value is None:
        return None
    if not _GOAL_ID.fullmatch(value):
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE", "%s must be a GOAL-* identifier" % field)
    return value


def _goal_node(value, receipt_goal_id):
    if not isinstance(value, dict):
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE", "extensions.goal_node must be an object")
    required = {
        "version", "root_goal_id", "parent_goal_id", "relation_type",
    }
    unknown = sorted(set(value) - required)
    missing = sorted(required - set(value))
    if unknown:
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE",
            "extensions.goal_node has unsupported fields: %s"
            % ", ".join(unknown))
    if missing:
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE",
            "extensions.goal_node is missing fields: %s" % ", ".join(missing))
    if value.get("version") != GOAL_NODE_VERSION:
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE", "unsupported extensions.goal_node version")
    goal_id = _goal_id(receipt_goal_id, "goal_id")
    root_goal_id = _goal_id(
        value.get("root_goal_id"), "extensions.goal_node.root_goal_id")
    parent_goal_id = _goal_id(
        value.get("parent_goal_id"), "extensions.goal_node.parent_goal_id",
        nullable=True)
    relation_type = _text(
        value.get("relation_type"),
        "extensions.goal_node.relation_type").upper()
    if relation_type not in GOAL_NODE_RELATION_TYPES:
        raise ReceiptValidationError(
            "INVALID_GOAL_NODE", "unsupported goal node relation_type")
    if relation_type == "ROOT":
        if goal_id != root_goal_id or parent_goal_id is not None:
            raise ReceiptValidationError(
                "INVALID_GOAL_NODE",
                "ROOT requires goal_id == root_goal_id and parent_goal_id null")
    else:
        if parent_goal_id is None:
            raise ReceiptValidationError(
                "INVALID_GOAL_NODE", "non-ROOT goal node requires parent_goal_id")
        if goal_id == parent_goal_id:
            raise ReceiptValidationError(
                "INVALID_GOAL_NODE", "goal node cannot parent itself")
        if goal_id == root_goal_id:
            raise ReceiptValidationError(
                "INVALID_GOAL_NODE", "non-ROOT goal node cannot equal root_goal_id")
    return {
        "version": GOAL_NODE_VERSION,
        "root_goal_id": root_goal_id,
        "parent_goal_id": parent_goal_id,
        "relation_type": relation_type,
    }


def _parse_applicability_time(value, field):
    if value is None:
        return None, None
    if not isinstance(value, str) or not value.strip():
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "%s must be an RFC3339 date/timestamp or null" % field)
    text = value.strip()
    if _APPLICABILITY_DATE_RE.fullmatch(text):
        try:
            dt = datetime.fromisoformat(text + "T00:00:00+00:00")
        except ValueError as exc:
            raise ReceiptValidationError(
                "INVALID_APPLICABILITY_SCOPE", "%s is not a valid calendar date" % field) from exc
        return text, dt
    if _APPLICABILITY_DATETIME_RE.fullmatch(text):
        try:
            dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError as exc:
            raise ReceiptValidationError(
                "INVALID_APPLICABILITY_SCOPE", "%s is not a valid RFC3339 timestamp" % field) from exc
        return text, dt
    raise ReceiptValidationError(
        "INVALID_APPLICABILITY_SCOPE", "%s must be YYYY-MM-DD or timezone-aware RFC3339 timestamp" % field)


def _applicability_string_list(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 16:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "%s must be a list of at most 16 non-empty strings" % field)
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 512:
            raise ReceiptValidationError(
                "INVALID_APPLICABILITY_SCOPE", "%s items must be bounded non-empty strings" % field)
        out.append(item.strip())
    return out


def _applicability_scope(value):
    if not isinstance(value, dict):
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "extensions.applicability must be an object")
    allowed = _APPLICABILITY_REQUIRED_FIELDS | _APPLICABILITY_OPTIONAL_FIELDS
    unknown = sorted(set(value) - allowed)
    missing = sorted(_APPLICABILITY_REQUIRED_FIELDS - set(value))
    if unknown:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE",
            "extensions.applicability has unsupported fields: %s" % ", ".join(unknown))
    if missing:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE",
            "extensions.applicability is missing fields: %s" % ", ".join(missing))
    if value.get("version") != APPLICABILITY_SCOPE_VERSION:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "unsupported extensions.applicability version")
    scope = value.get("scope")
    if not isinstance(scope, str) or not scope.strip() or len(scope.strip()) > 256:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "extensions.applicability.scope must be bounded non-empty text")
    env_val = value.get("applies_to_environment")
    if env_val is not None:
        if not isinstance(env_val, str) or not env_val.strip() or len(env_val.strip()) > 256:
            raise ReceiptValidationError(
                "INVALID_APPLICABILITY_SCOPE", "applies_to_environment must be bounded text or null")
        env_val = env_val.strip()
    ver_val = value.get("applies_to_version")
    if ver_val is not None:
        if not isinstance(ver_val, str) or not ver_val.strip() or len(ver_val.strip()) > 256:
            raise ReceiptValidationError(
                "INVALID_APPLICABILITY_SCOPE", "applies_to_version must be bounded text or null")
        ver_val = ver_val.strip()
    valid_from, dt_from = _parse_applicability_time(
        value.get("valid_from"), "extensions.applicability.valid_from")
    valid_to, dt_to = _parse_applicability_time(
        value.get("valid_to"), "extensions.applicability.valid_to")
    if dt_from is not None and dt_to is not None and dt_from > dt_to:
        raise ReceiptValidationError(
            "INVALID_APPLICABILITY_SCOPE", "valid_from must not be later than valid_to")
    preconditions = _applicability_string_list(
        value.get("preconditions"), "extensions.applicability.preconditions")
    exclusions = _applicability_string_list(
        value.get("exclusions"), "extensions.applicability.exclusions")
    return {
        "version": APPLICABILITY_SCOPE_VERSION,
        "scope": scope.strip(),
        "applies_to_environment": env_val,
        "applies_to_version": ver_val,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "preconditions": preconditions,
        "exclusions": exclusions,
    }


def _extensions(value, receipt_goal_id):
    normalized = _json_value(value or {}, "extensions")
    if not isinstance(normalized, dict):
        raise ReceiptValidationError(
            "INVALID_FIELD", "extensions must be an object")
    if "goal_node" in normalized:
        if receipt_goal_id is None:
            raise ReceiptValidationError(
                "INVALID_GOAL_NODE", "goal_node requires receipt.goal_id")
        normalized["goal_node"] = _goal_node(
            normalized["goal_node"], receipt_goal_id)
    if "applicability" in normalized:
        normalized["applicability"] = _applicability_scope(
            normalized["applicability"])
    return normalized


def _validate_goal_lifecycle_correction(receipt):
    """Validate the versioned token inside the existing extensions surface."""
    if "goal_lifecycle_correction" not in receipt["extensions"]:
        return
    token = receipt["extensions"]["goal_lifecycle_correction"]
    required = {"schema", "action", "target", "expected_state_before",
                "resulting_state"}
    if (receipt["receipt_type"] != "POLICY_RECONCILIATION"
            or not receipt["goal_id"] or not isinstance(token, dict)
            or set(token) != required
            or token.get("schema") != "EMH_GOAL_LIFECYCLE_CORRECTION_V1"
            or token.get("action") != "INVALIDATE_ERRONEOUS_CLOSEOUT"
            or token.get("expected_state_before") != "CLOSED"
            or token.get("resulting_state") != "ACTIVE"):
        raise ReceiptValidationError(
            "INVALID_GOAL_LIFECYCLE_CORRECTION", "invalid correction token")
    target = token["target"]
    if (not isinstance(target, dict)
            or set(target) != {"receipt_id", "candidate_id",
                                   "canonical_revision"}
            or not isinstance(target["receipt_id"], str)
            or not _RECEIPT_ID.fullmatch(target["receipt_id"])
            or not isinstance(target["candidate_id"], str)
            or not target["candidate_id"].startswith("CAND-")
            or not isinstance(target["canonical_revision"], str)
            or not target["canonical_revision"].startswith("journal:")):
        raise ReceiptValidationError(
            "INVALID_GOAL_LIFECYCLE_CORRECTION", "invalid correction target")


def normalize_receipt(value):
    """Validate and return a normalized, content-addressed receipt."""
    if not isinstance(value, dict):
        raise ReceiptValidationError("INVALID_RECEIPT", "receipt must be an object")
    unknown = sorted(set(value) - REQUIRED_FIELDS - OPTIONAL_FIELDS)
    missing = sorted(REQUIRED_FIELDS - set(value))
    if unknown:
        if any(field in ("room_id", "canonical_room_id") for field in unknown):
            raise ReceiptValidationError(
                "CALLER_ROOM_FORBIDDEN", "caller must not select a canonical Room")
        raise ReceiptValidationError(
            "INVALID_FIELD", "unsupported receipt fields: %s" % ", ".join(unknown))
    if missing:
        raise ReceiptValidationError(
            "MISSING_FIELD", "missing receipt fields: %s" % ", ".join(missing))
    if value.get("receipt_version") != RECEIPT_VERSION:
        raise ReceiptValidationError("UNSUPPORTED_RECEIPT_VERSION", "unsupported receipt_version")

    project_id = _text(value.get("project_id"), "project_id")
    if not project_id.startswith("project:") or project_id == "project:":
        raise ReceiptValidationError("INVALID_PROJECT", "project_id must be project:<name>")
    goal_id = _text(value.get("goal_id"), "goal_id", nullable=True)
    task_id = _text(value.get("task_id"), "task_id", nullable=True)
    if goal_id is None and task_id is None:
        raise ReceiptValidationError("TASK_IDENTITY_REQUIRED", "goal_id or task_id is required")
    actor = _text(value.get("actor"), "actor")
    actor_role = _text(value.get("actor_role"), "actor_role").upper()
    if actor_role not in ACTOR_ROLES:
        raise ReceiptValidationError("INVALID_ACTOR_ROLE", "unsupported actor_role")
    receipt_type = _text(value.get("receipt_type"), "receipt_type").upper()
    if not _TOKEN.fullmatch(receipt_type):
        raise ReceiptValidationError("INVALID_RECEIPT_TYPE", "receipt_type must be an uppercase token")

    normalized = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": project_id,
        "goal_id": goal_id,
        "task_id": task_id,
        "actor": actor,
        "actor_role": actor_role,
        "receipt_type": receipt_type,
        "baseline": _state_block(value.get("baseline"), "baseline"),
        "outcome": _state_block(value.get("outcome"), "outcome"),
    }
    for section in CONTENT_SECTIONS:
        item = value.get(section)
        if not isinstance(item, list):
            raise ReceiptValidationError("INVALID_FIELD", "%s must be a list" % section)
        normalized[section] = _json_value(item, section)
    normalized["git"] = _git_block(value.get("git"), actor_role)
    normalized["extensions"] = _extensions(value.get("extensions"), goal_id)
    _validate_goal_lifecycle_correction(normalized)

    encoded = canonical_json(normalized).encode("utf-8")
    if len(encoded) > MAX_RECEIPT_BYTES:
        raise ReceiptValidationError("INPUT_TOO_LARGE", "receipt exceeds 1 MiB")
    digest = jcs_sha256_hex(normalized)
    derived_id = RECEIPT_ID_PREFIX + digest[:32].upper()
    supplied_id = value.get("receipt_id")
    if supplied_id is not None:
        supplied_id = _text(supplied_id, "receipt_id")
        if not _RECEIPT_ID.fullmatch(supplied_id) or supplied_id != derived_id:
            raise ReceiptValidationError(
                "RECEIPT_ID_DIGEST_MISMATCH", "receipt_id must equal the derived content identity")
    normalized["receipt_id"] = derived_id
    return normalized, digest
