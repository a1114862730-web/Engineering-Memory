"""Physical release checks and bounded replacement; no lifecycle authority."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile

from runtime.jcs import canonical_json, JcsNumberDomainError
from .candidate_store import (CandidateStore, CandidateStoreCorruptError,
                              _CHAINED_RECORD_PREFIX, _STORE_RECORD_KEY)

PURE_LEGACY = "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
NONCANONICAL_LEGACY = "LEGACY_NONCANONICAL_FINAL_ROW"
VALID_CHAIN = "V2_OR_MIXED_VALID_CHAIN"
PARTIAL_TAIL = "PARTIAL_TAIL"
CORRUPT = "CORRUPT"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def scan_bytes(raw):
    """Check physical bytes before the logical reader can discard information."""
    result = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
              "physical_class": CORRUPT, "legacy_safe": False}
    lines = raw.splitlines(keepends=True)
    chained = False
    partial = False
    try:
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
            result["diagnostic"] = "JCS_DOMAIN_UNSUPPORTED"
            return result
        classification = (PARTIAL_TAIL if partial else VALID_CHAIN if chained else
                          NONCANONICAL_LEGACY if raw and not raw.endswith(b"\n") else PURE_LEGACY)
        result.update(physical_class=classification, legacy_safe=classification == PURE_LEGACY)
    except (ValueError, UnicodeError, CandidateStoreCorruptError, RecursionError) as exc:
        if isinstance(exc, (JcsNumberDomainError, UnicodeEncodeError, RecursionError)):
            result["diagnostic"] = "JCS_DOMAIN_UNSUPPORTED"
    return result


def observe_store(path):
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
    return {**scan_bytes(raw), "file_identity": [after.st_dev, after.st_ino],
            "mtime_ns": after.st_mtime_ns}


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
