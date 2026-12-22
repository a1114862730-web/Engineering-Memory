"""Producer operation identity; SQLite durability plus non-expiring OS ownership.

Converges the candidates' early Producer boundary and explicit-key ledger.
The OS lock spans every side effect. No lease, timeout takeover or second writer.
Ledger rows remember exact compiled bytes, not Canonical authority. Recovery
requires the existing ingestion report AND a verified checkpoint/Journal.
"""
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from contextvars import ContextVar

from runtime.jcs import canonical_json
from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from ingestion.receipt import load_receipt, load_envelope, ReceiptError
from ingestion.envelope import validate_envelope, payload_to_bytes, EnvelopeError
from ingestion.ids import ING_ID_RE
from ingestion.sensitivity import classify_structured_source, SECRET_BLOCKED
from .canonical import CanonicalSession
from .receipt_schema import normalize_receipt, ReceiptValidationError
from .installation import first_write_request_gate, InstallationError
from .goal_ledger import GoalLedgerValidationError
from .candidate_store import CandidateStoreCorruptError


VERSION = "EMH_PRODUCER_OPERATION_V1"
EXTENSION = "producer_operation"
_AUTHORIZED_RECEIPT = ContextVar('authorized_producer_receipt', default=None)

def operation_is_internal(receipt):
    return _AUTHORIZED_RECEIPT.get() == _digest(receipt)



class SubmissionIdentityError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def normalize_submission_key(key):
    if (not isinstance(key, str) or not re.fullmatch(
            r"[A-Za-z0-9]+(?:[._:-][A-Za-z0-9]+)*", key)
            or not 8 <= len(key) <= 128
            or re.match(r"(?i)sk-", key)):
        raise SubmissionIdentityError("INVALID_SUBMISSION_KEY")
    return key


def _digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _encode_outcome(value):
    # Operational response telemetry can contain finite fractional timings.
    # It is not a Canonical JCS payload or an identity preimage.
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _bind_compiled_input(source, compiled):
    """Operational bytes cannot replace the caller's accepted semantic input."""
    compiled, _digest_unused = normalize_receipt(compiled)
    expected = dict(compiled)
    for field in ("project_id", "goal_id", "task_id", "receipt_type", "outcome",
                  "facts", "decisions", "friction", "verification", "unresolved",
                  "next_actions", "constraints", "evidence"):
        expected[field] = source[field]
    expected["actor"] = source["executor"]["actor"]
    expected["actor_role"] = source["executor"]["actor_role"]
    expected["baseline"] = {"revision": compiled["baseline"]["revision"],
                            "starting_state": source.get("baseline_starting_state", {})}
    expected["extensions"] = dict(source.get("extensions") or {})
    expected["extensions"][EXTENSION] = compiled.get("extensions", {}).get(EXTENSION)
    expected.pop("receipt_id", None)
    expected, _digest_unused = normalize_receipt(expected)
    if canonical_json(expected) != canonical_json(compiled):
        raise SubmissionIdentityError("SUBMISSION_LEDGER_BINDING_INVALID")
    return compiled


def _failure(code, *, unknown=False):
    return {"transport_status": "OK", "ingestion_status": "CONFLICT",
            "reason_code": code, "candidate_created": False,
            "canonical_effect": "UNKNOWN_REQUIRES_RECONCILIATION" if unknown else "NONE"}


class OperationLedger:
    """One database, with initialization witness; never recreate a lost ledger."""
    def __init__(self, root, *, before_initialize=None):
        self.root = Path(root)
        self.path = self.root / "producer-operations.sqlite3"
        self.witness = self.root / "producer-operations.initialized"
        self.before_initialize = before_initialize

    def open(self):
        self.root.mkdir(parents=True, exist_ok=True)
        setup = WriterLock(str(self.root / "producer-operation-locks" / "initialize"))
        try:
            setup.acquire()
            existed = self.path.exists()
            witnessed = self.witness.exists()
            if (witnessed and (not self.witness.is_file()
                    or self.witness.read_bytes() != VERSION.encode("ascii")
                    or not existed or self.path.stat().st_size == 0)
                    or existed and not witnessed):
                raise SubmissionIdentityError("SUBMISSION_LEDGER_UNAVAILABLE")
            if not existed and self.before_initialize is not None:
                self.before_initialize()
            conn = sqlite3.connect(str(self.path), timeout=2, isolation_level=None)
            try:
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("PRAGMA journal_mode=WAL")
                if existed:
                    if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise SubmissionIdentityError("SUBMISSION_LEDGER_UNAVAILABLE")
                    conn.execute("SELECT identity, payload, receipt, selected_root, outcome FROM operations LIMIT 0")
                else:
                    conn.execute("CREATE TABLE operations (identity TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT NOT NULL, selected_root TEXT, outcome TEXT)")
                # A marker is only an initialization witness, never replay evidence.
                if not witnessed:
                    import os
                    with self.witness.open("x", encoding="ascii") as handle:
                        handle.write(VERSION)
                        handle.flush()
                        os.fsync(handle.fileno())
                return conn
            except BaseException:
                conn.close()
                raise
        finally:
            if setup.held:
                setup.release()


def _ingestion_id(candidate):
    value = ((candidate.get('intake_source') or {}).get('fetch') or {}).get('ingestion_id')
    if not isinstance(value, str) or not ING_ID_RE.fullmatch(value):
        raise SubmissionIdentityError('SUBMISSION_RECOVERY_BINDING_INVALID')
    return value


def _bound_commit_evidence(report, ingestion_id):
    """Committed evidence may be consumed only in the shape it was written.

    Recovery evidence is the only authority that can return an existing effect
    without a new business operation, so its own identity and every field read
    below are validated explicitly. Unusable evidence returns None and reaches
    the existing structured-unknown path; this is a shape/binding check, not a
    broad exception catch, and it never invents a second success authority.
    """
    if not isinstance(report, dict):
        return None
    if report.get("status") != "COMMITTED_CHECKPOINTED":
        return None
    if report.get("ingestion_id") != ingestion_id:
        return None
    checkpoint = report.get("checkpoint")
    if not isinstance(checkpoint, dict):
        return None
    if not isinstance(checkpoint.get("checkpoint_id"), str) or not checkpoint["checkpoint_id"]:
        return None
    if (not isinstance(checkpoint.get("canonical_revision"), str)
            or not checkpoint["canonical_revision"]):
        return None
    candidates = report.get("candidates")
    if not isinstance(candidates, list):
        return None
    expected = set()
    for item in candidates:
        if not isinstance(item, dict):
            return None
        entity_id = item.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id:
            return None
        expected.add(entity_id)
    if not expected:
        return None
    return checkpoint, expected


def _verified_operation_bindings():
    """Cache only the lookup hint from successfully normalized exact payloads.

    The Candidate snapshot and envelope are verified on every scan. A positive
    match still goes through the original receipt, journal and checkpoint proof.
    No candidate, outcome or reference to mutable receipt data enters the cache.
    """
    from collections import OrderedDict
    from threading import Lock
    from . import readiness_validation
    capacity = 2048
    cache = OrderedDict()
    mutex = Lock()
    current = None

    def rules():
        return (normalize_receipt, getattr(normalize_receipt, "__code__", None),
                EXTENSION, readiness_validation._dependencies())

    def scan():
        nonlocal current
        initial = rules()
        with mutex:
            if current is None or current[0] != initial:
                cache.clear()
                current = (initial, object())
            epoch = current[1]
        pending = {}

        def lookup(raw):
            key = (len(raw), hashlib.sha256(raw).digest())
            with mutex:
                found = cache.get(key) if current[1] is epoch else None
                if found is not None:
                    cache.move_to_end(key)
                    return found
            receipt, _ = normalize_receipt(json.loads(raw.decode("utf-8")))
            operation = (receipt.get("extensions") or {}).get(EXTENSION) or {}
            identity = operation.get("identity")
            # Only scalar identity can match a valid requested digest.
            hint = bool(operation), identity if type(identity) is str else None
            if len(pending) < capacity:
                pending[key] = hint
            return hint

        def finish():
            if rules() != initial:
                raise SubmissionIdentityError("SUBMISSION_RECOVERY_BINDING_INVALID")
            with mutex:
                if current[1] is epoch:
                    cache.update(pending)
                    while len(cache) > capacity:
                        cache.popitem(last=False)
        return lookup, finish
    return scan


_operation_binding_scan = _verified_operation_bindings()


def _recover(gateway, identity, fingerprint, *, initializing=False, read_pinned=None):
    matches = []
    # Decode one verified Candidate snapshot. Do not normalize and deep-copy
    # every historical full Receipt just to search a tiny operation binding.
    # This freshly decoded map is private to this call, never a mutable cache.
    store = gateway.read_candidate_store()
    candidates = (store._read_snapshot() if read_pinned is None else
                  read_pinned(store, identity, fingerprint))
    lookup_binding, finish_scan = _operation_binding_scan()
    for candidate in candidates.values():
        fetch = (candidate.get('intake_source') or {}).get('fetch') or {}
        if not str(fetch.get('report_id', '')).startswith('EFR-'):
            continue
        envelope = candidate.get('envelope')
        if envelope is None and fetch.get('ingestion_id'):
            envelope = load_envelope(str(Path(gateway.data_dir) / 'ingestion'), _ingestion_id(candidate))
        if envelope is None:
            continue
        validate_envelope(envelope)
        present, candidate_identity = lookup_binding(payload_to_bytes(envelope['payload']))
        if initializing and present:
            # Existing effect evidence forbids silently replacing a lost ledger,
            # even when the new request carries a different operation identity.
            raise SubmissionIdentityError('SUBMISSION_LEDGER_UNAVAILABLE')
        if candidate_identity == identity:
            _ingestion_id(candidate)
            found = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
            if found is None:
                raise SubmissionIdentityError('SUBMISSION_RECOVERY_BINDING_INVALID')
            binding = (found.get('extensions') or {}).get(EXTENSION) or {}
            if binding.get('identity') != identity:
                raise SubmissionIdentityError('SUBMISSION_RECOVERY_BINDING_INVALID')
            if binding.get('version') != VERSION:
                raise SubmissionIdentityError('SUBMISSION_RECOVERY_BINDING_INVALID')
            if binding.get('payload') != fingerprint:
                raise SubmissionIdentityError('IDEMPOTENCY_KEY_PAYLOAD_MISMATCH')
            matches.append({'receipt': found, 'candidate': candidate})
    finish_scan()
    if len(matches) > 1:
        raise SubmissionIdentityError("SUBMISSION_RECOVERY_AMBIGUOUS")
    return matches[0] if matches else None


def _proof(gateway, receipt, candidate, *, result_query=False):
    # A ledger row is only a locator. Bind it to the validated original envelope
    # before consulting commit evidence; prepared bytes alone are not a commit.
    ingestion_id = _ingestion_id(candidate)
    actual = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
    if actual is None or canonical_json(actual) != canonical_json(receipt):
        return None
    report = load_receipt(str(Path(gateway.data_dir) / "ingestion"), ingestion_id) if ingestion_id else None
    evidence = _bound_commit_evidence(report, ingestion_id)
    if evidence is None:
        return None
    checkpoint, expected = evidence
    with CanonicalSession(gateway.data_dir) as canon:
        room = canon.active_project_room(receipt['project_id'])
        if room is None or room['room_id'] != candidate['room_id']:
            return None
        bound = next((cp for cp in canon.engine.checkpoints.all_checkpoints
                      if cp["checkpoint_id"] == checkpoint.get("checkpoint_id")
                      and "journal:" + cp["checkpoint_digest"] == checkpoint.get("canonical_revision")), None)
        if bound is None:
            return None
        events = [ev for ev in canon.engine.journal.events_for_actor(
            "ingestion:" + ingestion_id, bound["last_event_sequence"])
            if ev["event_type"] == "ENTITY_CREATED"]
        if {ev["payload"]["entity_id"] for ev in events} != expected:
            return None
    _normalized, digest = normalize_receipt(receipt)
    # Result queries use only the pure formatter, never initialize the writer.
    if result_query:
        from .receipt_gateway import ReceiptGateway
        format_result = ReceiptGateway._base
    else:
        format_result = gateway.receipts._base
    result = format_result(
        receipt=receipt, digest=digest, project={"project_id": receipt["project_id"]},
        room={"room_id": candidate["room_id"]}, candidate=candidate,
        canonical_revision=checkpoint["canonical_revision"], transport_status="OK",
        ingestion_status="ACCEPTED", reason_code=("COMMITTED_RESULT_CONFIRMED" if result_query else "IDEMPOTENT_REPLAY"),
        idempotent_replay=not result_query, canonical_effect="EXISTING_CANONICAL")
    result['candidate_created'] = False
    return result


def submit_keyed(gateway, source, *, transport, transport_actor, compiler):
    """Recheck access before lookup; hold native ownership through durable ACK."""
    from .receipt_gateway import ExecutorIdentityError

    lock = None
    try:
        key = normalize_submission_key(source["submission_key"])
        if transport != "MCP" or not transport_actor:
            raise SubmissionIdentityError("SUBMISSION_KEY_REQUIRES_AUTHENTICATED_MCP")
        compiler._parse(source)
        if EXTENSION in (source.get("extensions") or {}):
            raise SubmissionIdentityError("PRODUCER_OPERATION_MACHINE_OWNED")
        gateway.receipts._validate_transport_actor(transport_actor, transport)
        gateway.receipts._validate_registered_actor({"actor": source["executor"]["actor"]})
        if not gateway.actor_project_bindings.check(transport_actor, source["project_id"]):
            raise SubmissionIdentityError("ACTOR_NOT_BOUND")
        policy = gateway.receipts._bind_policy_actor(
            gateway.policy.evaluate("receipt.submit", scope={"authority_scope": "ROOM"}), transport_actor)
        if policy["decision"] != "ALLOW":
            raise SubmissionIdentityError("POLICY_" + policy["decision"])
        fingerprint = _digest({k: v for k, v in source.items() if k != "submission_key"})
        identity = _digest([VERSION, transport_actor, source["project_id"], key])
        first_write_request_gate(gateway.candidate_store_path)
        root = gateway.candidate_store_path.parent
        lock = WriterLock(str(root / "producer-operation-locks" / identity))
        lock.acquire()
    except WriterAlreadyActiveError:
        return _failure("SUBMISSION_IN_PROGRESS", unknown=True)
    except ExecutorIdentityError as exc:
        return {**_failure(exc.code), "diagnostic": exc.diagnostic("executor.actor")}
    except (SubmissionIdentityError, ReceiptValidationError, InstallationError) as exc:
        return _failure(exc.code)
    except BaseException:
        # acquire() can obtain the OS lock before diagnostic metadata fails.
        # Validation/constructor failures have no resource to release.
        if lock is not None and lock.held:
            lock.release()
        raise
    conn = None
    try:
        def recover(*, initializing=False):
            return _recover(gateway, identity, fingerprint, initializing=initializing,
                            read_pinned=gateway.receipts._recovery_records)
        ledger = OperationLedger(root, before_initialize=lambda: recover(initializing=True))
        try:
            conn = ledger.open()
        except (sqlite3.Error, OSError, SubmissionIdentityError):
            recovered = recover()
            if recovered:
                proven = _proof(gateway, recovered["receipt"], recovered["candidate"])
                if proven:
                    proven["warnings"].append("Operational ledger unavailable; replay reconstructed from committed evidence.")
                    return gateway.receipts._stamp_identity(proven, recovered["receipt"], transport_actor, transport, policy)
            return _failure("SUBMISSION_LEDGER_UNAVAILABLE", unknown=True)
        row = conn.execute("SELECT payload,receipt,selected_root,outcome FROM operations WHERE identity=?", (identity,)).fetchone()
        if row is not None and row[0] != fingerprint:
            return _failure("IDEMPOTENCY_KEY_PAYLOAD_MISMATCH")
        prior = None
        if row is not None:
            compiled = _bind_compiled_input(source, json.loads(row[1]))
            selected_root = row[2]
            binding = (compiled.get('extensions') or {}).get(EXTENSION)
            if (binding != {'version': VERSION, 'identity': identity, 'payload': fingerprint}
                    or compiled.get('project_id') != source['project_id'].strip()
                    or compiled.get('actor') != source['executor']['actor'].strip()
                    or compiled.get('actor_role') != source['executor']['actor_role'].strip().upper()):
                return _failure('SUBMISSION_LEDGER_BINDING_INVALID', unknown=True)
            normalize_receipt(compiled)
            if row[3]:
                prior = json.loads(row[3])
                if not isinstance(prior, dict):
                    return _failure('SUBMISSION_RECOVERY_EVIDENCE_INVALID', unknown=True)
                candidate_id = prior.get("candidate_id")
                candidate = gateway.read_candidate_store().get(candidate_id) if candidate_id else None
                if candidate:
                    proven = _proof(gateway, compiled, candidate)
                    if proven:
                        proven["candidate_created"] = False
                        return gateway.receipts._stamp_identity(proven, compiled, transport_actor, transport, policy)

        recovered = recover()
        if recovered:
            proven = _proof(gateway, recovered["receipt"], recovered["candidate"])
            if proven:
                return gateway.receipts._stamp_identity(proven, recovered["receipt"], transport_actor, transport, policy)
            # Prepared envelope, partial commit and unfinalized Candidate must
            # never be confused with a successful commit or resubmitted blindly.
            return _failure("SUBMISSION_RECOVERY_REQUIRED", unknown=True)
        if prior is not None:
            # A saved response is not effect proof, including a purported
            # negative result with no remaining Candidate binding.
            return _failure('SUBMISSION_RECOVERY_REQUIRED', unknown=True)
        if row is None:
            compiled, _digest_unused, selected_root = compiler.compile_for_submit(source)
            compiled = json.loads(canonical_json(compiled))
            compiled.pop("receipt_id", None)
            compiled.setdefault("extensions", {})[EXTENSION] = {
                "version": VERSION, "identity": identity, "payload": fingerprint}
            compiled, _digest_unused = normalize_receipt(compiled)
            if classify_structured_source(compiled)["decision"] == SECRET_BLOCKED:
                return _failure("SECRET_BLOCKED")
            conn.execute("INSERT INTO operations VALUES (?,?,?,?,NULL)",
                         (identity, fingerprint, canonical_json(compiled), selected_root))
        token = _AUTHORIZED_RECEIPT.set(_digest(compiled))
        try:
            result = gateway.submit_engineering_receipt(compiled, transport=transport,
                transport_actor=transport_actor, working_dir=selected_root)
        finally:
            _AUTHORIZED_RECEIPT.reset(token)
        # Registration can change between preflight and final admission.
        # Preserve the producer field path in the durable reply too.
        if (isinstance(result, dict) and result.get("ingestion_status") == "REJECTED"
                and (result.get("diagnostic") or {}).get("field_path") == "actor"):
            result["diagnostic"] = {**result["diagnostic"], "field_path": "executor.actor"}
        # Serialization and durable completion happen before returning to MCP.
        try:
            encoded = _encode_outcome(result)
        except (TypeError, ValueError):
            return _failure('SUBMISSION_RESPONSE_NOT_SERIALIZABLE', unknown=True)
        conn.execute("UPDATE operations SET outcome=? WHERE identity=?", (encoded, identity))
        return result
    except WriterAlreadyActiveError:
        return _failure('SUBMISSION_LEDGER_BUSY', unknown=True)
    except (sqlite3.Error, OSError):
        return _failure("SUBMISSION_LEDGER_UNAVAILABLE", unknown=True)
    except SubmissionIdentityError as exc:
        return _failure(exc.code, unknown=True)
    except (ReceiptError, EnvelopeError, GoalLedgerValidationError,
            CandidateStoreCorruptError, ReceiptValidationError, json.JSONDecodeError, UnicodeDecodeError):
        return _failure('SUBMISSION_RECOVERY_EVIDENCE_INVALID', unknown=True)
    finally:
        try:
            if conn is not None:
                conn.close()
        finally:
            if lock is not None and lock.held:
                lock.release()
