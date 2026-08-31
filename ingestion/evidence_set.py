"""EMH_EVIDENCE_SET_V1: deterministic manifest-only evidence mapping.

An Evidence Set never stores member bytes. It verifies references to normal
EvidenceStore objects, serializes one closed canonical JSON manifest, and
stores that manifest as one additional normal EvidenceStore object. The
manifest object's SHA-256 is the evidence_set_id.
"""
import hashlib
import json
import re

from runtime.jcs import SAFE_INT_MAX, canonical_json

from .adapters.binary_file import (
    BinaryEvidenceIntakeError,
    validate_manifest_safe_structure,
    validate_observed_at,
    validate_source_locator_sanitized,
)
from .evidence_store import EvidenceError, EvidenceStore


EVIDENCE_SET_VERSION = "EMH_EVIDENCE_SET_V1"
EVIDENCE_SET_TYPE = "EXTERNAL_SUPPORT_EVIDENCE"
MAX_MEMBERS = 256

_TOP_FIELDS = frozenset({
    "evidence_set_version", "set_type", "project_id", "goal_id", "title",
    "members",
})
_MEMBER_FIELDS = frozenset({
    "artifact_id", "logical_name", "evidence_sha256", "size_bytes",
    "media_type", "classification", "transform",
    "support_attachment_eligible", "observed_at",
    "source_locator_sanitized",
})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROJECT_ID_RE = re.compile(r"^project:[a-z0-9][a-z0-9._-]{0,127}$")
_GOAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_MEDIA_TYPE_RE = re.compile(
    r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_CLASSIFICATION_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PE_MEDIA_TYPE = "application/vnd.microsoft.portable-executable"


class EvidenceSetError(ValueError):
    """Evidence Set validation or verification failed closed."""


def _closed_fields(value, required, label):
    if type(value) is not dict:
        raise EvidenceSetError("%s must be a JSON object" % label)
    actual = set(value)
    if actual != required:
        raise EvidenceSetError(
            "%s fields invalid: missing_count=%d unknown_count=%d"
            % (label, len(required - actual), len(actual - required)))


def _text(name, value, maximum):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise EvidenceSetError(
            "%s must be a non-empty string of at most %d characters"
            % (name, maximum))
    if _CONTROL_RE.search(value):
        raise EvidenceSetError("%s contains a control character" % name)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EvidenceSetError("%s is not valid UTF-8 text" % name) from exc
    return value


class EvidenceSet:
    """Create and verify manifest-only logical evidence sets."""

    def __init__(self, store):
        if not isinstance(store, EvidenceStore):
            raise TypeError("store must be EvidenceStore")
        self.store = store

    def canonical_bytes(self, manifest):
        normalized = self._normalize(manifest)
        return (canonical_json(normalized) + "\n").encode("utf-8")

    def create(self, manifest):
        """Verify all members, then atomically create the manifest object."""
        normalized = self._normalize(manifest)
        member_records = self._verify_members(normalized["members"])
        manifest_bytes = (canonical_json(normalized) + "\n").encode("utf-8")
        set_id = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_metadata = {
            "object_origin": EVIDENCE_SET_VERSION,
            "media_type": "application/json",
            "logical_name": "EMH_EVIDENCE_SET_V1.json",
            "classification": "EXTERNAL_SUPPORT_EVIDENCE_MANIFEST",
            "source_locator_sanitized": "content-ref:sha256:%s" % set_id,
            "support_attachment_eligible": False,
        }
        try:
            evidence_record = self.store.store_bytes(
                manifest_bytes,
                expected_sha256=set_id,
                metadata=manifest_metadata,
                strict_metadata=True,
            )
        except EvidenceError:
            raise EvidenceSetError("MANIFEST_OBJECT_STORE_FAILED") from None

        # Re-read exact durable bytes and revalidate all members before
        # reporting a complete set.
        return self._verify_loaded(
            set_id,
            expected_manifest=normalized,
            expected_bytes=manifest_bytes,
            evidence_record=evidence_record,
            preverified_members=member_records,
        )

    def verify(self, evidence_set_id):
        """Re-read and mechanically verify a complete Evidence Set."""
        if (not isinstance(evidence_set_id, str)
                or not _SHA256_RE.fullmatch(evidence_set_id)):
            raise EvidenceSetError(
                "evidence_set_id must be lowercase SHA-256 hex")
        return self._verify_loaded(evidence_set_id)

    def _verify_loaded(self, set_id, *, expected_manifest=None,
                       expected_bytes=None, evidence_record=None,
                       preverified_members=None):
        try:
            record = evidence_record or self.store.verify_object(set_id)
            raw = self.store.load(set_id)
        except EvidenceError:
            raise EvidenceSetError("MANIFEST_OBJECT_INVALID") from None
        if raw is None or hashlib.sha256(raw).hexdigest() != set_id:
            raise EvidenceSetError("manifest object hash mismatch")
        if record.get("object_origin") != EVIDENCE_SET_VERSION:
            raise EvidenceSetError("object is not an EMH_EVIDENCE_SET_V1 manifest")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise EvidenceSetError("manifest bytes are not valid UTF-8 JSON") from exc
        normalized = self._normalize(decoded)
        canonical = (canonical_json(normalized) + "\n").encode("utf-8")
        if raw != canonical:
            raise EvidenceSetError("manifest bytes are not canonical JCS plus LF")
        if expected_bytes is not None and raw != expected_bytes:
            raise EvidenceSetError("durable manifest bytes differ from input")
        if expected_manifest is not None and normalized != expected_manifest:
            raise EvidenceSetError("durable manifest differs from normalized input")
        member_records = (preverified_members if preverified_members is not None
                          else self._verify_members(normalized["members"]))
        # Even preverified members are checked again after durable publication.
        if preverified_members is not None:
            member_records = self._verify_members(normalized["members"])
        return {
            "evidence_set_id": set_id,
            "manifest_sha256": set_id,
            "evidence_set_complete": True,
            "manifest": normalized,
            "member_records": member_records,
            "evidence_record": record,
        }

    def _normalize(self, manifest):
        # Inspect the caller's complete semantic structure before any error can
        # report attacker-controlled keys or values. Diagnostics from the gate
        # are fixed reason codes and never include the matching material.
        try:
            validate_manifest_safe_structure(manifest)
        except BinaryEvidenceIntakeError as exc:
            raise EvidenceSetError(str(exc)) from None
        _closed_fields(manifest, _TOP_FIELDS, "manifest")
        if manifest["evidence_set_version"] != EVIDENCE_SET_VERSION:
            raise EvidenceSetError("unsupported evidence_set_version")
        if manifest["set_type"] != EVIDENCE_SET_TYPE:
            raise EvidenceSetError("unsupported set_type")
        project_id = _text("project_id", manifest["project_id"], 136)
        if not _PROJECT_ID_RE.fullmatch(project_id):
            raise EvidenceSetError("project_id is invalid")
        goal_id = _text("goal_id", manifest["goal_id"], 256)
        if not _GOAL_ID_RE.fullmatch(goal_id):
            raise EvidenceSetError("goal_id is invalid")
        title = _text("title", manifest["title"], 512)
        members = manifest["members"]
        if type(members) is not list or not (1 <= len(members) <= MAX_MEMBERS):
            raise EvidenceSetError("members must contain 1..%d objects" % MAX_MEMBERS)

        normalized_members = []
        artifact_ids = set()
        evidence_hashes = set()
        for index, member in enumerate(members):
            normalized = self._normalize_member(member, index)
            artifact_id = normalized["artifact_id"]
            digest = normalized["evidence_sha256"]
            if artifact_id in artifact_ids:
                raise EvidenceSetError(
                    "DUPLICATE_ARTIFACT_ID: members[%d]" % index)
            if digest in evidence_hashes:
                raise EvidenceSetError(
                    "DUPLICATE_EVIDENCE_SHA256: members[%d]" % index)
            artifact_ids.add(artifact_id)
            evidence_hashes.add(digest)
            normalized_members.append(normalized)
        normalized_members.sort(key=lambda item: item["artifact_id"])

        normalized_manifest = {
            "evidence_set_version": EVIDENCE_SET_VERSION,
            "set_type": EVIDENCE_SET_TYPE,
            "project_id": project_id,
            "goal_id": goal_id,
            "title": title,
            "members": normalized_members,
        }
        try:
            validate_manifest_safe_structure(normalized_manifest)
        except BinaryEvidenceIntakeError as exc:
            raise EvidenceSetError(str(exc)) from None
        return normalized_manifest

    def _normalize_member(self, member, index):
        _closed_fields(member, _MEMBER_FIELDS, "members[%d]" % index)
        artifact_id = _text(
            "artifact_id", member["artifact_id"], 128)
        if not _ARTIFACT_ID_RE.fullmatch(artifact_id):
            raise EvidenceSetError("artifact_id is invalid")
        logical_name = _text("logical_name", member["logical_name"], 255)
        digest = member["evidence_sha256"]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise EvidenceSetError(
                "evidence_sha256 must be lowercase SHA-256 hex")
        size = member["size_bytes"]
        if type(size) is not int or not (0 <= size <= SAFE_INT_MAX):
            raise EvidenceSetError("size_bytes is outside the JCS safe integer domain")
        media_type = _text("media_type", member["media_type"], 255)
        if not _MEDIA_TYPE_RE.fullmatch(media_type):
            raise EvidenceSetError("media_type is invalid")
        classification = _text(
            "classification", member["classification"], 128)
        if not _CLASSIFICATION_RE.fullmatch(classification):
            raise EvidenceSetError("classification is invalid")
        if member["transform"] != "NONE":
            raise EvidenceSetError("transform must be NONE")
        eligible = member["support_attachment_eligible"]
        if type(eligible) is not bool:
            raise EvidenceSetError("support_attachment_eligible must be boolean")
        try:
            observed_at = validate_observed_at(member["observed_at"])
            locator = validate_source_locator_sanitized(
                member["source_locator_sanitized"])
        except BinaryEvidenceIntakeError as exc:
            raise EvidenceSetError(str(exc)) from None
        return {
            "artifact_id": artifact_id,
            "logical_name": logical_name,
            "evidence_sha256": digest,
            "size_bytes": size,
            "media_type": media_type,
            "classification": classification,
            "transform": "NONE",
            "support_attachment_eligible": eligible,
            "observed_at": observed_at,
            "source_locator_sanitized": locator,
        }

    def _verify_members(self, members):
        records = []
        for index, member in enumerate(members):
            try:
                record = self.store.verify_object(
                    member["evidence_sha256"],
                    expected_size=member["size_bytes"],
                )
            except EvidenceError:
                raise EvidenceSetError(
                    "MEMBER_OBJECT_INVALID: members[%d]" % index) from None
            try:
                signature = self.store.read_prefix(
                    member["evidence_sha256"], 2)
            except EvidenceError:
                raise EvidenceSetError(
                    "MEMBER_OBJECT_UNREADABLE: members[%d]" % index) from None
            if ((member["media_type"] == _PE_MEDIA_TYPE or signature == b"MZ")
                    and member["support_attachment_eligible"]):
                raise EvidenceSetError(
                    "MEMBER_ATTACHMENT_POLICY_REJECTED: members[%d]" % index)
            records.append(record)
        return records
