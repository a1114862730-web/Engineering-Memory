"""Physical release checks and bounded replacement; no lifecycle authority."""
import hashlib
import io
import json
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
from threading import local
from typing import NamedTuple

from runtime.jcs import (
    SAFE_INT_MAX, SAFE_INT_MIN, canonical_json, JcsNumberDomainError,
)
from .candidate_store import (
    CandidateStore, CandidateStoreCorruptError, candidate_digest,
    _CHAINED_RECORD_PREFIX, _STORE_RECORD_FIELDS, _STORE_RECORD_KEY,
    _STORE_RECORD_VERSION, _legacy_record_digest, _persisted_record_digest,
)

_DEFAULT_DECODE_SNAPSHOT = CandidateStore._decode_snapshot
_DEFAULT_DECODE_LINES = CandidateStore._decode_lines
_DEFAULT_CANONICAL_JSON = canonical_json


def _validate_jcs_domain(value):
    """Verify JSON-decoded values satisfy RFC 8785 safe-integer and UTF-8 rules.

    Equivalent to checking ``(canonical_json(value) + "\\n").encode("utf-8")``
    without allocating serialized JSON strings for every record.
    """
    kind = type(value)
    if kind is str:
        if not value.isascii():
            value.encode("utf-8")
        return
    if kind is bool or value is None:
        return
    if kind is int:
        if not (SAFE_INT_MIN <= value <= SAFE_INT_MAX):
            raise JcsNumberDomainError("JCS_DOMAIN_UNSUPPORTED")
        return
    if kind is dict:
        for k, v in value.items():
            if type(k) is not str:
                raise TypeError("JCS key must be str")
            if not k.isascii():
                k.encode("utf-8")
            _validate_jcs_domain(v)
        return
    if kind is list or kind is tuple:
        for item in value:
            _validate_jcs_domain(item)
        return
    raise JcsNumberDomainError("JCS_DOMAIN_UNSUPPORTED")

PURE_LEGACY = "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
NONCANONICAL_LEGACY = "LEGACY_NONCANONICAL_FINAL_ROW"
VALID_CHAIN = "V2_OR_MIXED_VALID_CHAIN"
PARTIAL_TAIL = "PARTIAL_TAIL"
CORRUPT = "CORRUPT"


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("DUPLICATE_JSON_KEY")
    return result


class _PhysicalShape(NamedTuple):
    physical_class: str
    rows: int = 0
    last_sequence: int = 0
    last_record_digest: str | None = None
    diagnostic: str | None = None


def _reject_jcs_float(_raw):
    raise JcsNumberDomainError("JCS_DOMAIN_UNSUPPORTED")


def _parse_jcs_int(raw):
    value = int(raw)
    if not (SAFE_INT_MIN <= value <= SAFE_INT_MAX):
        raise JcsNumberDomainError("JCS_DOMAIN_UNSUPPORTED")
    return value


def _validate_utf8_strings(value):
    """Verify no lone UTF-16 surrogates survive JSON \\uD800-\\uDFFF decoding."""
    kind = type(value)
    if kind is str:
        if not value.isascii():
            value.encode("utf-8")
        return
    if kind is dict:
        for k, v in value.items():
            if not k.isascii():
                k.encode("utf-8")
            _validate_utf8_strings(v)
        return
    if kind is list:
        for item in value:
            _validate_utf8_strings(item)


def _classify_bytes(raw):
    """Check physical rows before the logical reader can discard information."""
    lines = raw.splitlines(keepends=True)
    chained = False
    partial = False
    fast_path = (
        CandidateStore._decode_snapshot is _DEFAULT_DECODE_SNAPSHOT
        and CandidateStore._decode_lines is _DEFAULT_DECODE_LINES
        and canonical_json is _DEFAULT_CANONICAL_JSON
    )
    try:
        if fast_path:
            records = {}
            record_sequence = 0
            record_digest = None
            surrogate_candidates = []
            for index, line in enumerate(lines):
                stripped = line.strip()
                if not stripped:
                    raise ValueError("EMPTY_PHYSICAL_ROW")
                try:
                    row = json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=_unique,
                        parse_constant=_reject_jcs_float,
                        parse_float=_reject_jcs_float,
                        parse_int=_parse_jcs_int,
                    )
                except json.JSONDecodeError:
                    if (index == len(lines) - 1 and not line.endswith(b"\n")
                            and (_CHAINED_RECORD_PREFIX.startswith(stripped)
                                 or stripped.startswith(_CHAINED_RECORD_PREFIX))):
                        partial = True
                        break
                    raise
                if not isinstance(row, dict):
                    raise ValueError("NON_OBJECT_ROW")
                if _STORE_RECORD_KEY in row:
                    metadata = row.pop(_STORE_RECORD_KEY)
                    if metadata is None or not line.endswith(b"\n"):
                        raise ValueError("UNPUBLISHED_OR_NULL_METADATA")
                    chained = True
                else:
                    metadata = None
                cid = row.get("candidate_id")
                if not isinstance(cid, str) or not cid:
                    raise CandidateStoreCorruptError("CANDIDATE_STORE_CORRUPT: missing candidate_id")
                next_sequence = record_sequence + 1
                if metadata is None:
                    if chained:
                        raise CandidateStoreCorruptError("CANDIDATE_STORE_CORRUPT: legacy after chained")
                    if cid in records:
                        raise CandidateStoreCorruptError("CANDIDATE_STORE_CORRUPT: duplicate legacy id")
                    next_digest = _legacy_record_digest(line, next_sequence, record_digest)
                else:
                    if (not isinstance(metadata, dict)
                            or set(metadata) != _STORE_RECORD_FIELDS
                            or metadata.get("version") != _STORE_RECORD_VERSION
                            or not isinstance(metadata.get("sequence"), int)
                            or isinstance(metadata.get("sequence"), bool)
                            or metadata.get("sequence") != next_sequence
                            or metadata.get("previous_record_digest") != record_digest):
                        raise CandidateStoreCorruptError("CANDIDATE_STORE_CORRUPT: invalid chained metadata")
                    next_digest = _persisted_record_digest(line, metadata.get("record_digest"))
                    if metadata.get("record_digest") != next_digest:
                        raise CandidateStoreCorruptError("CANDIDATE_STORE_CORRUPT: record digest mismatch")
                records[cid] = row
                if b"\\u" in line or b"\\U" in line:
                    surrogate_candidates.append(cid)
                record_sequence = next_sequence
                record_digest = next_digest
            if surrogate_candidates:
                try:
                    for cid in set(surrogate_candidates):
                        _validate_utf8_strings(records[cid])
                except (ValueError, UnicodeError, TypeError, RecursionError):
                    return _PhysicalShape(CORRUPT, diagnostic="JCS_DOMAIN_UNSUPPORTED")
            classification = (PARTIAL_TAIL if partial else VALID_CHAIN if chained else
                              NONCANONICAL_LEGACY if raw and not raw.endswith(b"\n") else PURE_LEGACY)
            return _PhysicalShape(classification, len(lines), record_sequence, record_digest)

        for index, line in enumerate(lines):
            if not line.strip():
                raise ValueError("EMPTY_PHYSICAL_ROW")
            try:
                row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique,
                                 parse_constant=lambda _: (_ for _ in ()).throw(
                                     JcsNumberDomainError("JCS_DOMAIN_UNSUPPORTED")))
            except json.JSONDecodeError:
                if (index == len(lines) - 1 and not line.endswith(b"\n")
                        and (_CHAINED_RECORD_PREFIX.startswith(line)
                             or line.startswith(_CHAINED_RECORD_PREFIX))):
                    partial = True
                    break
                raise
            if not isinstance(row, dict):
                raise ValueError("NON_OBJECT_ROW")
            if _STORE_RECORD_KEY in row:
                if row[_STORE_RECORD_KEY] is None or not line.endswith(b"\n"):
                    raise ValueError("UNPUBLISHED_OR_NULL_METADATA")
                chained = True
        state = CandidateStore._decode_snapshot(io.BytesIO(raw))
        if state[4] != partial:
            raise ValueError("READER_SCANNER_TAIL_MISMATCH")
        try:
            for candidate in state[0].values():
                (canonical_json(candidate) + "\n").encode("utf-8")
        except (ValueError, UnicodeError, TypeError, RecursionError):
            return _PhysicalShape(CORRUPT, diagnostic="JCS_DOMAIN_UNSUPPORTED")
        classification = (PARTIAL_TAIL if partial else VALID_CHAIN if chained else
                          NONCANONICAL_LEGACY if raw and not raw.endswith(b"\n") else PURE_LEGACY)
        return _PhysicalShape(classification, len(lines), state[1], state[2])
    except (ValueError, UnicodeError, CandidateStoreCorruptError, RecursionError) as exc:
        if isinstance(exc, (JcsNumberDomainError, UnicodeEncodeError, RecursionError)):
            return _PhysicalShape(CORRUPT, diagnostic="JCS_DOMAIN_UNSUPPORTED")
        return _PhysicalShape(CORRUPT)


def _scoped_classifier():
    # These operations run synchronously. Each worker owns its outermost scope.
    worker = local()

    @contextmanager
    def scope():
        if hasattr(worker, "shapes"):
            yield
            return
        worker.shapes = {}
        try:
            yield
        finally:
            del worker.shapes

    def classify(raw):
        digest = hashlib.sha256(raw).hexdigest()
        shapes = getattr(worker, "shapes", None)
        key = (digest, _classify_bytes, CandidateStore._decode_snapshot,
               CandidateStore._decode_lines, canonical_json)
        if shapes is not None and key in shapes:
            return digest, shapes[key]
        result = _classify_bytes(raw)
        if (shapes is not None and len(shapes) < 8
                and result.physical_class in (PURE_LEGACY, VALID_CHAIN)):
            shapes[key] = result
        return digest, result

    return scope, classify


store_observation_scope, _classify_snapshot = _scoped_classifier()


def scan_bytes(raw, *, include_position=False):
    """Return a fresh report. Only classifications of identical bytes can be reused."""
    raw = bytes(raw)
    digest, shape = _classify_snapshot(raw)
    result = {"sha256": digest, "size": len(raw), "physical_class": shape.physical_class,
              "legacy_safe": shape.physical_class == PURE_LEGACY}
    if shape.diagnostic is not None:
        result["diagnostic"] = shape.diagnostic
    if include_position:
        result.update(rows=shape.rows, last_sequence=shape.last_sequence,
                      last_record_digest=shape.last_record_digest)
    return result


def observe_store(path, *, include_position=False):
    """File identity is an operation observation, never a production binding."""
    path = Path(path)
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        raw = handle.read()
        after = os.fstat(handle.fileno())
    current = path.stat()
    identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
    if identity(before) != identity(after) or identity(after) != identity(current):
        raise ValueError("STORE_OBSERVATION_CHANGED")
    return {**scan_bytes(raw, include_position=include_position), "file_identity": [after.st_dev, after.st_ino],
            "mtime_ns": after.st_mtime_ns}


def _slim_envelope_metadata(envelope):
    if not isinstance(envelope, dict):
        return envelope
    return {k: v for k, v in envelope.items() if k != "payload"}


def _slim_report(report):
    if not isinstance(report, dict):
        return report
    compact = {
        k: v for k, v in report.items()
        if k not in ("review_packet", "normalize_params")
    }
    if isinstance(compact.get("envelope"), dict):
        compact["envelope"] = _slim_envelope_metadata(compact["envelope"])
    downstream = compact.get("downstream")
    if isinstance(downstream, dict) and isinstance(downstream.get("read_model"), dict):
        rm = downstream["read_model"]
        slim_rm = {
            k: v for k, v in rm.items()
            if k not in ("files", "blocked_entities", "shard_fingerprints")
        }
        if "blocked_entities" in rm and isinstance(rm["blocked_entities"], list):
            slim_rm["blocked_entity_count"] = len(rm["blocked_entities"])
        compact["downstream"] = {**downstream, "read_model": slim_rm}
    return compact


def compact_terminal_candidate(candidate):
    """Strip duplicated non-authoritative blobs from terminal APPROVED candidates.

    Leaves non-APPROVED records completely untouched. Preserves candidate_digest,
    review_packet_digest, review_packet.source_content_hash, canonical_refs,
    claim, intake_source, evidence, commit_report.{status,checkpoint,approval},
    and normalize_params.{authority_level,verification_status}.
    """
    if not isinstance(candidate, dict) or candidate.get("status") != "APPROVED":
        return candidate
    out = dict(candidate)
    if isinstance(out.get("prepare_report"), dict):
        out["prepare_report"] = _slim_report(out["prepare_report"])
    if isinstance(out.get("commit_report"), dict):
        out["commit_report"] = _slim_report(out["commit_report"])
    if isinstance(out.get("envelope"), dict):
        out["envelope"] = _slim_envelope_metadata(out["envelope"])
    if isinstance(out.get("normalize_params"), dict) and "claim_text" in out["normalize_params"]:
        out["normalize_params"] = {k: v for k, v in out["normalize_params"].items() if k != "claim_text"}
    if isinstance(out.get("review_packet"), dict) and "claim" in out["review_packet"]:
        out["review_packet"] = {k: v for k, v in out["review_packet"].items() if k != "claim"}
    return out


def _verify_compacted_invariants(original, compacted):
    if original.get("candidate_id") != compacted.get("candidate_id"):
        raise ValueError("COMPACT_INVARIANT_CANDIDATE_ID")
    orig_dig = candidate_digest(original)
    comp_dig = candidate_digest(compacted)
    if comp_dig != orig_dig or compacted.get("candidate_digest") != original.get("candidate_digest"):
        raise ValueError("COMPACT_INVARIANT_CANDIDATE_DIGEST")
    for field in ("status", "project_id", "room_id", "claim", "evidence",
                  "intake_source", "canonical_refs", "review_packet_digest",
                  "sensitivity", "admission", "authority_proposal"):
        if compacted.get(field) != original.get(field):
            raise ValueError(f"COMPACT_INVARIANT_{field.upper()}")
    if ((compacted.get("review_packet") or {}).get("source_content_hash")
            != (original.get("review_packet") or {}).get("source_content_hash")):
        raise ValueError("COMPACT_INVARIANT_SOURCE_CONTENT_HASH")
    for sub in ("status", "checkpoint", "approval"):
        if ((compacted.get("commit_report") or {}).get(sub)
                != (original.get("commit_report") or {}).get(sub)):
            raise ValueError(f"COMPACT_INVARIANT_COMMIT_{sub.upper()}")
    for sub in ("authority_level", "verification_status"):
        if ((compacted.get("normalize_params") or {}).get(sub)
                != (original.get("normalize_params") or {}).get(sub)):
            raise ValueError(f"COMPACT_INVARIANT_NORMALIZE_{sub.upper()}")


def compact_bytes(raw):
    """Flatten superseded rows and compact terminal APPROVED duplicates fail-closed.

    Produces a PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT payload directly compatible
    with `replace_flattened()` and verifies every digest & audit invariant before
    returning `(compacted_bytes, report)`.
    """
    raw = bytes(raw)
    scanned = scan_bytes(raw, include_position=True)
    if scanned["physical_class"] in (CORRUPT, PARTIAL_TAIL):
        raise ValueError("STORE_NOT_COMPACTABLE")
    records = CandidateStore._decode_snapshot(io.BytesIO(raw))[0]
    compacted_records = {}
    approved_compacted = 0
    for key in sorted(records):
        orig = records[key]
        comp = compact_terminal_candidate(orig)
        _verify_compacted_invariants(orig, comp)
        if orig.get("status") == "APPROVED" and comp != orig:
            approved_compacted += 1
        compacted_records[key] = comp
    payload = b"".join(
        (canonical_json(compacted_records[key]) + "\n").encode("utf-8")
        for key in sorted(compacted_records)
    )
    after_scan = scan_bytes(payload, include_position=True)
    if not after_scan["legacy_safe"]:
        raise ValueError("COMPACT_PHYSICAL_CHECK_FAILED")
    roundtrip = CandidateStore._decode_snapshot(io.BytesIO(payload))[0]
    if roundtrip != compacted_records:
        raise ValueError("COMPACT_LOGICAL_CHECK_FAILED")
    report = {
        "before_bytes": len(raw),
        "after_bytes": len(payload),
        "bytes_saved": len(raw) - len(payload),
        "reduction_pct": round((1.0 - len(payload) / max(1, len(raw))) * 100.0, 2),
        "before_rows": scanned["rows"],
        "after_rows": after_scan["rows"],
        "unique_candidates": len(compacted_records),
        "compacted_approved_count": approved_compacted,
        "before_sha256": scanned["sha256"],
        "after_sha256": after_scan["sha256"],
        "physical_class": after_scan["physical_class"],
        "legacy_safe": after_scan["legacy_safe"],
    }
    return payload, report


def flatten_bytes(raw):
    scanned = scan_bytes(raw)
    if scanned["physical_class"] in (CORRUPT, PARTIAL_TAIL):
        raise ValueError("STORE_NOT_FLATTENABLE")
    records = CandidateStore._decode_snapshot(io.BytesIO(raw))[0]
    flattened = b"".join((canonical_json(records[key]) + "\n").encode("utf-8")
                         for key in sorted(records))
    if not scan_bytes(flattened)["legacy_safe"]:
        raise ValueError("FLATTEN_PHYSICAL_CHECK_FAILED")
    if CandidateStore._decode_snapshot(io.BytesIO(flattened))[0] != records:
        raise ValueError("FLATTEN_LOGICAL_CHECK_FAILED")
    return flattened


def replacement_effect(before, expected_sha256, actual):
    if actual["sha256"] == expected_sha256 and actual["legacy_safe"]:
        if before["sha256"] == expected_sha256:
            return "EFFECT_ALREADY_SATISFIED"
        return "EXPECTED_AFTER"
    if actual == before:
        return "UNCHANGED_BEFORE"
    return "UNKNOWN_EFFECT"


def replace_flattened(path, *, before, payload, operation, retained_lock):
    """Caller owns lifecycle, operation binding and the exact store lock."""
    path = Path(path)
    expected_lock = path.parent / (".%s.lock" % path.name)
    if (not retained_lock.held
            or os.path.normcase(os.path.abspath(retained_lock.data_dir))
            != os.path.normcase(os.path.abspath(expected_lock))):
        raise ValueError("PRODUCTION_STORE_LOCK_REQUIRED")
    expected = hashlib.sha256(payload).hexdigest()
    if (operation.get("expected_after_sha256") != expected
            or operation.get("expected_physical_class") != PURE_LEGACY
            or operation.get("before") != before or not scan_bytes(payload)["legacy_safe"]):
        raise ValueError("DURABLE_OPERATION_BINDING_REQUIRED")
    if observe_store(path) != before:
        raise ValueError("STORE_OBSERVATION_CHANGED")
    fd, temporary = tempfile.mkstemp(prefix=".%s." % path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        actual = observe_store(path)
        if replacement_effect(before, expected, actual) not in ("EXPECTED_AFTER", "EFFECT_ALREADY_SATISFIED"):
            raise ValueError("REPLACE_EFFECT_UNKNOWN")
        CandidateStore(path, read_only=True).all()
        return actual
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
