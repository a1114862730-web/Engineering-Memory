"""Rebuildable, non-canonical Goal operation event index."""
import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from ingestion.envelope import payload_to_bytes, validate_envelope
from ingestion.receipt import _envelope_dir, load_envelope
from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.writer_lock import WriterLock

from .candidate_store import CandidateStore, CandidateStoreCorruptError, _PROJECTION_CANDIDATE_FIELDS
from .paths import (CANDIDATES_FILENAME, GOAL_LEDGER_FILENAME,
                    canonical_root, run_dir)
from .receipt_schema import normalize_receipt
from .json_snapshot import detach_json_snapshot

_DEFAULT_LOAD_ENVELOPE = load_envelope
_LEDGER_RECEIPT_CACHE = {}
_LEDGER_RECEIPT_CACHE_LOCK = threading.RLock()
_LEDGER_RECEIPT_CACHE_MAX = 8192


GOAL_LEDGER_VERSION = "EMH_GOAL_LEDGER_V1"
EVENT_TYPES = frozenset({
    "RECEIPT_ACCEPTED",
    "CANDIDATE_READY",
    "CANDIDATE_APPROVED",
    "CANDIDATE_REJECTED",
    "HANDOFF_CONTINUATION",
})
PHASE_B_EMITTABLE_EVENTS = EVENT_TYPES - {"HANDOFF_CONTINUATION"}

_COMMON_FIELDS = frozenset({
    "goal_ledger_version", "event_id", "goal_id", "project_id",
    "event_type", "timestamp", "digest",
})
_REFERENCE_FIELDS = frozenset({
    "receipt_ref", "candidate_ref", "handoff_ref", "canonical_revision",
})
_ALL_FIELDS = _COMMON_FIELDS | _REFERENCE_FIELDS
_EVENT_REFERENCE_CONTRACT = {
    "RECEIPT_ACCEPTED": (frozenset({"receipt_ref"}),
                         frozenset({"receipt_ref"})),
    "CANDIDATE_READY": (frozenset({"receipt_ref", "candidate_ref"}),
                        frozenset({"receipt_ref", "candidate_ref"})),
    "CANDIDATE_APPROVED": (frozenset({"candidate_ref"}),
                           frozenset({"candidate_ref", "canonical_revision"})),
    "CANDIDATE_REJECTED": (frozenset({"candidate_ref"}),
                           frozenset({"candidate_ref"})),
    "HANDOFF_CONTINUATION": (frozenset({"receipt_ref", "handoff_ref"}),
                             frozenset({"receipt_ref", "candidate_ref",
                                        "handoff_ref"})),
}
_EVENT_ID = re.compile(r"^GLE-[A-F0-9]{32}$")
_DIGEST = re.compile(r"^[a-f0-9]{64}$")


class GoalLedgerValidationError(ValueError):
    """A ledger event violates the closed Phase B contract."""


def calculate_event_digest(event):
    """Return JCS-SHA256(event_without_digest)."""
    if not isinstance(event, dict):
        raise GoalLedgerValidationError("goal ledger event must be an object")
    preimage = dict(event)
    preimage.pop("digest", None)
    return jcs_sha256_hex(preimage)


def _event_identity(event):
    return {
        key: event[key]
        for key in ("goal_id", "project_id", "event_type", "receipt_ref",
                    "candidate_ref", "handoff_ref", "canonical_revision")
        if key in event
    }


def _new_event_id(event):
    digest = hashlib.sha256(
        canonical_json(_event_identity(event)).encode("utf-8")).hexdigest()
    return "GLE-" + digest[:32].upper()


def _validate_timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise GoalLedgerValidationError("timestamp must be UTC ISO-8601 text")
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise GoalLedgerValidationError(
            "timestamp must be UTC ISO-8601 text") from exc


def validate_event(event):
    """Validate an event and return a detached JSON-compatible copy."""
    if not isinstance(event, dict):
        raise GoalLedgerValidationError("goal ledger event must be an object")
    unknown = set(event) - _ALL_FIELDS
    missing = _COMMON_FIELDS - set(event)
    if unknown:
        raise GoalLedgerValidationError(
            "unsupported goal ledger fields: %s" % sorted(unknown))
    if missing:
        raise GoalLedgerValidationError(
            "missing goal ledger fields: %s" % sorted(missing))
    if event.get("goal_ledger_version") != GOAL_LEDGER_VERSION:
        raise GoalLedgerValidationError("unsupported goal ledger version")
    event_type = event.get("event_type")
    if event_type not in EVENT_TYPES:
        raise GoalLedgerValidationError("unsupported goal ledger event type")
    if not isinstance(event.get("event_id"), str) or not _EVENT_ID.fullmatch(
            event["event_id"]):
        raise GoalLedgerValidationError("invalid goal ledger event_id")
    if not isinstance(event.get("goal_id"), str) or not event["goal_id"].strip():
        raise GoalLedgerValidationError("goal_id must be non-empty text")
    project_id = event.get("project_id")
    if (not isinstance(project_id, str) or not project_id.startswith("project:")
            or project_id == "project:"):
        raise GoalLedgerValidationError("project_id must be project:<name>")
    _validate_timestamp(event.get("timestamp"))

    present_refs = set(event) & _REFERENCE_FIELDS
    required_refs, allowed_refs = _EVENT_REFERENCE_CONTRACT[event_type]
    if not required_refs.issubset(present_refs):
        raise GoalLedgerValidationError(
            "%s missing required references" % event_type)
    if not present_refs.issubset(allowed_refs):
        raise GoalLedgerValidationError(
            "%s contains inapplicable references" % event_type)
    prefixes = {
        "receipt_ref": "receipt:EFR-",
        "candidate_ref": "candidate:CAND-",
        "handoff_ref": "handoff:HOF-",
        "canonical_revision": "journal:",
    }
    for field in present_refs:
        value = event[field]
        if not isinstance(value, str) or not value.startswith(prefixes[field]):
            raise GoalLedgerValidationError("invalid %s" % field)

    digest = event.get("digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise GoalLedgerValidationError("invalid goal ledger digest")
    if digest != calculate_event_digest(event):
        raise GoalLedgerValidationError("goal ledger digest mismatch")
    return json.loads(canonical_json(event))


_GOAL_LEDGER_CACHE_LOCK = threading.RLock()
_GOAL_LEDGER_CACHE_MAX = 8
# abs_path -> {"identity": (dev, ino), "prefix_len": int, "prefix_sha256": str,
#              "line_count": int, "ends_newline": bool, "rows": tuple[dict, ...]}
_GOAL_LEDGER_PREFIX_CACHE = {}


def _goal_ledger_detach(rows):
    return [dict(row) for row in rows]


class GoalLedgerStore:
    """Append-only Goal ledger with deterministic idempotency and rebuild."""

    def __init__(self, run_dir_path=None, canonical_root_dir=None, path=None,
                 candidates_path=None, lock_root=None):
        runtime = Path(run_dir_path or run_dir())
        self.path = Path(path) if path is not None else runtime / GOAL_LEDGER_FILENAME
        self.candidates_path = (Path(candidates_path) if candidates_path is not None
                                else runtime / CANDIDATES_FILENAME)
        self.canonical_root = Path(canonical_root_dir or canonical_root())
        lock_path = (Path(lock_root) if lock_root is not None else
                     self.path.parent / (".%s.lock" % self.path.name))
        self._lock = WriterLock(str(lock_path))

    @staticmethod
    def validate_event(event):
        return validate_event(event)

    @staticmethod
    def calculate_digest(event):
        return calculate_event_digest(event)

    def append_event(self, event):
        """Validate and append one event; a deterministic replay is a no-op."""
        event = validate_event(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock.acquire("goal-ledger-%d" % os.getpid())
        try:
            existing = self._read_unlocked()
            for row in existing:
                if row["event_id"] != event["event_id"]:
                    continue
                if row != event:
                    raise GoalLedgerValidationError(
                        "goal ledger event_id conflict")
                return row
            with self.path.open("ab") as handle:
                handle.write((canonical_json(event) + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            return event
        finally:
            self._lock.release()

    def emit(self, event_type, *, candidate, receipt=None,
             canonical_revision=None):
        """Single Phase B emitter; unresolved receipt-to-goal chains write nothing."""
        if event_type not in PHASE_B_EMITTABLE_EVENTS:
            raise GoalLedgerValidationError(
                "event type is not emittable in Phase B")
        resolved_receipt = self._resolve_receipt(candidate, receipt=receipt)
        if resolved_receipt is None:
            return None
        event = self._build_event(
            event_type, candidate, resolved_receipt,
            canonical_revision=canonical_revision)
        return self.append_event(event)

    def iter_events(self):
        """Iterate validated events; any invalid line fails closed."""
        self._lock.acquire("goal-ledger-read-%d" % os.getpid())
        try:
            rows = self._read_unlocked()
        finally:
            self._lock.release()
        return iter(rows)

    @staticmethod
    def _slim_candidate_for_forest(candidate):
        slim = {
            key: detach_json_snapshot(candidate[key])
            for key in _PROJECTION_CANDIDATE_FIELDS
            if key in candidate
        }
        cr = candidate.get("commit_report")
        if isinstance(cr, dict) and "approval" in cr:
            slim["commit_report"] = {
                "approval": detach_json_snapshot(cr["approval"]),
            }
        return slim

    def projection_inputs(self, project_id=None):
        """Return detached event/source records for read-only Goal projection.

        Receipt bytes remain the structural authority.  A direct Candidate with
        no resolvable EFR Receipt is intentionally absent from the structural
        record set.
        """
        candidates = self._load_candidates(self.candidates_path)
        candidate_refs = {}
        candidate_receipts = {}
        receipts = {}
        for candidate_id, candidate in candidates.items():
            if project_id is not None and candidate.get("project_id") != project_id:
                continue
            candidate_refs["candidate:%s" % candidate_id] = candidate
            receipt = self._resolve_receipt(candidate)
            if receipt is None:
                continue
            candidate_receipts[candidate_id] = receipt
            receipts["receipt:%s" % receipt["receipt_id"]] = receipt

        records = []
        for event in self.iter_events():
            if project_id is not None and event["project_id"] != project_id:
                continue
            candidate = candidate_refs.get(event.get("candidate_ref"))
            receipt = receipts.get(event.get("receipt_ref"))
            if receipt is None and candidate is not None:
                receipt = candidate_receipts.get(candidate.get("candidate_id"))
            records.append({
                "event": event,
                "candidate": candidate,
                "receipt": receipt,
            })
        return detach_json_snapshot(records)

    def projection_inputs_for_forest(self, project_id=None):
        """Return lightweight detached records for GoalTreeProjection._forest().

        Skips copying large envelope/prepare_report/commit_report blobs that
        GoalTreeProjection never reads while preserving every structural field.
        """
        candidates = self._load_candidates(self.candidates_path)
        candidate_refs = {}
        candidate_receipts = {}
        receipts = {}
        for candidate_id, candidate in candidates.items():
            if project_id is not None and candidate.get("project_id") != project_id:
                continue
            slim = self._slim_candidate_for_forest(candidate)
            candidate_refs["candidate:%s" % candidate_id] = slim
            receipt = self._resolve_receipt(candidate)
            if receipt is None:
                continue
            candidate_receipts[candidate_id] = receipt
            receipts["receipt:%s" % receipt["receipt_id"]] = receipt

        records = []
        for event in self.iter_events():
            if project_id is not None and event["project_id"] != project_id:
                continue
            candidate = candidate_refs.get(event.get("candidate_ref"))
            receipt = receipts.get(event.get("receipt_ref"))
            if receipt is None and candidate is not None:
                receipt = candidate_receipts.get(candidate.get("candidate_id"))
            records.append({
                "event": event,
                "candidate": candidate,
                "receipt": receipt,
            })
        return records

    def receipt_inputs(self, project_id=None):
        """Read verified Receipt/Candidate bindings without Goal membership.

        Exact identity lookup uses persisted envelopes, not Goal events. Keep
        the Goal-only filter on the existing projection and ledger paths.
        """
        records = []
        candidates = self._load_candidates(self.candidates_path)
        for candidate_id in sorted(candidates):
            candidate = candidates[candidate_id]
            if (project_id is not None
                    and candidate.get("project_id") != project_id):
                continue
            receipt = self._resolve_receipt(candidate, require_goal=False)
            if receipt is not None:
                records.append({"receipt": receipt, "candidate": candidate})
        return detach_json_snapshot(records)

    def rebuild(self, *, candidates_path=None, canonical_root_dir=None):
        """Rebuild from candidates + receipt envelopes + canonical readonly input."""
        source_path = Path(candidates_path or self.candidates_path)
        canonical_dir = Path(canonical_root_dir or self.canonical_root)
        candidates = self._load_candidates(source_path)
        rebuilt = {}
        canonical_checked = False
        for candidate_id in sorted(candidates):
            candidate = candidates[candidate_id]
            receipt = self._resolve_receipt(
                candidate, canonical_root_dir=canonical_dir)
            if receipt is None:
                continue
            event_types = ["RECEIPT_ACCEPTED"]
            if (candidate.get("status") in (
                    "READY_FOR_REVIEW", "APPROVED", "REJECTED")
                    and candidate.get("prepared_at")
                    and candidate.get("review_packet_digest")):
                event_types.append("CANDIDATE_READY")
            if candidate.get("status") == "APPROVED":
                if not canonical_checked:
                    self._read_canonical(canonical_dir)
                    canonical_checked = True
                event_types.append("CANDIDATE_APPROVED")
            elif candidate.get("status") == "REJECTED":
                event_types.append("CANDIDATE_REJECTED")
            for event_type in event_types:
                event = self._build_event(event_type, candidate, receipt)
                rebuilt[event["event_id"]] = event
        rows = sorted(rebuilt.values(), key=lambda row: (
            row["timestamp"], row["event_id"]))
        self._replace(rows)
        return rows

    def _read_unlocked(self):
        if not self.path.is_file():
            return []
        cache_key = os.path.abspath(str(self.path))
        with self.path.open("rb") as handle:
            st = os.fstat(handle.fileno())
            identity = (st.st_dev, st.st_ino)
            with _GOAL_LEDGER_CACHE_LOCK:
                cached = _GOAL_LEDGER_PREFIX_CACHE.get(cache_key)
            if (cached is not None
                    and cached["identity"] == identity
                    and st.st_size >= cached["prefix_len"]
                    and (st.st_size == cached["prefix_len"] or cached["ends_newline"])):
                prefix_len = cached["prefix_len"]
                prefix_bytes = handle.read(prefix_len)
                if (len(prefix_bytes) == prefix_len
                        and hashlib.sha256(prefix_bytes).hexdigest() == cached["prefix_sha256"]):
                    if st.st_size == prefix_len:
                        return _goal_ledger_detach(cached["rows"])
                    tail_bytes = handle.read()
                    if tail_bytes:
                        rows = list(cached["rows"])
                        line_number = cached["line_count"]
                        for raw_line in tail_bytes.splitlines():
                            line_number += 1
                            if not raw_line.strip():
                                continue
                            try:
                                row = json.loads(raw_line.decode("utf-8"))
                            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                                raise GoalLedgerValidationError(
                                    "invalid goal ledger JSON at line %d" % line_number) from exc
                            rows.append(validate_event(row))
                        full_sha = hashlib.sha256(prefix_bytes + tail_bytes).hexdigest()
                        entry = {
                            "identity": identity,
                            "prefix_len": prefix_len + len(tail_bytes),
                            "prefix_sha256": full_sha,
                            "line_count": line_number,
                            "ends_newline": tail_bytes.endswith(b"\n"),
                            "rows": tuple(rows),
                        }
                        with _GOAL_LEDGER_CACHE_LOCK:
                            if cache_key not in _GOAL_LEDGER_PREFIX_CACHE and len(_GOAL_LEDGER_PREFIX_CACHE) >= _GOAL_LEDGER_CACHE_MAX:
                                _GOAL_LEDGER_PREFIX_CACHE.pop(next(iter(_GOAL_LEDGER_PREFIX_CACHE)))
                            _GOAL_LEDGER_PREFIX_CACHE[cache_key] = entry
                        return _goal_ledger_detach(rows)
                    return _goal_ledger_detach(cached["rows"])
            handle.seek(0)
            raw_all = handle.read()
        rows = []
        line_number = 0
        for raw_line in raw_all.splitlines():
            line_number += 1
            if not raw_line.strip():
                continue
            try:
                row = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GoalLedgerValidationError(
                    "invalid goal ledger JSON at line %d" % line_number) from exc
            rows.append(validate_event(row))
        if raw_all:
            entry = {
                "identity": identity,
                "prefix_len": len(raw_all),
                "prefix_sha256": hashlib.sha256(raw_all).hexdigest(),
                "line_count": line_number,
                "ends_newline": raw_all.endswith(b"\n"),
                "rows": tuple(rows),
            }
            with _GOAL_LEDGER_CACHE_LOCK:
                if cache_key not in _GOAL_LEDGER_PREFIX_CACHE and len(_GOAL_LEDGER_PREFIX_CACHE) >= _GOAL_LEDGER_CACHE_MAX:
                    _GOAL_LEDGER_PREFIX_CACHE.pop(next(iter(_GOAL_LEDGER_PREFIX_CACHE)))
                _GOAL_LEDGER_PREFIX_CACHE[cache_key] = entry
        return _goal_ledger_detach(rows)

    @staticmethod
    def _load_candidates(path):
        if not path.is_file():
            return {}
        try:
            return CandidateStore(path, read_only=True)._read_snapshot()
        except CandidateStoreCorruptError:
            pass
        candidates = {}
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    candidate = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise GoalLedgerValidationError(
                        "invalid candidates JSON at line %d" % line_number) from exc
                candidate_id = candidate.get("candidate_id")
                if not isinstance(candidate_id, str) or not candidate_id:
                    raise GoalLedgerValidationError(
                        "candidate_id missing at line %d" % line_number)
                candidates[candidate_id] = candidate
        return candidates

    def _resolve_receipt(self, candidate, *, receipt=None,
                         canonical_root_dir=None, require_goal=True):
        if not isinstance(candidate, dict):
            raise GoalLedgerValidationError("candidate must be an object")
        fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
        report_id = fetch.get("report_id")
        if (not isinstance(report_id, str)
                or not report_id.startswith("EFR-")):
            return None
        if receipt is None:
            ingestion_id = fetch.get("ingestion_id")
            if not isinstance(ingestion_id, str) or not ingestion_id:
                return None
            root = Path(canonical_root_dir or self.canonical_root) / "ingestion"
            stat_key = None
            if load_envelope is _DEFAULT_LOAD_ENVELOPE:
                env_path = os.path.join(_envelope_dir(str(root)), ingestion_id + ".json")
                try:
                    st = os.stat(env_path)
                    stat_key = (env_path, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                except OSError:
                    return None
                with _LEDGER_RECEIPT_CACHE_LOCK:
                    cached = _LEDGER_RECEIPT_CACHE.get(stat_key)
                if cached is not None:
                    cached_rid, cached_pid, cached_goal_id, cached_receipt = cached
                    if (cached_rid != report_id
                            or cached_pid != candidate.get("project_id")):
                        return None
                    if require_goal and (not isinstance(cached_goal_id, str)
                                         or not cached_goal_id.strip()):
                        return None
                    return detach_json_snapshot(cached_receipt)
            envelope = load_envelope(str(root), ingestion_id)
            if envelope is None:
                return None
            validate_envelope(envelope)
            try:
                raw_receipt = json.loads(
                    payload_to_bytes(envelope["payload"]).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GoalLedgerValidationError(
                    "receipt envelope payload is not valid receipt JSON") from exc
            receipt, _digest = normalize_receipt(raw_receipt)
            if stat_key is not None:
                entry = (
                    receipt.get("receipt_id"),
                    receipt.get("project_id"),
                    receipt.get("goal_id"),
                    detach_json_snapshot(receipt),
                )
                with _LEDGER_RECEIPT_CACHE_LOCK:
                    if len(_LEDGER_RECEIPT_CACHE) >= _LEDGER_RECEIPT_CACHE_MAX:
                        _LEDGER_RECEIPT_CACHE.pop(next(iter(_LEDGER_RECEIPT_CACHE)))
                    _LEDGER_RECEIPT_CACHE[stat_key] = entry
        else:
            receipt, _digest = normalize_receipt(receipt)
        if receipt.get("receipt_id") != report_id:
            return None
        if receipt.get("project_id") != candidate.get("project_id"):
            return None
        goal_id = receipt.get("goal_id")
        if require_goal and (not isinstance(goal_id, str) or not goal_id.strip()):
            return None
        return receipt

    @staticmethod
    def _build_event(event_type, candidate, receipt, canonical_revision=None):
        status = candidate.get("status")
        if event_type == "CANDIDATE_READY":
            if (status not in ("READY_FOR_REVIEW", "APPROVED", "REJECTED")
                    or not candidate.get("prepared_at")):
                raise GoalLedgerValidationError("candidate is not review-ready")
            timestamp = candidate["prepared_at"]
        elif event_type == "CANDIDATE_APPROVED":
            if status != "APPROVED" or not candidate.get("approved_at"):
                raise GoalLedgerValidationError("candidate is not approved")
            timestamp = candidate["approved_at"]
        elif event_type == "CANDIDATE_REJECTED":
            if status != "REJECTED" or not candidate.get("rejected_at"):
                raise GoalLedgerValidationError("candidate is not rejected")
            timestamp = candidate["rejected_at"]
        else:
            timestamp = candidate.get("created_at")
        if not timestamp:
            raise GoalLedgerValidationError("candidate lifecycle timestamp missing")

        event = {
            "goal_ledger_version": GOAL_LEDGER_VERSION,
            "goal_id": receipt["goal_id"],
            "project_id": receipt["project_id"],
            "event_type": event_type,
            "timestamp": timestamp,
        }
        receipt_ref = "receipt:%s" % receipt["receipt_id"]
        candidate_ref = "candidate:%s" % candidate["candidate_id"]
        if event_type == "RECEIPT_ACCEPTED":
            event["receipt_ref"] = receipt_ref
        elif event_type == "CANDIDATE_READY":
            event["receipt_ref"] = receipt_ref
            event["candidate_ref"] = candidate_ref
        elif event_type == "CANDIDATE_APPROVED":
            event["candidate_ref"] = candidate_ref
            revision = (canonical_revision
                        or (candidate.get("canonical_refs") or {}).get(
                            "canonical_revision"))
            if not revision:
                raise GoalLedgerValidationError(
                    "approved candidate canonical_revision missing")
            event["canonical_revision"] = revision
        elif event_type == "CANDIDATE_REJECTED":
            event["candidate_ref"] = candidate_ref
        event["event_id"] = _new_event_id(event)
        event["digest"] = calculate_event_digest(event)
        return validate_event(event)

    @staticmethod
    def _read_canonical(canonical_dir):
        # This is deliberately read-only: rebuild never appends or checkpoints.
        from .canonical import CanonicalSession
        with CanonicalSession(str(canonical_dir)) as canonical:
            return canonical.canonical_revision()

    def _replace(self, rows):
        for row in rows:
            validate_event(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(canonical_json(row) + "\n" for row in rows)
        self._lock.acquire("goal-ledger-rebuild-%d" % os.getpid())
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".%s." % self.path.name,
                suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
            self._lock.release()


def rebuild_goal_ledger(*, candidates_path=None, canonical_root_dir=None,
                        ledger_path=None, run_dir_path=None):
    """Public atomic rebuild entry point."""
    store = GoalLedgerStore(
        run_dir_path=run_dir_path,
        canonical_root_dir=canonical_root_dir,
        path=ledger_path)
    return store.rebuild(
        candidates_path=candidates_path,
        canonical_root_dir=canonical_root_dir)
