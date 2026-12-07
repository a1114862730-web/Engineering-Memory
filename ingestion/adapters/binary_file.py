"""Binary-safe, explicitly authorized local-file evidence intake.

This module deliberately is not registered in the text Envelope adapter
registry. It performs no UTF-8 decoding, newline conversion, re-encoding, or
base64 wrapping; it delegates one streaming read to the existing EvidenceStore.
"""
from datetime import datetime
import re
import unicodedata
from urllib.parse import unquote

from ingestion.evidence_store import EvidenceError, EvidenceStore
from ingestion.sensitivity import SEMANTIC_SAFE, classify_structured_source


class BinaryEvidenceIntakeError(ValueError):
    """Binary evidence metadata or source admission failed closed."""


_MEDIA_TYPE_RE = re.compile(
    r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_CLASSIFICATION_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PORTABLE_LOCATOR_PREFIXES = (
    "<USER_HOME>/", "<OS_TEMP>/", "<PROJECT_ROOT>/",
    "urn:emh:", "content-ref:sha256:",
)
_PE_MEDIA_TYPE = "application/vnd.microsoft.portable-executable"
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9])[A-Za-z]:[\\/]")
_WINDOWS_USER_PATH_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9])(?:users|documents[ _-]?and[ _-]?settings)"
    r"[\\/][^\\/\s]+")
_POSIX_HOME_PATH_RE = re.compile(
    r"(?i)(?:^|[\s\"'(<>=])/(?:home|users)/[^/\s\"']+")
_UNC_PATH_RE = re.compile(
    r"(?i)(?<!:)(?:\\\\|//)[^\\/\s]+[\\/][^\\/\s]+")
_LOCAL_USERNAME_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(?:local[_ -]?user(?:name)?|windows[_ -]?user(?:name)?|"
    r"user[_ -]?name|username)\b\s*[:=]\s*\S+")
_CREDENTIAL_CARRIER_RE = re.compile(
    r"(?i)\b(?:windows\s+credential\s+manager|credential\s+manager|"
    r"credential[_ -]?(?:target|value|carrier)|generic\s+credential|"
    r"legacygeneric|cmdkey)\b|\bemh/(?:web_chatgpt|web-chatgpt)\b")
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?i)[\"']?\b(?:access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"authorization[_-]?code|id[_-]?token|token|code[_-]?verifier)\b"
    r"[\"']?\s*[:=]\s*[\"']?\S+")
_HEADER_ASSIGNMENT_RE = re.compile(
    r"(?i)[\"']?\b(?:authorization|cookie)\b[\"']?\s*[:=]\s*[\"']?\S+")
_BEARER_VALUE_RE = re.compile(
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}")
_OAUTH_EPHEMERAL_EQUALS_RE = re.compile(
    r"(?i)[\"']?\b(?:state|nonce|code[_-]?challenge)\b[\"']?\s*=\s*"
    r"[\"']?[^\s\"'&,;}]+")
_OAUTH_EPHEMERAL_JSON_RE = re.compile(
    r"(?i)[\"'](?:state|nonce|code[_-]?challenge)[\"']\s*:\s*"
    r"[\"'][^\"']+[\"']")
_OAUTH_EPHEMERAL_TOKEN_COLON_RE = re.compile(
    r"(?i)\b(?:state|nonce|code[_-]?challenge)\b\s*:\s*"
    r"[A-Za-z0-9._~+/=-]{12,}")
_MAX_PERCENT_DECODE_PASSES = 3


def _required_text(name, value, *, maximum):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise BinaryEvidenceIntakeError(
            "%s must be a non-empty string of at most %d characters"
            % (name, maximum))
    if _CONTROL_RE.search(value):
        raise BinaryEvidenceIntakeError("%s contains a control character" % name)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BinaryEvidenceIntakeError("%s is not valid UTF-8 text" % name) from exc
    return value


def _privacy_normalized_views(value):
    """Return bounded Unicode/percent-decoded views used only for rejection.

    The original string remains the durable value. Normalized views prevent a
    compatibility character or one/two layers of URL escaping from hiding a
    local path or credential marker. They are never persisted or returned in
    diagnostics.
    """
    views = []
    current = unicodedata.normalize("NFKC", value)
    for depth in range(_MAX_PERCENT_DECODE_PASSES + 1):
        if current not in views:
            views.append(current)
        if not _PERCENT_ESCAPE_RE.search(current):
            return tuple(views)
        if depth == _MAX_PERCENT_DECODE_PASSES:
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: PRIVACY_ENCODING_DEPTH")
        try:
            decoded = unquote(current, encoding="utf-8", errors="strict")
        except UnicodeError as exc:
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: PRIVACY_ENCODING_INVALID") from exc
        decoded = unicodedata.normalize("NFKC", decoded)
        if decoded == current:
            return tuple(views)
        current = decoded
    return tuple(views)


def _validate_privacy_safe_string(value):
    """Reject local identity/path and credential shapes without echoing raw."""
    for view in _privacy_normalized_views(value):
        if _CONTROL_RE.search(view):
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: PRIVACY_CONTROL_CHARACTER")
        if (_WINDOWS_ABSOLUTE_PATH_RE.search(view)
                or _WINDOWS_USER_PATH_RE.search(view)
                or _POSIX_HOME_PATH_RE.search(view)
                or _UNC_PATH_RE.search(view)):
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: LOCAL_PATH_OR_IDENTITY")
        if _LOCAL_USERNAME_ASSIGNMENT_RE.search(view):
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: LOCAL_USERNAME")
        if _CREDENTIAL_CARRIER_RE.search(view):
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: CREDENTIAL_CARRIER")
        if (_CREDENTIAL_ASSIGNMENT_RE.search(view)
                or _HEADER_ASSIGNMENT_RE.search(view)
                or _BEARER_VALUE_RE.search(view)
                or _OAUTH_EPHEMERAL_EQUALS_RE.search(view)
                or _OAUTH_EPHEMERAL_JSON_RE.search(view)
                or _OAUTH_EPHEMERAL_TOKEN_COLON_RE.search(view)):
            raise BinaryEvidenceIntakeError(
                "structured metadata rejected: SECRET_FIELD_ASSIGNMENT")


def validate_source_locator_sanitized(value):
    value = _required_text("source_locator_sanitized", value, maximum=2048)
    _validate_privacy_safe_string(value)
    lowered = value.lower()
    if ("\\" in value or value.startswith(("/", "//"))
            or any(part == ".." for part in value.split("/"))):
        raise BinaryEvidenceIntakeError(
            "source_locator_sanitized must use an approved portable locator")
    if value.startswith("content-ref:sha256:"):
        digest = value[len("content-ref:sha256:"):]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise BinaryEvidenceIntakeError(
                "content-ref locator must contain lowercase SHA-256")
        return value
    if value.startswith("urn:emh:"):
        if not re.fullmatch(r"urn:emh:[A-Za-z0-9][A-Za-z0-9:._-]{0,511}", value):
            raise BinaryEvidenceIntakeError("urn:emh locator is invalid")
        return value
    prefix = next(
        (item for item in _PORTABLE_LOCATOR_PREFIXES[:3]
         if value.startswith(item)), None)
    if prefix is None:
        raise BinaryEvidenceIntakeError(
            "source_locator_sanitized must use an approved portable locator")
    remainder = value[len(prefix):]
    # A placeholder is the only root. It cannot be followed by a second
    # absolute path, user-home shape, URI, query, fragment, or empty segment.
    if (not remainder or "//" in remainder or ":" in remainder
            or "?" in remainder or "#" in remainder
            or re.search(r"(?i)(?:^|/)(?:users|home)/[^/]+(?:/|$)", remainder)
            or re.search(r"(?i)(?:^|/)[a-z]:/", remainder)
            or "file:" in lowered or "://" in remainder):
        raise BinaryEvidenceIntakeError(
            "source_locator_sanitized embeds a non-portable path")
    return value


def validate_observed_at(value):
    value = _required_text("observed_at", value, maximum=64)
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise BinaryEvidenceIntakeError(
            "observed_at must be an RFC3339 timestamp") from exc
    if "T" not in value or parsed.tzinfo is None:
        raise BinaryEvidenceIntakeError(
            "observed_at must include time and timezone")
    return value


def validate_manifest_safe_structure(value):
    """Run the existing zero-raw-value structured secret inspection."""
    report = classify_structured_source(value, project_roots=())
    if report["decision"] != SEMANTIC_SAFE:
        raise BinaryEvidenceIntakeError(
            "structured metadata rejected: %s" % report["reason_code"])
    # The general classifier intentionally targets high-entropy credential
    # shapes. Evidence manifests additionally forbid credential-bearing field
    # syntax even when a synthetic/short value would not meet entropy rules.
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            _validate_privacy_safe_string(current)
        elif type(current) is dict:
            stack.extend(current.keys())
            stack.extend(current.values())
        elif type(current) is list:
            stack.extend(current)


class BinaryEvidenceFileIntake:
    """Validated streaming file intake into the one existing EvidenceStore."""

    def __init__(self, store):
        if not isinstance(store, EvidenceStore):
            raise TypeError("store must be EvidenceStore")
        self.store = store

    def ingest(self, path, *, expected_sha256=None, media_type,
               logical_name, classification, source_locator_sanitized,
               observed_at, support_attachment_eligible):
        media_type = _required_text("media_type", media_type, maximum=255)
        if not _MEDIA_TYPE_RE.fullmatch(media_type):
            raise BinaryEvidenceIntakeError("media_type is invalid")
        logical_name = _required_text("logical_name", logical_name, maximum=255)
        if "/" in logical_name or "\\" in logical_name:
            raise BinaryEvidenceIntakeError("logical_name must not contain a path")
        classification = _required_text(
            "classification", classification, maximum=128)
        if not _CLASSIFICATION_RE.fullmatch(classification):
            raise BinaryEvidenceIntakeError("classification is invalid")
        source_locator_sanitized = validate_source_locator_sanitized(
            source_locator_sanitized)
        observed_at = validate_observed_at(observed_at)
        if type(support_attachment_eligible) is not bool:
            raise BinaryEvidenceIntakeError(
                "support_attachment_eligible must be boolean")
        if (media_type == _PE_MEDIA_TYPE and support_attachment_eligible):
            raise BinaryEvidenceIntakeError(
                "portable executable cannot be a support attachment")

        metadata = {
            "object_origin": "BINARY_FILE_INTAKE",
            "media_type": media_type,
            "logical_name": logical_name,
            "classification": classification,
            "source_locator_sanitized": source_locator_sanitized,
            "observed_at": observed_at,
            "support_attachment_eligible": support_attachment_eligible,
        }
        validate_manifest_safe_structure(metadata)
        try:
            return self.store.store_file(
                path,
                expected_sha256=expected_sha256,
                metadata=metadata,
                strict_metadata=True,
                pre_publish_validator=self._validate_staged_attachment_policy,
            )
        except EvidenceError:
            raise BinaryEvidenceIntakeError(
                "BINARY_EVIDENCE_STORE_REJECTED") from None

    @staticmethod
    def _validate_staged_attachment_policy(staged_source, _digest, _size,
                                           metadata):
        """Inspect the exact staged/hash bytes before object publication."""
        try:
            with open(staged_source, "rb") as fh:
                signature = fh.read(2)
        except OSError as exc:
            raise EvidenceError("staged evidence signature is unreadable") from exc
        if signature == b"MZ" and metadata["support_attachment_eligible"]:
            raise EvidenceError(
                "portable executable bytes cannot be a support attachment")


# Short compatibility name for callers that use the task-card terminology.
BinaryFileAdapter = BinaryEvidenceFileIntake
