"""Durable idempotency ledger for the Receipt-first submit path.

Closes the lost-response retry defect: a client retry that regenerates the
receipt (new content identity, therefore a new content-addressed receipt_id)
escapes payload_hash/report_id dedup and used to produce a second
authoritative canonical effect.  This ledger binds an explicit client-chosen
logical identity (``extensions.idempotency_key``) to the first attempt's
durable facts (normalized digest, first receipt id, first payload hash)
BEFORE any pipeline work, and to the terminal response AFTER the pipeline
settles.  Every retry that re-presents the key deterministically receives
either the recorded outcome (exact replay) or a fail-closed rejection that
carries the original outcome for reconciliation.  No retry path can reach
the canonical commit stage twice for the same key while the ledger is
trustworthy.

Storage: a single SQLite database next to the candidate store
(``run_dir/idempotency-ledger.sqlite3``), WAL + ``synchronous=FULL``,
short-lived per-operation connections.  The atomic claim is a primary-key
INSERT; ownership changes are compare-and-swap updates guarded by owner and
updated_at, so the ledger is safe across concurrent gateway processes that
share the run directory (the same sharing contract the candidate store
already relies on).
"""
import json
import sqlite3
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

LEDGER_SCHEMA_VERSION = "EMH_IDEMPOTENCY_LEDGER_V1"

STATE_CLAIMED = "CLAIMED"
STATE_COMPLETED = "COMPLETED"

# Decision kinds returned by the claim protocol.
DECISION_CLAIMED = "CLAIMED"            # this attempt owns the key; proceed
DECISION_COMPLETED = "COMPLETED"        # terminal outcome exists (replay)
DECISION_MISMATCH = "MISMATCH"          # same key, different content (fail closed)
DECISION_CONFLICT = "CONFLICT"          # same key+project, different actor binding
DECISION_IN_PROGRESS = "IN_PROGRESS"    # held by an unsettled attempt
DECISION_CONTENT_DIVERGENT = "CONTENT_DIVERGENT"  # unsettled + different content


class IdempotencyLedgerError(Exception):
    """The ledger could not be read or written trustworthily."""


class LedgerDecision:
    __slots__ = ("kind", "record", "owner", "outcome")

    def __init__(self, kind, record=None, owner=None, outcome=None):
        self.kind = kind
        self.record = record
        self.owner = owner
        self.outcome = outcome


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _parse_iso(value):
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class IdempotencyLedger:
    """Atomic claim/CAS primitives over one durable SQLite file.

    All mutating operations are single-statement transactions; durability of
    a claim (needed BEFORE the canonical pipeline may run) is provided by
    ``synchronous=FULL``.
    """

    def __init__(self, path, *, stale_claim_seconds=900.0,
                 poll_interval_seconds=0.25, poll_timeout_seconds=15.0,
                 recovery_scan_after_seconds=5.0):
        self.path = Path(path)
        self.stale_claim_seconds = float(stale_claim_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.poll_timeout_seconds = float(poll_timeout_seconds)
        self.recovery_scan_after_seconds = float(recovery_scan_after_seconds)
        self._init_lock = threading.Lock()
        self._initialized = False

    # -- plumbing ---------------------------------------------------------

    def _connect(self):
        try:
            conn = sqlite3.connect(
                str(self.path), timeout=15.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=15000")
            return conn
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger unavailable: %s" % (exc,)) from exc

    def _ensure_schema(self):
        with self._init_lock:
            if self._initialized:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                conn = self._connect()
                try:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS idempotency_claims ("
                        " idempotency_key TEXT NOT NULL,"
                        " project_id TEXT NOT NULL,"
                        " actor_binding TEXT NOT NULL,"
                        " normalized_digest TEXT NOT NULL,"
                        " first_receipt_id TEXT NOT NULL,"
                        " first_payload_hash TEXT NOT NULL,"
                        " state TEXT NOT NULL,"
                        " owner TEXT NOT NULL,"
                        " outcome_json TEXT,"
                        " created_at TEXT NOT NULL,"
                        " updated_at TEXT NOT NULL,"
                        " PRIMARY KEY (idempotency_key, project_id))")
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as exc:
                raise IdempotencyLedgerError(
                    "idempotency ledger init failed: %s" % (exc,)) from exc
            self._initialized = True

    _COLUMNS = ("idempotency_key, project_id, actor_binding,"
                " normalized_digest, first_receipt_id, first_payload_hash,"
                " state, owner, outcome_json, created_at, updated_at")

    def _row_to_record(self, row):
        if row is None:
            return None
        keys = ("idempotency_key", "project_id", "actor_binding",
                "normalized_digest", "first_receipt_id", "first_payload_hash",
                "state", "owner", "outcome_json", "created_at", "updated_at")
        return dict(zip(keys, row))

    def fetch_record(self, key, project_id):
        """Return the raw claim record, or None when absent."""
        self._ensure_schema()
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT %s FROM idempotency_claims"
                    " WHERE idempotency_key=? AND project_id=?"
                    % self._COLUMNS, (key, project_id)).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger read failed: %s" % (exc,)) from exc
        return self._row_to_record(row)

    # -- claim protocol ----------------------------------------------------

    def claim(self, *, key, project_id, actor_binding, normalized_digest,
              first_receipt_id, first_payload_hash):
        """Atomically claim the key, or classify the existing record.

        The INSERT is the atomic claim: exactly one concurrent attempt can
        insert a given (key, project_id) row; every other attempt gets the
        IntegrityError path and classifies the winner's durable facts.
        """
        self._ensure_schema()
        owner = uuid.uuid4().hex
        now = _now_iso()
        try:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO idempotency_claims (%s)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)" % self._COLUMNS,
                    (key, project_id, actor_binding, normalized_digest,
                     first_receipt_id, first_payload_hash, STATE_CLAIMED,
                     owner, None, now, now))
            finally:
                conn.close()
        except sqlite3.IntegrityError:
            record = self.fetch_record(key, project_id)
            if record is None:
                raise IdempotencyLedgerError(
                    "claim row vanished after key conflict")
            return self._classify_existing(record, normalized_digest,
                                           actor_binding)
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger claim failed: %s" % (exc,)) from exc
        return LedgerDecision(DECISION_CLAIMED, owner=owner)

    def _classify_existing(self, record, normalized_digest, actor_binding):
        if record["actor_binding"] != actor_binding:
            return LedgerDecision(DECISION_CONFLICT, record=record)
        if record["state"] == STATE_COMPLETED:
            outcome = self.decode_outcome(record)
            if record["normalized_digest"] != normalized_digest:
                return LedgerDecision(DECISION_MISMATCH, record=record,
                                      outcome=outcome)
            return LedgerDecision(DECISION_COMPLETED, record=record,
                                  outcome=outcome)
        if record["normalized_digest"] != normalized_digest:
            return LedgerDecision(DECISION_CONTENT_DIVERGENT, record=record)
        return LedgerDecision(DECISION_IN_PROGRESS, record=record)

    @staticmethod
    def decode_outcome(record):
        raw = record.get("outcome_json")
        if not raw:
            raise IdempotencyLedgerError(
                "completed claim lacks outcome payload")
        try:
            outcome = json.loads(raw)
        except ValueError as exc:
            raise IdempotencyLedgerError(
                "completed claim outcome is corrupt") from exc
        if not isinstance(outcome, dict):
            raise IdempotencyLedgerError(
                "completed claim outcome is not an object")
        return outcome

    def complete(self, *, key, project_id, owner, outcome):
        """CAS the holder's CLAIMED record to COMPLETED with the outcome."""
        self._ensure_schema()
        payload = json.dumps(outcome, sort_keys=True,
                             separators=(",", ":"), ensure_ascii=False)
        try:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE idempotency_claims"
                    " SET state=?, outcome_json=?, updated_at=?"
                    " WHERE idempotency_key=? AND project_id=?"
                    " AND owner=? AND state=?",
                    (STATE_COMPLETED, payload, _now_iso(),
                     key, project_id, owner, STATE_CLAIMED))
                return cur.rowcount == 1
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger complete failed: %s" % (exc,)) from exc

    def complete_recovered(self, *, key, project_id, record, outcome):
        """CAS an unsettled CLAIMED record to COMPLETED with a reconstructed
        outcome discovered from durable facts (candidate store / historical
        ingestion).  Guarded by owner AND updated_at so a concurrently
        settling holder can never be overwritten."""
        self._ensure_schema()
        payload = json.dumps(outcome, sort_keys=True,
                             separators=(",", ":"), ensure_ascii=False)
        try:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE idempotency_claims"
                    " SET state=?, outcome_json=?, updated_at=?"
                    " WHERE idempotency_key=? AND project_id=?"
                    " AND state=? AND owner=? AND updated_at=?",
                    (STATE_COMPLETED, payload, _now_iso(),
                     key, project_id, STATE_CLAIMED,
                     record["owner"], record["updated_at"]))
                return cur.rowcount == 1
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger recovery failed: %s" % (exc,)) from exc

    def take_over(self, *, key, project_id, record):
        """CAS a stale, effect-less CLAIMED record to a new owner so a retry
        may re-execute.  Returns the new owner token, or None when another
        attempt won the race."""
        self._ensure_schema()
        new_owner = uuid.uuid4().hex
        try:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE idempotency_claims"
                    " SET owner=?, updated_at=?"
                    " WHERE idempotency_key=? AND project_id=?"
                    " AND state=? AND owner=? AND updated_at=?",
                    (new_owner, _now_iso(), key, project_id,
                     STATE_CLAIMED, record["owner"], record["updated_at"]))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise IdempotencyLedgerError(
                "idempotency ledger takeover failed: %s" % (exc,)) from exc
        return new_owner if cur.rowcount == 1 else None

    @staticmethod
    def record_age_seconds(record):
        updated = _parse_iso(record.get("updated_at"))
        if updated is None:
            # Unparseable timestamps are treated as maximally stale so the
            # decision never silently waits forever on a corrupt record.
            return float("inf")
        now = datetime.now(timezone.utc)
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        return max(0.0, (now - updated).total_seconds())


# -- per-attempt claim handoff (gateway -> response finalizer) -------------

class ActiveClaim:
    """The claim held by the submit currently executing in this context."""

    __slots__ = ("ledger", "key", "project_id", "owner")

    def __init__(self, *, ledger, key, project_id, owner):
        self.ledger = ledger
        self.key = key
        self.project_id = project_id
        self.owner = owner


_ACTIVE_CLAIM: ContextVar = ContextVar("emh_idempotency_active_claim",
                                       default=None)

# Outcome fields persisted for exact replay.  All are non-sensitive
# operational metadata already present in normal submit responses.
_OUTCOME_FIELDS = (
    "transport_status", "ingestion_status", "reason_code", "receipt_id",
    "receipt_digest", "candidate_id", "candidate_status", "canonical_effect",
    "canonical_revision", "approved_by")
_MAX_OUTCOME_JSON_BYTES = 262144


def set_active_claim(claim):
    _ACTIVE_CLAIM.set(claim)


def finalize_result(result):
    """Record the terminal outcome of a held claim after the pipeline.

    Retryable transports keep the claim open: the effect may or may not
    exist, and the next retry's recovery scan determines ground truth from
    durable facts.  Returns a warning string when the completion could not
    be recorded (the invariant is still recoverable on retry).
    """
    claim = _ACTIVE_CLAIM.get()
    if claim is None:
        return None
    _ACTIVE_CLAIM.set(None)
    if not isinstance(result, dict):
        return None
    if result.get("transport_status") == "RETRYABLE_ERROR":
        return None
    outcome = {field: result.get(field) for field in _OUTCOME_FIELDS}
    handoff = result.get("handoff_snapshot")
    if handoff is not None:
        outcome["handoff_snapshot"] = handoff
    try:
        payload = json.dumps(outcome, sort_keys=True,
                             separators=(",", ":"), ensure_ascii=False)
        if len(payload.encode("utf-8")) <= _MAX_OUTCOME_JSON_BYTES:
            completed = claim.ledger.complete(
                key=claim.key, project_id=claim.project_id,
                owner=claim.owner, outcome=outcome)
        else:
            # Oversized handoff metadata is dropped, never the outcome core.
            outcome.pop("handoff_snapshot", None)
            completed = claim.ledger.complete(
                key=claim.key, project_id=claim.project_id,
                owner=claim.owner, outcome=outcome)
    except Exception:
        completed = False
    if not completed:
        return ("idempotency ledger completion pending; a retry will "
                "reconcile the recorded effect from durable facts")
    return None


def finalize_exception():
    """An exception escaped the pipeline: leave any held claim open so the
    next retry recovers from durable facts instead of guessing."""
    _ACTIVE_CLAIM.set(None)
    return None
